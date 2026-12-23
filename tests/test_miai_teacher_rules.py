"""段階A専用のルール：Miaiが選べる手との一致、固定した値、取り違えの拒否。

``MiaiAgreementTest`` と ``KnownDifferenceTest`` は、合成した山の局で、engineの合法手と、公開ソースを
読んで書き直したMiaiの条件（``_miai_teacher_legal``）を両方向に比べる。評価用のseed、Policy、botは
使わない。珍しい組み合わせの漏れが無いことの証明ではない。未知の差で違法な手が返れば、対局は止まる。

段階Aの環境（``rules.ENGINE_REVISION``）が要る試験は、Arena全体のengineではskipする。CIでは専用の
job（miai-teacher-stage-a）が、skipなしで通ることを確かめる。
"""

import json
import random
import shutil
import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest import mock

from _engine_aabb_protocol_fixtures import ENVIRONMENT, INCUMBENT, WHEEL_PATH
from _miai_teacher_block_fixtures import synthetic
from _miai_teacher_fixtures import BOT, MEASURED, SPEC, needs_stage_a_engine
from _miai_teacher_legal import NAMES, SEATS, ComparedRound, scripted_wall, waits
from _miai_teacher_positions import KNOWN, STYLES, random_wall
from _miai_teacher_stage_fixtures import MEASURED_PLAN
from lisjong_engine.furiten import FuritenReason
from lisjong_engine.rules import RiichiAnkanPolicy, RuleSet
from lisjong_engine.wind import Wind

from lisjong_arena._artifact_io import canonical_json_text
from lisjong_arena.heuristic_candidate_engine_aabb import protocol
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    AABB_LAYOUT,
    RULES_IDENTITY,
    KyokuRecordError,
)
from lisjong_arena.heuristic_candidate_engine_aabb.lock import (
    EngineAabbLockError,
    _require_environment,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    read_kyoku_records,
)
from lisjong_arena.miai_teacher import block
from lisjong_arena.miai_teacher.block import BlockArtifactError
from lisjong_arena.miai_teacher.rules import ENGINE_REVISION, RULES, stage_a_rules
from lisjong_arena.miai_teacher.stage_a_plan import plan_from_document

E, S, W, N = SEATS

# ---------------------------------------------------------------------------
# 固定した局面。標準ルールでは差が出る場面（KNOWN）を、段階Aのルールで比べる
# ---------------------------------------------------------------------------


def without(changes: dict) -> RuleSet:
    """段階Aのルールから、設定を外したもの。"""
    policy = changes.get("riichi_ankan_policy")
    if policy:
        changes = {**changes, "riichi_ankan_policy": RiichiAnkanPolicy[policy]}
    return replace(stage_a_rules(), **changes)


@needs_stage_a_engine
class KnownDifferenceTest(unittest.TestCase):
    """分かっている差7つと、乱数では滅多に出ない場面を、固定した局面で確かめる。"""

    def test_the_stage_rules_agree_and_each_setting_is_needed(self):
        for name, (position, changes, (side, hand)) in KNOWN.items():
            with self.subTest(name=name):
                compared, seat = position(stage_a_rules())
                engine, miai = compared.options()[seat]
                self.assertEqual(engine.keys(), miai)
                self.assertEqual(hand in miai, side == "only Miai")
                self.assertFalse(compared.differences)

                compared, _ = position(without(changes))
                compared.options()
                self.assertEqual(compared.differences, Counter({(side, hand): 1}))

    def test_a_call_and_a_discard_end_the_temporary_furiten(self):
        """見逃した後、ツモらずに鳴いて打牌しても、同巡フリテンは解ける。"""
        other = "4m 7m 1p 5p 9p 2s 7s 9s E S W N 8m"
        hands = {
            E: "9m 9m 9m 1p 5p 9p 2s 7s 9s E S W N",
            S: "2m 3m P P P 2p 3p 4p C C 4s 5s 6s",
            W: other,
            N: other.replace("5p", "5pr"),
        }
        # 1m・4m待ちを見逃し、中をポンして6sを切る。待ちは変わらない
        wall = scripted_wall(hands, "F F 1m C 1m")
        compared = ComparedRound(wall, stage_a_rules())
        compared.follow((W, "discard 1m drawn"))
        engine, miai = compared.options()[S]
        self.assertTrue("ron" in engine and "ron" in miai)
        compared.play({})
        self.assertEqual(
            compared.state.furiten_reasons(S), frozenset({FuritenReason.TEMPORARY})
        )
        self.assertIn(S, compared.memory.furiten)
        compared.follow((N, "discard C drawn"), (S, "pon"), (S, "discard P"))
        self.assertEqual(compared.state.furiten_reasons(S), frozenset())
        self.assertNotIn(S, compared.memory.furiten)
        self.assertFalse(compared.differences)

    def test_a_chi_that_leaves_no_discard_is_offered_by_neither(self):
        """3副露の南家が、1mをチーできるか。片方の候補を先に除くことはせず、両方の候補を見る。"""
        for left, offered, after in (
            ("2m 3m 4m 4m", set(), None),
            ("2m 3m 4m 5m", {"chi 2m 3m"}, {"discard 5m"}),
        ):
            with self.subTest(left=left):
                compared = self._three_melds(left)
                engine, miai = compared.options()[S]
                for names in (set(engine), miai):
                    chi = {name for name in names if name.startswith("chi")}
                    self.assertEqual(chi, offered)
                if offered:
                    compared.follow((S, "chi 2m 3m"))
                    engine, miai = compared.options()[S]
                    self.assertEqual((set(engine), miai), (after, after))
                self.assertFalse(compared.differences)

    def test_pinfu_without_riichi_needs_a_wait_on_both_sides(self):
        """平和だけの手。両面待ちなら役があり、辺張待ちなら役がない。"""
        other = "4m 7m 1p 5p 9p 2s 7s 9s E S W N 8m"
        for held, last, expected in (("2m 3m", "1m", True), ("1m 2m", "3m", False)):
            with self.subTest(held=held):
                hands = {
                    E: "9m 9m 9m 1p 5p 9p 2s 7s 9s E S W N",
                    S: f"{held} 4m 5m 6m 2p 3p 4p 6s 7s 8s 3s 3s",
                    W: other,
                    N: other.replace("5p", "5pr"),
                }
                wall = scripted_wall(hands, f"F F {last}")
                compared = ComparedRound(wall, stage_a_rules())
                compared.follow((W, f"discard {last} drawn"))
                engine, miai = compared.options().get(S, ({}, set()))
                self.assertEqual(("ron" in engine, "ron" in miai), (expected,) * 2)
                self.assertFalse(compared.differences)

    def test_nobody_can_make_a_fifth_kan(self):
        """東家が1人で4つ槓した後は局が続くが、だれも槓できない。"""
        hands = {
            E: "1m 1m 1m 3p 3p 3p 5s 5s 5s 7m 7m 7m 9p",
            S: "C C C N N N N 2m 5m 8m 2p 5p 8p",
            W: "3m 6m 9m 4p 6p 1p 3s 6s 9s E S W P",
            N: "2m 4m 8m 1p 4p 7p 1s 4s 7s E S W P",
        }
        wall = scripted_wall(hands, "1m F", dead="3p 5sr 7m C")
        compared = ComparedRound(wall, stage_a_rules())
        compared.follow(
            *((E, "ankan 1m"), (E, "ankan 3p"), (E, "ankan 5s"), (E, "ankan 7m")),
            (E, "discard C drawn"),
        )
        for names in compared.options()[S]:
            self.assertEqual(set(names), {"pon"})
        compared.play({})
        engine, miai = compared.options()[S]
        self.assertIn("discard N", engine)
        self.assertNotIn("ankan N", {*engine, *miai})
        self.assertFalse(compared.differences)

    def _three_melds(self, left: str) -> ComparedRound:
        """南家が發・中・白をポンし、``left`` の4枚を持つ。東家が1mを切る。"""
        hands = {
            E: "9m 9m 1p 4p 7p 2s 5s 8s E S W N 6p",
            S: f"P P F F C C 9p 9p 9s {left}",
            W: "7m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
            N: "6m 8m 1p 4p 7p 2s 5s 8s E S W N 6p",
        }
        wall = scripted_wall(hands, "P F C E W 1m")
        compared = ComparedRound(wall, stage_a_rules())
        compared.follow(
            *((E, "discard P drawn"), (S, "pon"), (S, "discard 9s")),
            *((W, "discard F drawn"), (S, "pon"), (S, "discard 9p")),
            *((W, "discard C drawn"), (S, "pon"), (S, "discard 9p")),
            (E, "discard 1m drawn"),
        )
        return compared


# ---------------------------------------------------------------------------
# 乱数で作った局
# ---------------------------------------------------------------------------


def random_choice(rng: random.Random, style: str, compared: ComparedRound) -> dict:
    """場面ごとの選択。聴牌を保つ打牌、鳴き、槓、立直、見逃しを混ぜる。"""
    _, call, kan, reach, win = STYLES[style]
    chance = {"ankan": kan, "kakan": kan, "riichi": reach, "tsumo": win, "ron": win}
    chosen = {}
    for seat, (engine, _) in compared.options().items():
        names = sorted(engine)
        rng.shuffle(names)
        discards = [name for name in names if name.startswith("discard")]
        for name in names:
            kind = name.split()[0]
            if kind != "discard" and rng.random() < chance.get(
                kind, call if not discards else 0.1
            ):
                chosen[seat] = name
                break
        else:
            if discards and rng.random() < 0.85:
                chosen[seat] = min(discards, key=lambda x: _keep(compared, seat, x))
            elif discards:
                chosen[seat] = discards[0]
    return chosen


def _keep(compared: ComparedRound, seat, name: str) -> tuple:
    """聴牌を保ち、浮いた牌から切る順。"""
    held = Counter(tile.tile_type.id for tile in compared.state.hand_tiles(seat))
    kind = NAMES.index(name.split()[1].removesuffix("r"))
    counts = [held[item] for item in range(34)]
    counts[kind] -= 1
    near = [t for t in range(kind - 2, kind + 3) if kind < 27 and t // 9 == kind // 9]
    return (
        not waits(tuple(counts)),
        3 * held[kind] + sum(held[t] for t in near if t != kind),
    )


def random_rounds(
    rule_set, *, seed: int, rounds: int, styles: tuple = tuple(STYLES)
) -> tuple[Counter, Counter]:
    """合成した局を回し、差と、出た手の種類ごとの回数を返す。"""
    rng = random.Random(seed)
    differences, offered = Counter(), Counter()
    for index in range(rounds):
        style = styles[index % len(styles)]
        compared = ComparedRound(
            random_wall(rng, style),
            rule_set,
            round_start_points={
                seat: rng.choice((25_000, 25_000, 1_000, 900)) for seat in SEATS
            },
            dealer_seat=rng.choice(SEATS),
            prevailing_wind=rng.choice(list(Wind)[:3]),
        )
        while not compared.finished:
            compared.play(random_choice(rng, style, compared))
        differences += compared.differences
        offered += compared.offered
        offered["decisions"] += compared.decisions
    return differences, offered


@needs_stage_a_engine
class MiaiAgreementTest(unittest.TestCase):
    def test_random_rounds_offer_the_same_actions(self):
        differences, offered = random_rounds(stage_a_rules(), seed=155, rounds=120)
        self.assertFalse(differences)
        self.assertGreater(offered["decisions"], 5_000)
        for name in (
            *("discard", "riichi", "tsumo", "ron", "ankan", "kakan", "daiminkan"),
            *("pon", "chi", "nine"),
        ):
            self.assertGreater(offered[name], 0, name)

    def test_the_comparison_finds_the_standard_rules(self):
        """標準ルールでは、乱数だけでも差が出ること。何でも一致とする比べ方ではない。"""
        differences, _ = random_rounds(
            RuleSet.default(), seed=155, rounds=60, styles=("orphans", "missed")
        )
        self.assertTrue(differences)


# ---------------------------------------------------------------------------
# 固定した値と、取り違えの拒否
# ---------------------------------------------------------------------------


class FixedRulesTest(unittest.TestCase):
    """engineの版に関係なく確かめられること。"""

    CHANGED = {
        "houtei_after_rinshan_enabled",
        "kokushi_ankan_chankan_enabled",
        "name",
        "riichi_ankan_policy",
        "yakuless_wait_furiten_enabled",
    }

    def test_only_the_named_settings_differ_from_the_formal_rules(self):
        values, formal = RULES["values"], protocol.EXPECTED_RULES
        self.assertEqual(
            {name for name in values if values[name] != formal.get(name)}, self.CHANGED
        )
        self.assertLessEqual(set(formal), set(values))
        self.assertEqual(protocol.document_identity(values), RULES["digest"])

    def test_the_formal_protocol_keeps_its_engine_and_rules(self):
        self.assertNotEqual(ENGINE_REVISION, protocol.ENGINE_REVISION)
        self.assertNotEqual(RULES["digest"], protocol.RULES_DIGEST)
        self.assertEqual(AABB_LAYOUT.rules, RULES_IDENTITY)
        document = {**MEASURED["arena"]}
        _require_environment(document, (INCUMBENT,), ENGINE_REVISION)
        # 既定は正式評価のrevision。段階Aの環境では始められない
        with self.assertRaisesRegex(EngineAabbLockError, "protocol revision"):
            _require_environment(document, (INCUMBENT,))
        _require_environment(ENVIRONMENT, (INCUMBENT,))
        with self.assertRaisesRegex(EngineAabbLockError, "protocol revision"):
            _require_environment(ENVIRONMENT, (INCUMBENT,), ENGINE_REVISION)

    def test_nothing_starts_with_the_formal_engine(self):
        formal = {**MEASURED, "arena": ENVIRONMENT}
        with self.assertRaisesRegex(ValueError, "another lisjong-engine"):
            replace(SPEC, environment=formal)
        with self.assertRaisesRegex(EngineAabbLockError, "protocol revision"):
            replace(MEASURED_PLAN, environment=formal)


@needs_stage_a_engine
class EngineRulesTest(unittest.TestCase):
    def test_the_engine_has_exactly_the_fixed_values(self):
        self.assertEqual(protocol.rules_document(stage_a_rules()), RULES["values"])

    def test_another_default_of_the_engine_is_refused(self):
        other = replace(RuleSet.default(), noten_penalty_total=1_500)
        with (
            mock.patch.object(RuleSet, "default", return_value=other),
            self.assertRaisesRegex(ValueError, "differ from the rules of stage A"),
        ):
            stage_a_rules()

    def test_the_formal_protocol_refuses_this_engine(self):
        with self.assertRaisesRegex(protocol.EngineAabbProtocolError, "field set"):
            protocol.locked_rules()


class MixedUpArtifactTest(unittest.TestCase):
    """ルールとengineの、どちらか片方だけを取り違えた保存物。"""

    FORMAL_RULES = {
        "digest": protocol.RULES_DIGEST,
        "values": protocol.EXPECTED_RULES,
    }

    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.parent = Path(temporary.name)
        cls.receipts = {
            name: cls._write(name, **changes)
            for name, changes in (
                ("right", {"RULES": RULES}),
                ("formal rules", {"RULES": cls.FORMAL_RULES}),
                ("formal engine", {"ENGINE_REVISION": protocol.ENGINE_REVISION}),
            )
        }

    @classmethod
    def _write(cls, name: str, **changes) -> str:
        """``changes`` の値で動いていた時の保存物。中では辻つまが合っている。"""
        if "RULES" in changes:
            changes["LAYOUT"] = replace(block.LAYOUT, rules=changes["RULES"])
        with mock.patch.multiple(block, **changes):
            environment = MEASURED
            if "ENGINE_REVISION" in changes:
                environment = {**MEASURED, "arena": ENVIRONMENT}
            spec = replace(SPEC, environment=environment)
            with mock.patch.multiple(
                block,
                measure_environment=lambda _wheel: environment,
                play_hanchan=lambda spec, placement, run_id, _check: synthetic(
                    spec, placement, run_id=run_id
                ),
            ):
                written = block.run_block(
                    cls.parent / name, spec, wheel_path=WHEEL_PATH
                )
            # 書いた時の条件でなら読める
            block.read_block(
                cls.parent / name, spec, receipt_sha256=written.receipt_sha256
            )
        return written.receipt_sha256

    def _read(self, name: str):
        return block.read_block(
            self.parent / name, SPEC, receipt_sha256=self.receipts[name]
        )

    def test_the_rules_are_saved_with_every_value(self):
        self.assertEqual(self._read("right").spec_digest, SPEC.digest)
        outcome = self.parent / "right" / block.OUTCOME_DIRNAME
        spec = json.loads((outcome / block.SPEC_FILENAME).read_text("utf-8"))
        manifest = json.loads(
            (outcome / block.RECORDS_DIRNAME / "manifest.json").read_text("utf-8")
        )
        plan = MEASURED_PLAN.to_document()
        for document in (spec, manifest, plan):
            self.assertEqual(document["rules"], RULES)
        for document in (spec, plan):
            provenance = document["environment"]["arena"]["provenance"]
            self.assertEqual(provenance["lisjong_engine_revision"], ENGINE_REVISION)

    def test_only_one_side_mixed_up_is_refused(self):
        for name in ("formal rules", "formal engine"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(BlockArtifactError, "another run started here"),
            ):
                self._read(name)

    def test_the_round_records_are_refused_without_the_spec(self):
        """局単位の記録だけを見ても、ルールの違いで拒否する。"""
        for name, layout in (
            ("right", replace(block.LAYOUT, rules=RULES_IDENTITY)),
            ("right", replace(block.LAYOUT, rules=self.FORMAL_RULES)),
            ("formal rules", block.LAYOUT),
        ):
            records = self.parent / name / block.OUTCOME_DIRNAME / block.RECORDS_DIRNAME
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(KyokuRecordError, "manifest.rules mismatch"),
            ):
                read_kyoku_records(records, event_facts_required=True, layout=layout)

    def test_a_value_of_another_type_is_refused(self):
        """``true`` を ``1`` に変えただけの保存物。Pythonの比較では同じになる。"""
        values = {**RULES["values"], "houtei_after_rinshan_enabled": 1}
        rules = {**RULES, "values": values}
        self.assertEqual(rules, RULES)
        document = json.loads(canonical_json_text(MEASURED_PLAN.to_document()))
        with self.assertRaisesRegex(ValueError, "differs from this bot"):
            plan_from_document({**document, "rules": rules}, BOT)

        saved = self.parent / "right" / block.OUTCOME_DIRNAME / block.RECORDS_DIRNAME
        records = self.parent / "another type"
        shutil.copytree(saved, records)
        path = records / "manifest.json"
        manifest = json.loads(path.read_text("utf-8"))
        for changed, refused in ((RULES, False), (rules, True)):
            text = canonical_json_text({**manifest, "rules": changed})
            path.write_text(text, encoding="utf-8", newline="\n")
            with self.subTest(refused=refused):
                if refused:
                    with self.assertRaisesRegex(KyokuRecordError, "manifest.rules"):
                        self._records(records)
                else:
                    self._records(records)

    def _records(self, path: Path):
        return read_kyoku_records(path, event_facts_required=True, layout=block.LAYOUT)

    def test_a_plan_with_other_rules_or_engine_is_refused(self):
        document = json.loads(canonical_json_text(MEASURED_PLAN.to_document()))
        self.assertEqual(plan_from_document(document, BOT).digest, MEASURED_PLAN.digest)
        formal = {**MEASURED, "arena": ENVIRONMENT}
        for changes, error, message in (
            ({"rules": self.FORMAL_RULES}, ValueError, "differs from this bot"),
            ({"environment": formal}, EngineAabbLockError, "protocol revision"),
        ):
            with (
                self.subTest(changes=list(changes)),
                self.assertRaisesRegex(error, message),
            ):
                plan_from_document({**document, **changes}, BOT)


if __name__ == "__main__":
    unittest.main()
