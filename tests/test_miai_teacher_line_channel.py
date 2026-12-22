"""外部processとの1行ずつのやり取りと、絶対期限。

自作の偽botを、隔離せずにただの子processとして動かす。systemdを使わないので、GitHub Actionsでも
実行される。
"""

import subprocess
import sys
import time
import unittest
from pathlib import Path

from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.line_channel import LineChannel

FAKE_BOT = Path(__file__).with_name("_miai_teacher_fake_bot.py")
START = b'{"type":"start_game"}'
OWN_DRAW = b'{"type":"tsumo","actor":0,"pai":"5m"}'
OWN_DISCARD = b'{"type":"dahai","actor":0,"pai":"5m","tsumogiri":true}'
NONE = b'{"type":"none"}'


def after(seconds: float) -> float:
    return time.monotonic() + seconds


class LineChannelTest(unittest.TestCase):
    def _open(self, *mode: str, line_bytes=64 * 1024, output_bytes=1024 * 1024):
        process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", str(FAKE_BOT), "0", *mode],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        channel = LineChannel(process, line_bytes=line_bytes, output_bytes=output_bytes)

        def cleanup():
            process.kill()
            process.wait()
            self.assertTrue(channel.close(after(10)))

        self.addCleanup(cleanup)
        return channel

    def _stops(self, reason: str):
        return self.assertRaisesRegex(TeacherStop, f"^{reason}")

    def test_one_reply_per_line_and_a_clean_end(self):
        channel = self._open("normal")
        self.assertEqual(channel.exchange(START, after(10)), NONE)
        self.assertEqual(channel.exchange(OWN_DRAW, after(10)), OWN_DISCARD)
        channel.require_silence()
        channel.finish(after(10))

    def test_a_reply_after_the_deadline_is_rejected(self):
        channel = self._open("slow")
        channel.exchange(START, after(10))
        started = time.monotonic()
        with self._stops("reply_timeout"):
            channel.exchange(OWN_DRAW, after(0.1))
        self.assertLess(time.monotonic() - started, 0.4)

    def test_a_late_reply_already_in_the_queue_is_rejected(self):
        """期限の直後に行が届き、待ち始めた時には既に見えている場合。"""
        channel = self._open("slow")
        channel.exchange(START, after(10))
        original = channel.send

        def send(line, deadline):
            original(line, deadline)
            with channel._arrived:
                channel._arrived.wait_for(lambda: channel._lines, 10)
                self.assertEqual(len(channel._lines), 1)

        channel.send = send
        with self._stops("reply_timeout"):
            channel.exchange(OWN_DRAW, after(0.1))

    def test_a_reply_before_the_deadline_is_kept_even_if_read_late(self):
        channel = self._open("normal")
        channel.exchange(START, after(10))
        original = channel.send

        def send(line, deadline):
            original(line, deadline)
            time.sleep(max(0.0, deadline - time.monotonic()) + 0.05)

        channel.send = send
        self.assertEqual(channel.exchange(OWN_DRAW, after(1.0)), OWN_DISCARD)

    def test_the_deadline_covers_the_sending(self):
        channel = self._open("deaf")
        started = time.monotonic()
        with self._stops("reply_timeout"):
            channel.exchange(b"x" * (1 << 20), after(0.3))
        self.assertLess(time.monotonic() - started, 5)
        with self._stops("reply_timeout"):
            channel.exchange(START, time.monotonic())

    def test_unfinished_and_extra_output_is_rejected_at_the_end(self):
        """最後の返答は正しく、終了コードも0の場合を含む。"""
        for mode, reason in {
            "partial": "unexpected_output: the output ends inside a line",
            "late": "unexpected_output",
            "exit-code": "bot_exited: exit code 3",
        }.items():
            with self.subTest(mode=mode):
                channel = self._open(mode)
                self.assertEqual(channel.exchange(START, after(10)), NONE)
                with self._stops(reason):
                    channel.finish(after(10))

    def test_output_that_stays_open_is_rejected_at_the_end(self):
        # 子processが標準出力を持ったまま、本体だけが終了コード0で終わる
        channel = self._open("holder", "3")
        self.assertEqual(channel.exchange(START, after(10)), NONE)
        with self._stops("output_incomplete"):
            channel.finish(after(1.5))
        self.assertFalse(channel.close(time.monotonic()))

    def test_a_process_that_does_not_end_is_rejected(self):
        channel = self._open("deaf")
        with self._stops("exit_timeout"):
            channel.finish(after(0.2))

    def test_lines_without_a_request_are_rejected(self):
        channel = self._open("extra")
        channel.exchange(START, after(10))
        with self._stops("unexpected_output"):
            channel.exchange(OWN_DRAW, after(10))
            time.sleep(0.5)
            channel.exchange(START, after(10))

    def test_endless_output_is_cut(self):
        for limits, reason in (
            ({"line_bytes": 1 << 20, "output_bytes": 1 << 16}, "output_limit"),
            ({"line_bytes": 1 << 16, "output_bytes": 1 << 20}, "line_limit"),
        ):
            with self.subTest(reason=reason):
                channel = self._open("flood", **limits)
                channel.exchange(START, after(10))
                with self._stops(reason):
                    channel.exchange(OWN_DRAW, after(10))

    def test_an_exit_is_not_a_timeout(self):
        channel = self._open("crash")
        channel.exchange(START, after(10))
        with self._stops("bot_exited"):
            channel.exchange(OWN_DRAW, after(10))


if __name__ == "__main__":
    unittest.main()
