"""教師bot 2席 対 lisjong Policy 2席の1ブロックの実行・保存・検査。

``PlayHanchanTest`` は実engineの1半荘を、同じprocess内の偽bot（隔離なし）とtest用Policyで
回す。ほかは、既存fixtureの合成した半荘に、対応するやり取りを付けて保存と検査を試す。
隔離は ``test_miai_teacher_sandbox`` が確かめる。棋力の確認ではない。
"""

import copy
import dataclasses
import json
import tempfile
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
    InProcessBot,
    PassivePolicy,
)

from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import KyokuRecordError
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
    stop_path,
    summarize_block,
    write_block,
)
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.mjai_stream import WINDS


def patched(**attributes):
    return mock.patch.multiple(block, **attributes)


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
            [json.dumps(line), bot.exchange(json.dumps(line), 1).decode()]
            for line in lines
        ]
        rows.append(
            {
                "decision_lines": decisions,
                "placement": placement,
                "replayed": placement in spec.replay_placements,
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
    return PlayedHanchan(type(base)(**values), tuple(rows))


class PlayHanchanTest(unittest.TestCase):
    def test_one_real_hanchan_with_two_teachers_and_two_policies(self):
        InProcessBot.created, PassivePolicy.created = [], []
        factory = mock.Mock(return_value=PassivePolicy)
        with patched(SandboxedBot=InProcessBot, resolve_factory=factory):
            played = play_hanchan(SPEC, 0)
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
                play_hanchan(SPEC, 5)
        stop = caught.exception
        self.assertEqual(stop.reason, "illegal_action")
        self.assertEqual((stop.context["placement"], stop.context["seat"]), (5, 3))
        self.assertIn('"tsumo"', stop.context["lines"][-1][0])
        self.assertTrue(all(bot.closed for bot in InProcessBot.created))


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
        by_placement = lambda _spec, placement: self.played[placement]  # noqa: E731
        with patched(
            measure_environment=mock.Mock(return_value=measured),
            play_hanchan=mock.Mock(side_effect=play or by_placement),
        ):
            return run_block(self.destination, spec, wheel_path=WHEEL_PATH)

    def _changed(self, placement, **changes):
        item = self.played[placement]
        rows = copy.deepcopy(list(item.teacher_seats))
        rows[0].update(changes)
        played = list(self.played)
        played[placement] = PlayedHanchan(item.capture, tuple(rows))
        return played

    def _rejects(self, played, message=""):
        with self.assertRaisesRegex((BlockArtifactError, TeacherStop), message):
            write_block(self.destination, SPEC, played)
        self.assertEqual(list(self.parent.iterdir()), [])

    def test_block_is_saved_verified_and_summarized(self):
        written = self._run()
        self.assertEqual(read_block(self.destination, SPEC), written)
        self.assertEqual([p.name for p in self.parent.iterdir()], ["block"])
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
        def play(_spec, placement):
            if placement == 4:
                raise TeacherStop(
                    "reply_timeout", "slow", placement=4, seat=1, lines=[]
                )
            return self.played[placement]

        with self.assertRaises(TeacherStop):
            self._run(play=play)
        self.assertEqual(list(self.parent.iterdir()), [stop_path(self.destination)])
        document = json.loads(stop_path(self.destination).read_text(encoding="utf-8"))
        self.assertEqual(document["reason"], "reply_timeout")
        self.assertEqual(document["context"]["placement"], 4)
        self.assertEqual(document["spec_digest"], SPEC.digest)
        # 止まった後に、同じ保存先で黙ってやり直せない
        with self.assertRaises(FileExistsError):
            self._run()

    def test_other_errors_and_other_environments_stop_too(self):
        with self.assertRaises(RuntimeError):
            self._run(play=mock.Mock(side_effect=RuntimeError("engine")))
        document = json.loads(stop_path(self.destination).read_text(encoding="utf-8"))
        self.assertEqual(document["reason"], "internal_error")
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
            self.assertFalse(self.destination.exists())

    def test_existing_output_is_not_overwritten(self):
        self.destination.mkdir()
        with self.assertRaises(FileExistsError):
            self._run()
        with self.assertRaises(FileExistsError):
            write_block(self.destination, SPEC, self.played)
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
                with self.assertRaises((BlockArtifactError, KyokuRecordError)):
                    write_block(self.destination, SPEC, case)
                self.assertEqual(list(self.parent.iterdir()), [])

    def test_missing_extra_and_foreign_teacher_records_are_rejected(self):
        first = self.played[0]
        one, two = first.teacher_seats
        for rows in ((one,), (one, two, two), (two, one), (one, one), ()):
            with self.subTest(count=len(rows)):
                changed = PlayedHanchan(first.capture, rows)
                self._rejects([changed, *self.played[1:]], "teacher records")

    def test_teacher_records_from_another_game_are_rejected(self):
        # 同じseed・配置・席だが、局の進み方が違う別の対局のやり取り
        other = synthetic(SPEC, 2, SCRIPT_X)
        rows = copy.deepcopy(list(other.teacher_seats))
        self._rejects(
            [
                *self.played[:2],
                PlayedHanchan(self.played[2].capture, tuple(rows)),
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
        self._run()
        for name in (
            block.MANIFEST_FILENAME,
            block.SPEC_FILENAME,
            block.TEACHER_SEATS_FILENAME,
            f"{block.RECORDS_DIRNAME}/manifest.json",
        ):
            with self.subTest(name=name):
                path = self.destination / name
                original = path.read_bytes()
                path.write_bytes(original.replace(b"4", b"5", 1))
                with self.assertRaises(ValueError):
                    read_block(self.destination, SPEC)
                path.write_bytes(original)
        extra = self.destination / "extra.json"
        extra.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(BlockArtifactError, "unexpected artifact files"):
            read_block(self.destination, SPEC)
        extra.unlink()
        read_block(self.destination, SPEC)

    def test_a_block_of_another_spec_is_rejected(self):
        self._run()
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
                with self.assertRaisesRegex(BlockArtifactError, "spec is different"):
                    read_block(self.destination, spec)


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
