"""外部botを、engineの1席の ``ActionSelector`` として使う。

```text
SeatObservation -> SeatEventStream（席から見えるイベント） -> bot（1行ずつ）
                -> 返答の検査 -> 合法手の1つ -> engine
```

渡した行と返答は、すべてtranscriptとして残す。同じ行を新しいprocessへ渡し直して、同じ返答に
なることを ``require_same_replies`` で確かめる。
"""

import json
import time

from lisjong_engine.action_descriptor import ActionDescriptor
from lisjong_engine.observation import SeatObservation
from lisjong_engine.seat import Seat

from .errors import TeacherStop
from .mjai_replies import parse_reply, require_no_action, select_action
from .mjai_stream import OPENING_EVENT, SEAT_INDEX, SeatEventStream


def event_line(event: dict) -> str:
    return json.dumps(event, ensure_ascii=True, separators=(",", ":"))


class TeacherSeat:
    """1席・1半荘分。``bot`` は起動済みの ``SandboxedBot`` で、寿命はcallerが持つ。"""

    def __init__(self, seat: Seat, bot, *, start_seconds: float, reply_seconds: float):
        self._seat = SEAT_INDEX[seat]
        self._bot = bot
        self._start_seconds = start_seconds
        self._reply_seconds = reply_seconds
        self._stream = SeatEventStream(seat)
        self.transcript: list[tuple[str, str]] = []
        """渡した行と返答の組。席から見える情報だけを含む。"""
        self.decision_lines: list[int] = []
        """engineの判断に使った返答の、transcript上の位置。"""
        self.slowest_reply_seconds = 0.0

    def open(self) -> None:
        """対局の前に1行だけ渡し、重みの読込を終わらせる。"""
        deadline = time.monotonic() + self._start_seconds
        require_no_action(self._send(OPENING_EVENT, deadline), OPENING_EVENT)

    def on_delivery(self, items: tuple) -> None:
        self._stream.on_delivery(items)

    def __call__(
        self, observation: SeatObservation, options: tuple[ActionDescriptor, ...]
    ) -> ActionDescriptor:
        events = self._stream.events_for(observation)
        started = time.monotonic()
        deadline = started + self._reply_seconds
        for event in events[:-1]:
            require_no_action(self._send(event, deadline), event)
        reply = self._send(events[-1], deadline)
        self.slowest_reply_seconds = max(
            self.slowest_reply_seconds, time.monotonic() - started
        )
        action = select_action(reply, observation, options)
        self.decision_lines.append(len(self.transcript) - 1)
        return action

    def close(self) -> None:
        """半荘の終わりを伝える。processの終了はcallerが確かめる。"""
        deadline = time.monotonic() + self._reply_seconds
        for event in self._stream.finish():
            require_no_action(self._send(event, deadline), event)

    def _send(self, event: dict, deadline: float) -> dict:
        line = event_line(event)
        self.transcript.append((line, ""))
        raw = self._bot.exchange(line.encode("ascii"), deadline)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise TeacherStop("malformed_reply", "the reply is not UTF-8") from None
        self.transcript[-1] = (line, text)
        return parse_reply(text, self._seat)


def require_same_replies(
    bot, transcript, *, start_seconds: float, reply_seconds: float, check=lambda: None
) -> None:
    """同じ行を新しいprocessへ渡し、全行の返答が同じであること。

    ``check`` は1行ごとに呼び、止めるべき時に例外を上げる。
    """
    for index, (line, expected) in enumerate(transcript):
        check()
        seconds = reply_seconds if index else start_seconds
        reply = bot.exchange(line.encode("ascii"), time.monotonic() + seconds)
        if reply != expected.encode("utf-8"):
            raise TeacherStop(
                "nondeterministic_reply", f"line {index} has another reply"
            )


__all__ = ["TeacherSeat", "event_line", "require_same_replies"]
