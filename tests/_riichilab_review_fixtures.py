"""Issue #663のレビュー記録test用fixture。実牌譜は含まない。

Policyは評価用のspawn processからimportされるため、top-levelに置く。
"""

from __future__ import annotations

import gzip
import json
import os
import time

from lisjong.policy_contract import PassAction, Seat

from lisjong_arena.model import PolicySpec
from lisjong_arena.riichilab_corpus.http import HttpResponse
from lisjong_arena.riichilab_review.builder import STABLE_POLICY

GAME_ID = "00000000-0000-4000-8000-000000000663"
NAMES = ("synthetic-a", "synthetic-b", "synthetic-c", "synthetic-d")
RUNTIME = {"note": "synthetic test runtime"}


def server_log(events: list[dict], *, scores=(24000, 26000, 25000, 25000), **start):
    """合成eventへ、RiichiLabの牌譜が持つ対局IDと最終点を足す。"""
    opening = {**events[0], "game_uuid": GAME_ID, "names": list(NAMES), **start}
    return [opening, *events[1:-1], {**events[-1], "scores": list(scores)}]


def log_bytes(events: list[dict]) -> bytes:
    text = "".join(json.dumps(event) + "\n" for event in events)
    return gzip.compress(text.encode("utf-8"), mtime=0)


def game_info(**changes) -> dict:
    """席0が人間、他がBotの対局情報。"""
    players = [
        {
            "seat": 0,
            "player_id": "human-1",
            "player_name": NAMES[0],
            "rank": 4,
            "score": 24000,
            "avatar_url": None,
        },
        *(
            {
                "seat": seat,
                "bot_id": 100 + seat,
                "bot_name": NAMES[seat],
                "rank": seat,
                "score": 25000,
            }
            for seat in (1, 2, 3)
        ),
    ]
    return {
        "id": GAME_ID,
        "game_type": "playtest",
        "played_at": "2026-12-25T23:30:00",
        "player_count": 4,
        "players": players,
        **changes,
    }


def info_bytes(**changes) -> bytes:
    return json.dumps({"ok": True, "data": game_info(**changes)}).encode("utf-8")


class FakeTransport:
    """要求されたURLを記録し、用意した応答だけを返す。"""

    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.urls: list[str] = []

    def get(self, url: str, *, timeout: float) -> HttpResponse:
        self.urls.append(url)
        body = self.responses.get(url)
        return HttpResponse(404 if body is None else 200, {}, body or b"")


class FirstLegalPolicy:
    def choose_action(self, decision):
        return decision.legal_actions[0]


class _FailOnPassPolicy(FirstLegalPolicy):
    def choose_action(self, decision):
        if any(isinstance(action, PassAction) for action in decision.legal_actions):
            self.fail()
        return super().choose_action(decision)

    def fail(self) -> None:
        raise NotImplementedError


class SleepOnPassPolicy(_FailOnPassPolicy):
    def fail(self) -> None:
        time.sleep(600)


class RaiseOnPassPolicy(_FailOnPassPolicy):
    def fail(self) -> None:
        raise RuntimeError("secret detail")


class ExitOnPassPolicy(_FailOnPassPolicy):
    def fail(self) -> None:
        os._exit(3)


class OtherSeatPolicy(_FailOnPassPolicy):
    """候補にない、別の席の手を返す。"""

    def choose_action(self, decision):
        if any(isinstance(action, PassAction) for action in decision.legal_actions):
            return PassAction(Seat((decision.input.self_seat + 1) % 4))
        return super().choose_action(decision)


class NotAnActionPolicy(_FailOnPassPolicy):
    def choose_action(self, decision):
        if any(isinstance(action, PassAction) for action in decision.legal_actions):
            return "pass"
        return super().choose_action(decision)


def broken_factory():
    os._exit(4)


STARTS_ENV = "LISJONG_ARENA_TEST_REVIEW_STARTS"
_process_started = False


def flaky_start_factory():
    """``STARTS_ENV``の計画（1文字が1回の起動、``x``が失敗）に従って起動する。"""
    global _process_started
    if not _process_started:
        directory, plan = os.environ[STARTS_ENV].rsplit("|", 1)
        number = 0
        while True:
            try:
                open(os.path.join(directory, str(number)), "x").close()
                break
            except FileExistsError:
                number += 1
        if plan[number] == "x":
            os._exit(4)
        _process_started = True
    return SleepOnPassPolicy()


def catalog(factory=FirstLegalPolicy) -> dict[str, PolicySpec]:
    return {STABLE_POLICY: PolicySpec(identity=STABLE_POLICY, factory=factory)}
