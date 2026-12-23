"""教師bot 2席 対 lisjong Policy 2席の1ブロックの実行・保存・検査。

``PlayHanchanTest`` は実engineの1半荘を、同じprocess内の偽bot（隔離なし）とtest用Policyで
回す。ほかは、既存fixtureの合成した半荘に、対応するやり取りを付けて保存と検査を試す。
隔離は ``test_miai_teacher_sandbox`` が確かめる。棋力の確認ではない。
"""

import copy
import dataclasses
import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from _engine_aabb_protocol_fixtures import (
    INCUMBENT,
    WHEEL_PATH,
)
from _engine_aabb_record_fixtures import SCRIPT_X, SCRIPT_Y, capture
from _miai_teacher_fixtures import (
    BOT,
    MEASURED,
    SPEC,
    BrokenAtTheEnd,
    InProcessBot,
    PassivePolicy,
)

from lisjong_arena._artifact_io import canonical_json_text, sha256_bytes
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    KyokuRecordError,
    canonical_line,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    EngineAabbProtocolError,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import build_records
from lisjong_arena.miai_teacher import block
from lisjong_arena.miai_teacher.block import (
    BlockArtifactError,
    BlockSpec,
    PlayedHanchan,
    play_hanchan,
    read_block,
    run_block,
    summarize_block,
)
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.line_channel import LineChannel
from lisjong_arena.miai_teacher.mjai_stream import WINDS

RUN = "0" * 32
OTHER_RUN = "1" * 32
STOPPED_NAMES = {block.STARTED_FILENAME, block.OUTCOME_DIRNAME}
"""結果と停止は同じ名前を使うので、どちらの場合もこの2つになる。"""


def patched(**attributes):
    return mock.patch.multiple(block, **attributes)


def again(item: PlayedHanchan, run_id: str, spec=SPEC, rows=None) -> PlayedHanchan:
    """同じ内容を、別の実行・別の条件で対局し終えたものとして作り直す。"""
    rows = copy.deepcopy(list(item.teacher_seats if rows is None else rows))
    for row in rows:
        if "run_id" in row:
            row["run_id"] = run_id
    return block.seal_hanchan(run_id, spec.digest, item.capture, rows)


def synthetic(spec: BlockSpec, placement: int, script=SCRIPT_Y) -> PlayedHanchan:
    """合成した半荘と、それに合うやり取り。各局で1回だけツモ切りする。"""
    seats = spec.expected_hanchans()[placement].seats
    base = capture(spec.seed, placement, script)
    values = {
        field.name: getattr(base, field.name) for field in dataclasses.fields(base)
    }
    counts = list(values["policy_call_counts"])
    row = build_records([base], event_facts_required=True)[0][0]
    rows = []
    for index, assignment in enumerate(seats):
        if assignment.role != block.ROLE_TEACHER:
            continue
        bot = InProcessBot(None, index)
        lines = [{"type": "start_game"}]
        decisions = []
        for number, kyoku in enumerate(row["kyokus"]):
            if number:
                lines.append({"type": "end_kyoku"})
            hidden = [["?"] * 13 for _ in range(4)]
            hidden[index] = ["1m"] * 13
            lines.append(
                {
                    "type": "start_kyoku",
                    "bakaze": WINDS[kyoku["prevailing_wind"]],
                    "dora_marker": "1m",
                    "kyoku": kyoku["hand_number"],
                    "honba": kyoku["honba"],
                    "kyotaku": kyoku["riichi_sticks_before"],
                    "oya": kyoku["dealer_seat"],
                    "scores": kyoku["points_before"],
                    "tehais": hidden,
                }
            )
            decisions.append(len(lines))
            lines.append({"type": "tsumo", "actor": index, "pai": "9p"})
        lines += [{"type": "end_kyoku"}, {"type": "end_game"}]
        counts[index] = len(decisions)
        transcript = [
            [
                json.dumps(line),
                bot.exchange(json.dumps(line), time.monotonic() + 9).decode(),
            ]
            for line in lines
        ]
        rows.append(
            {
                "decision_lines": decisions,
                "placement": placement,
                "replayed": placement in spec.replay_placements,
                "run_id": RUN,
                "schema": block.TEACHER_SEAT_SCHEMA,
                "seat": index,
                "seed": spec.seed,
                "transcript": transcript,
                "usage": {
                    "cpu_microseconds": 5_000,
                    "memory_peak_bytes": 1_000 + index,
                    "slowest_reply_milliseconds": 7,
                    "startup_cpu_microseconds": 1_000,
                },
            }
        )
    values.update(
        seats=seats,
        policy_call_counts=tuple(counts),
        selector_call_counts=tuple(counts),
    )
    return block.seal_hanchan(RUN, spec.digest, type(base)(**values), rows)


class PlayHanchanTest(unittest.TestCase):
    def test_one_real_hanchan_with_two_teachers_and_two_policies(self):
        InProcessBot.created, PassivePolicy.created = [], []
        factory = mock.Mock(return_value=PassivePolicy)
        with patched(SandboxedBot=InProcessBot, resolve_factory=factory):
            played = play_hanchan(SPEC, 0, RUN)
        # 教師2席＋聞き直し2席。Policyは席ごとに新しい
        self.assertEqual([bot.seat for bot in InProcessBot.created], [0, 1, 0, 1])
        self.assertTrue(all(b.finished and b.closed for b in InProcessBot.created))
        self.assertEqual(len(PassivePolicy.created), 2)
        self.assertEqual(
            [seat.policy_identity for seat in played.capture.seats],
            [BOT.identity] * 2 + [INCUMBENT.policy_identity] * 2,
        )
        hanchans, _, status = build_records(
            [played.capture], event_facts_required=True, layout=block.LAYOUT
        )
        self.assertTrue(status.valid)
        self.assertEqual([row["seat"] for row in played.teacher_seats], [0, 1])
        self.assertEqual((played.run_id, played.spec_digest), (RUN, SPEC.digest))
        for row in played.teacher_seats:
            block._verify_teacher_seat(row, hanchans[0], SPEC)
            self.assertGreater(len(row["decision_lines"]), 100)
            self.assertGreater(
                row["usage"]["cpu_microseconds"],
                row["usage"]["startup_cpu_microseconds"],
            )

    def test_a_stop_names_the_seat_and_keeps_only_its_own_lines(self):
        class Illegal(InProcessBot):
            def answer(self, event):
                reply = super().answer(event)
                if self.seat == 3 and reply["type"] == "dahai":
                    return {**reply, "tsumogiri": False, "pai": "9s"}
                return reply

        InProcessBot.created = []
        factory = mock.Mock(return_value=PassivePolicy)
        with patched(SandboxedBot=Illegal, resolve_factory=factory):
            with self.assertRaises(TeacherStop) as caught:
                play_hanchan(SPEC, 5, RUN)
        stop = caught.exception
        self.assertEqual(stop.reason, "illegal_action")
        self.assertEqual((stop.context["placement"], stop.context["seat"]), (5, 3))
        self.assertIn('"tsumo"', stop.context["lines"][-1][0])
        self.assertTrue(all(bot.closed for bot in InProcessBot.created))

    def test_a_failed_recovery_names_the_hanchan_and_keeps_the_first_error(self):
        class Unrecovered(InProcessBot):
            def exchange(self, line, deadline):
                if self.seat == 1 and b'"tsumo"' in line:
                    raise TeacherStop("reply_timeout")
                return super().exchange(line, deadline)

            def __exit__(self, kind, error, traceback):
                super().__exit__(kind, error, traceback)
                if self.seat == 1:
                    raise TeacherStop("recovery_unconfirmed", seat=1) from error

        factory = mock.Mock(return_value=PassivePolicy)
        with patched(SandboxedBot=Unrecovered, resolve_factory=factory):
            with self.assertRaises(TeacherStop) as caught:
                play_hanchan(SPEC, 0, RUN)
        stops = block._stop_document(SPEC, RUN, caught.exception)["stops"]
        self.assertEqual(
            [item["reason"] for item in stops],
            ["reply_timeout", "recovery_unconfirmed"],
        )
        for item in stops:
            self.assertEqual(
                (item["context"]["placement"], item["context"]["seat"]), (0, 1)
            )


class ChannelBot(InProcessBot):
    """隔離しない子processの偽bot。やり取りは本物の ``LineChannel`` を通す。"""

    broken = "stdout"

    def __enter__(self):
        program = Path(__file__).with_name("_miai_teacher_fake_bot.py")
        self._process = subprocess.Popen(
            [sys.executable, "-I", "-S", "-B", program, str(self.seat), "normal"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        if self.seat == 1:
            stream = BrokenAtTheEnd(getattr(self._process, self.broken))
            setattr(self._process, self.broken, stream)
        self._channel = LineChannel(
            self._process, line_bytes=1 << 16, output_bytes=1 << 24
        )
        return self

    def __exit__(self, *_exception):
        self._process.kill()
        self._process.wait()
        self._channel.close(time.monotonic() + 10)

    def exchange(self, line, deadline):
        self.lines.append(line)
        return self._channel.exchange(line, deadline)

    def finish(self):
        self._channel.finish(time.monotonic() + 10)
        self.finished = True


class BlockTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.played = [synthetic(SPEC, placement) for placement in block.PLACEMENTS]

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.destination = self.parent / "block"

    def _run(self, spec=SPEC, *, play=None, measured=MEASURED):
        def played(_spec, placement, run_id):
            return again(self.played[placement], run_id)

        with patched(
            measure_environment=mock.Mock(return_value=measured),
            play_hanchan=mock.Mock(side_effect=play or played),
        ):
            return run_block(self.destination, spec, wheel_path=WHEEL_PATH)

    def _start(self, destination, spec=SPEC, run_id=RUN):
        destination.mkdir()
        (destination / block.STARTED_FILENAME).write_text(
            block._started_text(spec, run_id), encoding="utf-8"
        )

    def _changed(self, placement, **changes):
        item = self.played[placement]
        rows = copy.deepcopy(list(item.teacher_seats))
        rows[0].update(changes)
        played = list(self.played)
        played[placement] = again(item, RUN, rows=rows)
        return played

    def _rejects(self, played, message="", *, spec=SPEC, run_id=RUN):
        """公開の直前に渡しても、何も公開しないこと。"""
        destination = Path(tempfile.mkdtemp(dir=self.parent), "block")
        self._start(destination, spec, run_id)
        kinds = (BlockArtifactError, KyokuRecordError, TeacherStop)
        with self.assertRaisesRegex(kinds, message):
            block._publish(destination, spec, run_id, played)
        self.assertEqual(self._names(destination), {block.STARTED_FILENAME})
        self.assertEqual(self._names(destination.parent), {"block"})

    @staticmethod
    def _names(directory):
        return {item.name for item in directory.iterdir()}

    def _stops(self, destination=None):
        """停止した保存先には、開始の記録と停止の理由だけがあること。"""
        destination = destination or self.destination
        self.assertEqual(self._names(destination), STOPPED_NAMES)
        outcome = destination / block.OUTCOME_DIRNAME
        self.assertEqual(self._names(outcome), {block.STOPPED_FILENAME})
        text = (outcome / block.STOPPED_FILENAME).read_text(encoding="utf-8")
        return json.loads(text)

    def _read(self, written, spec=SPEC):
        return read_block(self.destination, spec, receipt_sha256=written.receipt_sha256)

    def test_block_is_saved_verified_and_summarized(self):
        written = self._run()
        self.assertEqual(self._read(written), written)
        self.assertEqual([p.name for p in self.parent.iterdir()], ["block"])
        self.assertEqual(
            self._names(self.destination),
            {block.STARTED_FILENAME, block.OUTCOME_DIRNAME},
        )
        self.assertEqual(written.records.bindings.lock_digest, SPEC.digest)
        summary = summarize_block(written)
        # 同じ半荘を6配置に使うので、席の合計は両者で打ち消し合う
        self.assertEqual(summary["totals"]["difference_internal"], 0)
        kyokus = len(written.records.hanchans[0]["kyokus"])
        self.assertEqual(summary["teacher"]["decisions"], 12 * kyokus)
        self.assertAlmostEqual(
            summary["teacher"]["mean_cpu_seconds_per_decision"],
            0.004 / kyokus,
        )
        # 和了率・放銃率・平均和了打点・平均放銃失点（#439）が同じ記録から出る
        text = json.dumps(summary["metrics"])
        for name in (
            "win_rate",
            "deal_in_rate",
            "win_hand_points_per_win",
            "deal_in_hand_points_per_deal_in",
            "deal_in_payment_per_deal_in",
        ):
            self.assertIn(name, text)

    def test_a_stop_publishes_nothing_but_the_reason(self):
        def play(_spec, placement, run_id):
            if placement == 4:
                raise TeacherStop(
                    "recovery_unconfirmed", "left", placement=4, seat=1
                ) from TeacherStop("reply_timeout", "slow", placement=4, seat=1)
            return again(self.played[placement], run_id)

        with self.assertRaises(TeacherStop):
            self._run(play=play)
        document = self._stops()
        # 元の異常と、その後の回収の失敗を、起きた順に残す
        self.assertEqual(
            [(item["reason"], item["detail"]) for item in document["stops"]],
            [("reply_timeout", "slow"), ("recovery_unconfirmed", "left")],
        )
        self.assertEqual(document["stops"][0]["context"]["placement"], 4)
        self.assertEqual(document["spec_digest"], SPEC.digest)
        # 止まった後に、同じ保存先で黙ってやり直せない
        with self.assertRaises(FileExistsError):
            self._run()

    def _publish(self):
        return block._publish(self.destination, SPEC, RUN, self.played)

    def test_a_stopped_destination_never_holds_a_result(self):
        external = {"reason": "external"}
        for name in ("write_block", "stop_path"):
            self.assertFalse(hasattr(block, name))

        # 停止した後の、直接の公開
        self._start(self.destination)
        block._stop(self.destination, external)
        with self.assertRaisesRegex(TeacherStop, "already_settled"):
            self._publish()
        self.assertEqual(self._stops(), external)

        # 公開の途中のどの時点で停止が決まっても、成功を返さず、結果も残さない
        real_write, real_rename = block.write_new_artifact_file, Path.rename
        real_read = block._read_result
        for moment in ("receipt", "verify", "rename"):
            self.destination = self.parent / moment

            def stop_once():
                if not (self.destination / block.OUTCOME_DIRNAME).exists():
                    with (
                        patched(write_new_artifact_file=real_write),
                        mock.patch.object(Path, "rename", real_rename),
                    ):
                        block._stop(self.destination, external)

            def write(path, text, moment=moment, stop_once=stop_once):
                if moment == "receipt" and path.name == block.RECEIPT_FILENAME:
                    stop_once()
                real_write(path, text)

            def read(*arguments, moment=moment, stop_once=stop_once):
                verified = real_read(*arguments)
                if moment == "verify":
                    stop_once()
                return verified

            def rename(path, target, moment=moment, stop_once=stop_once):
                if moment == "rename" and target.name == block.OUTCOME_DIRNAME:
                    stop_once()
                return real_rename(path, target)

            self._start(self.destination)
            with (
                self.subTest(moment=moment),
                patched(write_new_artifact_file=write, _read_result=read),
                mock.patch.object(Path, "rename", rename),
                self.assertRaisesRegex(TeacherStop, "already_settled"),
            ):
                self._publish()
            self.assertEqual(self._stops(), external)

    def test_output_that_cannot_be_read_to_its_end_publishes_nothing(self):
        """最後の返答まで正しく終了コードも0だが、出力の終端だけを読めない席がある場合。

        半荘の終わり方だけを見るので、engineの対局は省く。
        """
        for broken in ("stdout", "stderr"):
            self.destination = self.parent / broken
            InProcessBot.created = []
            with (
                self.subTest(broken=broken),
                mock.patch.object(ChannelBot, "broken", broken),
                patched(
                    measure_environment=mock.Mock(return_value=MEASURED),
                    SandboxedBot=ChannelBot,
                    run_hanchan=mock.Mock(),
                    resolve_factory=mock.Mock(return_value=PassivePolicy),
                ),
                self.assertRaisesRegex(TeacherStop, f"output_unreadable: {broken}"),
            ):
                run_block(self.destination, SPEC, wheel_path=WHEEL_PATH)
            (stop,) = self._stops()["stops"]
            self.assertEqual(stop["reason"], "output_unreadable")
            self.assertEqual(
                (stop["context"]["placement"], stop["context"]["seat"]), (0, 1)
            )
            self.assertEqual([b.finished for b in InProcessBot.created], [True, False])
            self.assertEqual(InProcessBot.created[1]._process.returncode, 0)

    def test_a_stop_during_a_run_is_kept_and_the_run_does_not_succeed(self):
        def play(_spec, placement, run_id):
            if placement == 5:
                block._stop(self.destination, {"reason": "external"})
            return again(self.played[placement], run_id)

        with self.assertRaisesRegex(TeacherStop, "already_settled"):
            self._run(play=play)
        self.assertEqual(self._stops(), {"reason": "external"})

    def test_a_published_result_cannot_be_stopped_afterwards(self):
        written = self._run()
        with self.assertRaises(OSError):
            block._stop(self.destination, {"reason": "late"})
        self.assertEqual(self._read(written), written)
        self.assertEqual(self._names(self.destination), STOPPED_NAMES)
        # 手で両方を置いた保存物は読まない
        outcome = self.destination / block.OUTCOME_DIRNAME
        (outcome / block.STOPPED_FILENAME).write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(BlockArtifactError, "the run has stopped"):
            self._read(written)

    def test_a_destination_belongs_to_one_run(self):
        # 強制終了で停止記録が残らなかった保存先も、使い直せない
        self._start(self.destination)
        with self.assertRaises(FileExistsError):
            self._run()
        for spec, run_id in (
            (SPEC, OTHER_RUN),
            (dataclasses.replace(SPEC, seed=472_006), RUN),
        ):
            with self.assertRaisesRegex(TeacherStop, "another run started here"):
                block._publish(self.destination, spec, run_id, self.played)
        self._publish()
        with self.assertRaisesRegex(TeacherStop, "already_settled"):
            self._publish()

    def test_other_errors_and_other_environments_stop_too(self):
        with self.assertRaises(RuntimeError):
            self._run(play=mock.Mock(side_effect=RuntimeError("engine")))
        (stop,) = self._stops()["stops"]
        self.assertEqual(
            (stop["reason"], stop["detail"]),
            ("internal_error", "RuntimeError: engine"),
        )
        for name, measured in {
            "kernel": {**MEASURED, "host": {**MEASURED["host"], "kernel": "7"}},
            "arena": MEASURED,
            "lisjong": MEASURED,
        }.items():
            spec = SPEC
            if name == "arena":
                spec = dataclasses.replace(SPEC, arena_revision="0" * 40)
            if name == "lisjong":
                policy = dataclasses.replace(INCUMBENT, lisjong_revision="0" * 40)
                spec = dataclasses.replace(SPEC, policy=policy)
            self.destination = self.parent / name
            play = mock.Mock()
            with self.assertRaisesRegex(TeacherStop, "environment_mismatch"):
                self._run(spec, play=play, measured=measured)
            play.assert_not_called()
            self.assertEqual(
                self._stops()["stops"][0]["reason"], "environment_mismatch"
            )

    def test_existing_output_is_not_overwritten(self):
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            self._run()
        self.assertEqual(list(self.destination.iterdir()), [])

    def test_missing_extra_repeated_and_reordered_hanchans_are_rejected(self):
        played = self.played
        for case in (
            played[:5],
            played[1:],
            [*played, played[0]],
            [played[1], played[0], *played[2:]],
            [played[0], *played[:5]],
        ):
            with self.subTest(count=len(case)):
                self._rejects(case)

    def test_missing_extra_and_foreign_teacher_records_are_rejected(self):
        first = self.played[0]
        one, two = first.teacher_seats
        for rows in ((one,), (one, two, two), (two, one), (one, one), ()):
            with self.subTest(count=len(rows)):
                changed = again(first, RUN, rows=rows)
                self._rejects([changed, *self.played[1:]], "teacher records")

    def test_hanchans_of_another_run_or_spec_are_rejected(self):
        """局の進み方が同じで、値だけでは区別できない別の対局。"""
        host = {**MEASURED["host"], "kernel": "7"}
        other_spec = dataclasses.replace(SPEC, environment={**MEASURED, "host": host})
        # 環境だけが違う条件で対局したものを、このspecで保存する。またはその逆
        self._rejects(self.played, "foreign_hanchan", spec=other_spec)
        others = [again(item, RUN, other_spec) for item in self.played]
        self._rejects([*self.played[:5], others[5]], "foreign_hanchan")
        # 同じ条件でやり直した別の実行
        rows = copy.deepcopy(list(self.played[3].teacher_seats))
        rows[1]["usage"]["cpu_microseconds"] += 1
        rerun = again(self.played[3], OTHER_RUN, rows=rows)
        head, tail = self.played[:3], self.played[4:]
        self._rejects([*head, rerun, *tail], "foreign_hanchan")
        # その教師の行だけを混ぜる。実行IDを書き換えても、対局した時の記録と合わない
        for run_id, message in (
            (OTHER_RUN, "belongs to another run"),
            (RUN, "recorded when it was played"),
        ):
            mixed = copy.deepcopy(list(self.played[3].teacher_seats))
            mixed[1] = {**rerun.teacher_seats[1], "run_id": run_id}
            item = dataclasses.replace(self.played[3], teacher_seats=tuple(mixed))
            with self.subTest(run_id=run_id):
                self._rejects([*head, item, *tail], message)
        # 局単位recordだけを、教師の行と違う配置の対局に替える
        item = dataclasses.replace(
            self.played[3],
            capture=dataclasses.replace(
                self.played[3].capture, match=self.played[4].capture.match
            ),
            digest=self.played[4].digest,
        )
        self._rejects([*head, item, *tail], "recorded when it was played")

    def test_teacher_records_from_another_game_are_rejected(self):
        # 同じseed・配置・席だが、局の進み方が違う別の対局のやり取り
        other = synthetic(SPEC, 2, SCRIPT_X)
        rows = copy.deepcopy(list(other.teacher_seats))
        self._rejects(
            [
                *self.played[:2],
                again(self.played[2], RUN, rows=rows),
                *self.played[3:],
            ],
            "decisions differ",
        )
        row = copy.deepcopy(self.played[2].teacher_seats[0])
        for pair in row["transcript"]:
            pair[0] = pair[0].replace('"honba": 1,', '"honba": 2,')
        self._rejects(self._changed(2, transcript=row["transcript"]), "rounds differ")

    def test_changed_teacher_records_are_rejected(self):
        row = self.played[1].teacher_seats[0]
        lines = row["transcript"]
        decisions = row["decision_lines"]
        usage = row["usage"]
        shown = copy.deepcopy(lines)
        shown[1][0] = shown[1][0].replace('"?"', '"1m"', 1)
        for message, changes in (
            ("hidden_information", {"transcript": shown}),
            ("decisions differ", {"decision_lines": decisions[:-1]}),
            ("unused action", {"decision_lines": [0, *decisions[1:]]}),
            ("decisions differ", {"decision_lines": decisions[::-1]}),
            ("one whole game", {"transcript": lines[:-1]}),
            ("invalid transcript", {"transcript": [["only one"]]}),
            ("invalid usage", {"usage": {**usage, "cpu_microseconds": 1}}),
            ("invalid usage", {"usage": {**usage, "memory_peak_bytes": 1.5}}),
            ("invalid usage", {"usage": {}}),
            ("replay differs", {"replayed": True}),
            ("unsupported schema", {"schema": "other"}),
            ("invalid teacher record", {"extra": 1}),
        ):
            with self.subTest(message=message):
                self._rejects(self._changed(1, **changes), message)

    def test_tampered_files_are_rejected_on_read(self):
        written = self._run()
        result = self.destination / block.OUTCOME_DIRNAME
        for path in (
            self.destination / block.STARTED_FILENAME,
            result / block.RECEIPT_FILENAME,
            result / block.MANIFEST_FILENAME,
            result / block.SPEC_FILENAME,
            result / block.TEACHER_SEATS_FILENAME,
            result / block.RECORDS_DIRNAME / "manifest.json",
        ):
            with self.subTest(name=path.name):
                original = path.read_bytes()
                path.write_bytes(original.replace(b"4", b"5", 1))
                with self.assertRaises(ValueError):
                    self._read(written)
                path.write_bytes(original)
        for directory in (self.destination, result):
            extra = directory / "extra.json"
            extra.write_text("{}", encoding="utf-8")
            with self.assertRaisesRegex(BlockArtifactError, "unexpected"):
                self._read(written)
            extra.unlink()
        self._read(written)

    def test_consistently_rewritten_files_are_rejected_on_read(self):
        """値と、保存物の中のhashを、つじつまが合うように全部書き換えた場合。"""
        written = self._run()
        result = self.destination / block.OUTCOME_DIRNAME
        rows = copy.deepcopy(list(written.teacher_seats))
        rows[0]["usage"]["cpu_microseconds"] -= 1
        text = "".join(canonical_line(row) for row in rows)
        (result / block.TEACHER_SEATS_FILENAME).write_text(text, encoding="utf-8")

        def rewrite(path, **changes):
            document = json.loads(path.read_text(encoding="utf-8"))
            path.write_text(
                canonical_json_text({**document, **changes}), encoding="utf-8"
            )
            return sha256_bytes(path.read_bytes())

        manifest_sha256 = rewrite(
            result / block.MANIFEST_FILENAME,
            teacher_seats=block._payload(text.encode("utf-8"), len(rows)),
        )
        with self.assertRaisesRegex(BlockArtifactError, "differs from the receipt"):
            self._read(written)
        receipt = result / block.RECEIPT_FILENAME
        document = json.loads(receipt.read_text(encoding="utf-8"))
        first = written.records.hanchans[0], written.records.event_facts[0]
        digest = block.hanchan_digest(written.run_id, SPEC.digest, *first, rows[:2])
        forged = rewrite(
            receipt,
            manifest_sha256=manifest_sha256,
            hanchans=[digest, *document["hanchans"][1:]],
        )
        # 受領記録まで書き換えると、中だけでは見分けられない
        read_block(self.destination, SPEC, receipt_sha256=forged)
        # 保存物の外に控えた値が、それを見つける
        with self.assertRaisesRegex(BlockArtifactError, "the receipt is different"):
            self._read(written)

    def test_a_block_of_another_spec_is_rejected(self):
        written = self._run()
        other_bot = dataclasses.replace(
            BOT, files=(dataclasses.replace(BOT.files[0], sha256="c" * 64),)
        )
        host = {**MEASURED["host"], "systemd": "256"}
        for changes in (
            {"seed": 472_006},
            {"teacher": other_bot},
            {"arena_revision": "0" * 40},
            {"environment": {**MEASURED, "host": host}},
            {"replay_placements": ()},
            {"policy": dataclasses.replace(INCUMBENT, lisjong_revision="0" * 40)},
        ):
            with self.subTest(changes=list(changes)):
                spec = dataclasses.replace(SPEC, **changes)
                self.assertNotEqual(spec.digest, SPEC.digest)
                with self.assertRaisesRegex(BlockArtifactError, "another run started"):
                    self._read(written, spec)


class SpecTest(unittest.TestCase):
    def test_only_known_development_seeds_and_valid_values_are_accepted(self):
        for changes in (
            {"seed": 1},
            {"seed": 800_000},
            {"arena_revision": "main"},
            {"replay_placements": (1, 0)},
            {"replay_placements": (6,)},
            {"teacher": dataclasses.replace(BOT, identity=INCUMBENT.policy_identity)},
            {"policy": dataclasses.replace(INCUMBENT, policy_identity="A B")},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises((ValueError, EngineAabbProtocolError)):
                    dataclasses.replace(SPEC, **changes)


if __name__ == "__main__":
    unittest.main()
