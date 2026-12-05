"""通常ツモcaptureの逐次書き出し・stream検査（#605）のtest。

- 正例・負例の判定が、`231319e`の`read_live_draw_capture`で記録した判定
  （`_live_draw_store_cases.EXPECTED_VERDICTS`）と一致すること（新reader・
  stream検査器の両方）。0行の局・半荘・全体0行も含む
- `LiveDrawCaptureStream`の保存bytesが一括のwriterと同じであること
- streamの状態（例外の後・finishの後は受け付けない）と、公開直前の競合検査
"""

import dataclasses
import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import _live_draw_store_cases as cases
from test_lisjong_engine_live_draw_capture import _shared_run

from lisjong_arena.lisjong_engine import live_draw_store
from lisjong_arena.lisjong_engine.live_draw_capture import LiveDrawCaptureError
from lisjong_arena.lisjong_engine.live_draw_store import (
    MANIFEST_FILENAME,
    ROWS_FILENAME,
    LiveDrawCaptureStream,
    read_live_draw_capture,
    verify_live_draw_capture,
)

_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _stream(directory, plan):
    return LiveDrawCaptureStream(
        directory,
        plan=plan,
        arena_revision=cases.REVISION,
        engine_revision=cases.REVISION,
        rules="project-standard-v1",
        access="test fixture only",
        retention="deleted with the temporary directory",
    )


class _Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.captured = _shared_run()[3]
        cls.hanchans = [
            cases.relabel(cls.captured, seed=cases.SEED, placement=p) for p in range(2)
        ]

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class VerdictParityTest(_Fixture):
    def test_readers_match_the_recorded_verdicts_of_the_old_reader(self) -> None:
        built = cases.build_cases(self.captured, self.root)
        self.assertEqual(set(built), set(cases.EXPECTED_VERDICTS))
        for name, path in built.items():
            expected = cases.EXPECTED_VERDICTS[name]
            with self.subTest(case=name):
                self.assertEqual(cases.verdict(read_live_draw_capture, path), expected)
                self.assertEqual(
                    cases.verdict(verify_live_draw_capture, path), expected
                )

    def test_hanchan_digests_follow_declared_counts_including_zero_rows(self) -> None:
        zero = cases.zero_hanchan(seed=cases.SEED, placement=1)
        third = cases.relabel(self.captured, seed=cases.SEED, placement=2)
        for order in (
            [zero, self.hanchans[0], third],
            [self.hanchans[0], zero, third],
            [self.hanchans[0], third, zero],
        ):
            with self.subTest(order=[h.placement for h in order]):
                target = cases.write(self.root / f"z{order.index(zero)}", order)
                summary = verify_live_draw_capture(target)
                expected = [
                    hashlib.sha256(
                        b"".join(
                            live_draw_store._canonical_line(row).encode()
                            for row in hanchan.rows
                        )
                    ).hexdigest()
                    for hanchan in order
                ]
                self.assertEqual(list(summary.hanchan_rows_sha256), expected)
                self.assertEqual(
                    summary.hanchan_rows_sha256[order.index(zero)], _EMPTY_SHA256
                )

    def test_all_zero_payload_has_empty_digests(self) -> None:
        zeros = [cases.zero_hanchan(seed=cases.SEED, placement=p) for p in range(2)]
        target = cases.write(self.root / "zeros", zeros)
        self.assertEqual((target / ROWS_FILENAME).read_bytes(), b"")
        summary = verify_live_draw_capture(target)
        self.assertEqual(summary.hanchan_rows_sha256, (_EMPTY_SHA256,) * 2)
        self.assertEqual(read_live_draw_capture(target).records, ())


class CaptureStreamTest(_Fixture):
    def _plan(self, hanchans=None):
        return [(h.seed, h.placement) for h in (hanchans or self.hanchans)]

    def test_stream_writes_the_same_bytes_as_the_batch_writer(self) -> None:
        batch = cases.write(self.root / "batch", self.hanchans)
        directory = self.root / "stream"
        directory.mkdir()
        stream = _stream(directory, self._plan())
        digests = [stream.append(hanchan) for hanchan in self.hanchans]
        summary = stream.finish()
        for name in (MANIFEST_FILENAME, ROWS_FILENAME):
            self.assertEqual(
                (directory / name).read_bytes(), (batch / name).read_bytes()
            )
        self.assertEqual(tuple(digests), summary.hanchan_rows_sha256)
        self.assertEqual(summary.manifest, read_live_draw_capture(batch).manifest)

    def test_stream_needs_an_existing_empty_directory(self) -> None:
        with self.assertRaises(LiveDrawCaptureError):
            _stream(self.root / "missing", self._plan())
        (self.root / "full").mkdir()
        (self.root / "full" / "x").write_text("x", encoding="utf-8")
        with self.assertRaises(LiveDrawCaptureError):
            _stream(self.root / "full", self._plan())

    def test_out_of_plan_hanchans_are_rejected_and_the_stream_is_closed(self) -> None:
        for name, appended in (
            ("unplanned", [cases.relabel(self.captured, seed=9, placement=0)]),
            ("order", [self.hanchans[1]]),
            ("duplicate", [self.hanchans[0], self.hanchans[0]]),
            (
                "extra",
                [
                    *self.hanchans,
                    cases.relabel(self.captured, seed=cases.SEED, placement=2),
                ],
            ),
        ):
            with self.subTest(case=name):
                directory = self.root / name
                directory.mkdir()
                stream = _stream(directory, self._plan())
                with self.assertRaises(LiveDrawCaptureError):
                    for hanchan in appended:
                        stream.append(hanchan)
                with self.assertRaisesRegex(LiveDrawCaptureError, "failed"):
                    stream.append(self.hanchans[0])
                with self.assertRaisesRegex(LiveDrawCaptureError, "failed"):
                    stream.finish()
                self.assertFalse((directory / MANIFEST_FILENAME).exists())

    def test_invalid_rows_fail_the_stream(self) -> None:
        directory = self.root / "invalid"
        directory.mkdir()
        stream = _stream(directory, self._plan())
        rows = list(self.hanchans[0].rows)
        rows[1], rows[2] = rows[2], rows[1]
        broken = dataclasses.replace(self.hanchans[0], rows=tuple(rows))
        with self.assertRaises(LiveDrawCaptureError):
            stream.append(broken)
        with self.assertRaisesRegex(LiveDrawCaptureError, "failed"):
            stream.finish()

    def test_finish_requires_the_whole_plan(self) -> None:
        directory = self.root / "partial"
        directory.mkdir()
        stream = _stream(directory, self._plan())
        stream.append(self.hanchans[0])
        with self.assertRaisesRegex(LiveDrawCaptureError, "missing"):
            stream.finish()
        self.assertFalse((directory / MANIFEST_FILENAME).exists())

    def test_finished_stream_accepts_nothing_more(self) -> None:
        directory = self.root / "done"
        directory.mkdir()
        stream = _stream(directory, self._plan())
        for hanchan in self.hanchans:
            stream.append(hanchan)
        stream.finish()
        with self.assertRaisesRegex(LiveDrawCaptureError, "finished"):
            stream.append(self.hanchans[0])
        with self.assertRaisesRegex(LiveDrawCaptureError, "finished"):
            stream.finish()


class PublishRaceTest(_Fixture):
    def _write_with_destination_appearing(self, make):
        destination = self.root / "capture"
        finish = LiveDrawCaptureStream.finish

        def finish_then_appear(stream):
            summary = finish(stream)
            make(destination)
            return summary

        with patch.object(LiveDrawCaptureStream, "finish", finish_then_appear):
            with self.assertRaises(FileExistsError):
                cases.write(destination, self.hanchans)
        return destination

    def test_non_empty_destination_created_during_the_run_is_kept(self) -> None:
        def make(destination):
            destination.mkdir()
            (destination / "keep.txt").write_bytes(b"existing")

        destination = self._write_with_destination_appearing(make)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["capture"])
        self.assertEqual([p.name for p in destination.iterdir()], ["keep.txt"])
        self.assertEqual((destination / "keep.txt").read_bytes(), b"existing")

    def test_empty_destination_created_during_the_run_is_not_replaced(self) -> None:
        destination = self._write_with_destination_appearing(Path.mkdir)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["capture"])
        self.assertEqual(list(destination.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
