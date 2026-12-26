"""Issue #663: RiichiLab対局の1席分のレビュー記録。すべて合成dataで検査する。"""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _riichilab_review_fixtures import (
    GAME_ID,
    NAMES,
    RUNTIME,
    STARTS_ENV,
    ExitOnPassPolicy,
    FakeTransport,
    NotAnActionPolicy,
    OtherSeatPolicy,
    RaiseOnPassPolicy,
    SleepOnPassPolicy,
    broken_factory,
    catalog,
    flaky_start_factory,
    game_info,
    info_bytes,
    log_bytes,
    server_log,
)
from _riichilab_source_pilot_fixtures import (
    chi_log,
    future_divergent_logs,
    hidden_variant_logs,
    multi_ron_log,
    normal_discard_log,
    pon_log,
    riichi_log,
    ron_log,
    tsumo_win_log,
    unknown_event_log,
)
from lisjong.policy_contract import DiscardAction, PassAction, Seat, Tile, TileType
from lisjong.policy_contract.tile import TileCategory

from lisjong_arena.policy_catalog import POLICY_CATALOG
from lisjong_arena.riichilab_corpus.http import HttpTransportError
from lisjong_arena.riichilab_corpus.models import CorpusError
from lisjong_arena.riichilab_review.builder import (
    EXCLUDED_GAMES_FILENAME,
    GAME_MODE,
    STABLE_POLICY,
    build_review,
)
from lisjong_arena.riichilab_review.errors import ReviewError
from lisjong_arena.riichilab_review.evaluation import evaluate_decisions
from lisjong_arena.riichilab_review.record import (
    agreement_between,
    load_review_record,
    parse_review_document,
)
from lisjong_arena.riichilab_review.source import (
    license_value,
    parse_game_info,
    parse_game_reference,
    resolve_subject,
)
from lisjong_arena.riichilab_source_pilot.materialization import materialize_game

INFO_URL = f"https://api.riichi.dev/api/v1/games/{GAME_ID}"
LOG_URL = f"https://logs.riichi.dev/playtest-logs/2026/12/25/{GAME_ID}.jsonl.gz"


class ReviewCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.output = self.root / "out"

    def build(self, events=None, *, output=None, **options):
        if events is not None:
            path = self.root / "input.jsonl.gz"
            path.write_bytes(log_bytes(events))
            options["log_file"] = path
        if "player_id" not in options:
            options.setdefault("player_name", NAMES[0])
        return build_review(
            self.output if output is None else output,
            runtime=RUNTIME,
            time_limit_seconds=options.pop("time_limit_seconds", 30.0),
            catalog=options.pop("catalog", catalog()),
            **options,
        )

    def reviews(self) -> list[Path]:
        return sorted(self.output.glob("reviews/**/*"))

    def excluded(self) -> list[dict]:
        path = self.output / EXCLUDED_GAMES_FILENAME
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


class SourceTest(unittest.TestCase):
    def test_game_reference_accepts_only_the_game_page_or_a_uuid(self) -> None:
        for text in (GAME_ID, GAME_ID.upper(), f"https://riichi.dev/games/{GAME_ID}/"):
            self.assertEqual(parse_game_reference(text), GAME_ID)
        for text in (
            "",
            "663",
            GAME_ID.replace("-", ""),
            f"http://riichi.dev/games/{GAME_ID}",
            f"https://riichi.dev.example/games/{GAME_ID}",
            f"https://riichi.dev/players/{GAME_ID}",
            f"https://riichi.dev/games/{GAME_ID}/../x",
        ):
            with self.subTest(text=text), self.assertRaises(ReviewError):
                parse_game_reference(text)

    def test_log_url_uses_game_type_and_utc_date(self) -> None:
        for game_type, directory in (
            ("playtest", "playtest-logs"),
            ("ranked", "mjai-logs"),
        ):
            for played_at in ("2026-12-25T23:30:00", "2026-12-26T08:30:00+09:00"):
                info = parse_game_info(
                    info_bytes(game_type=game_type, played_at=played_at),
                    game_id=GAME_ID,
                )
                self.assertEqual(
                    info.log_url,
                    f"https://logs.riichi.dev/{directory}/2026/12/25/"
                    f"{GAME_ID}.jsonl.gz",
                )

    def test_unknown_game_info_is_rejected(self) -> None:
        players = game_info()["players"]
        both = [{**players[0], "bot_id": 1}, *players[1:]]
        for changes in (
            {"id": "00000000-0000-4000-8000-000000000001"},
            {"game_type": "casual"},
            {"game_type": None},
            {"player_count": 3},
            {"played_at": "yesterday"},
            {"players": players[:3]},
            {"players": [players[0], *players[:3]]},
            {"players": both},
        ):
            with self.subTest(changes=changes), self.assertRaises(ReviewError):
                parse_game_info(info_bytes(**changes), game_id=GAME_ID)
        for payload in (b"[]", b"{}", b'{"ok": false, "data": {}}', b"not json"):
            with self.subTest(payload=payload), self.assertRaises(ReviewError):
                parse_game_info(payload, game_id=GAME_ID)

    def test_subject_must_be_exactly_one_seat(self) -> None:
        info = parse_game_info(info_bytes(), game_id=GAME_ID)
        by_id = resolve_subject(info=info, log_names=NAMES, player_id="human-1")
        self.assertEqual((by_id.seat, by_id.kind, by_id.rank), (0, "human", 4))
        self.assertTrue(by_id.name_confirmed_by_log)
        by_name = resolve_subject(info=info, log_names=None, player_name=NAMES[2])
        self.assertEqual((by_name.seat, by_name.kind), (2, "bot"))
        self.assertIsNone(by_name.name_confirmed_by_log)
        renamed = ("former name", *NAMES[1:])
        former = resolve_subject(
            info=None, log_names=renamed, player_name="former name"
        )
        self.assertEqual((former.seat, former.player_id), (0, None))

        twins = game_info()["players"]
        twins[1]["bot_name"] = NAMES[0]
        ambiguous = parse_game_info(info_bytes(players=twins), game_id=GAME_ID)
        swapped = (NAMES[1], NAMES[0], *NAMES[2:])
        for options in (
            {"info": ambiguous, "log_names": None, "player_name": NAMES[0]},
            {"info": info, "log_names": NAMES, "player_name": "synthetic"},
            {"info": info, "log_names": NAMES, "player_id": "101"},
            {"info": info, "log_names": swapped, "player_id": "human-1"},
            {"info": info, "log_names": renamed, "player_id": "human-1"},
            {"info": info, "log_names": renamed, "player_name": NAMES[0]},
            {"info": None, "log_names": NAMES, "player_id": "human-1"},
            {"info": None, "log_names": None, "player_name": NAMES[0]},
            {"info": None, "log_names": ("x", "x", "y", "z"), "player_name": "x"},
            {"info": info, "log_names": NAMES},
        ):
            with self.subTest(options=options), self.assertRaises(ReviewError):
                resolve_subject(**options)

    def test_license_follows_the_cutoff_and_defaults_to_the_strict_terms(self) -> None:
        cutoff = datetime(2026, 12, 13, tzinfo=timezone.utc)
        self.assertEqual(license_value(cutoff)["id"], "CC-BY-4.0")
        before = datetime(2026, 12, 12, 23, 59, tzinfo=timezone.utc)
        for played_at in (before, None):
            value = license_value(played_at)
            self.assertNotEqual(value["id"], "CC-BY-4.0")
            self.assertEqual(value["redistribution"], "not_permitted")


class BuildTest(ReviewCase):
    def test_record_keeps_decisions_and_answers_apart(self) -> None:
        built = self.build(server_log(normal_discard_log()))
        record = load_review_record(built.path)
        self.assertEqual(record.document, built.record.document)
        self.assertEqual(record.subject_seat, Seat(0))
        first = record.decisions[0]
        nine_sou = Tile(TileType(TileCategory.SOUZU, 9))
        self.assertEqual(
            first.actual_action, DiscardAction(Seat(0), nine_sou, tsumogiri=True)
        )
        discards = first.value["efficiency"]["discards"]
        self.assertEqual(
            len(discards),
            sum(isinstance(a, DiscardAction) for a in first.legal_actions),
        )
        document = record.document
        hands = document["answers"]["decisions"][0]["other_hands"]
        self.assertEqual([hand["seat"] for hand in hands], [1, 2, 3])
        self.assertEqual([len(hand["concealed_tiles"]) for hand in hands], [13] * 3)
        self.assertEqual(
            document["answers"]["final"],
            {
                "published_score": None,
                "scores": [24000, 26000, 25000, 25000],
                "subject_rank": 4,
                "subject_rank_source": "log_scores",
            },
        )
        # 他のプレーヤーの表示名は、どの区画にも残さない。
        text = built.path.read_text("utf-8")
        for name in NAMES[1:]:
            self.assertNotIn(name, text)
        self.assertEqual(document["runtime"], RUNTIME)
        self.assertEqual(document["policy"]["catalog_identity"], STABLE_POLICY)

    def test_decisions_do_not_depend_on_hidden_hands_future_or_names(self) -> None:
        def decisions(name: str, events: list[dict], **start) -> list[dict]:
            built = self.build(
                server_log(events, **start), output=self.root / f"out-{name}"
            )
            values = copy.deepcopy(built.record.document["decisions"])
            for value in values:
                value["policy_choice"].pop("elapsed_ms", None)
            self.answers[name] = built.record.document["answers"]
            return values

        self.answers = {}
        variant_a, variant_b = hidden_variant_logs()
        hidden_a = decisions("hidden-a", variant_a)
        self.assertTrue(hidden_a)
        self.assertEqual(hidden_a, decisions("hidden-b", variant_b))
        self.assertNotEqual(
            self.answers["hidden-a"]["decisions"], self.answers["hidden-b"]["decisions"]
        )

        short, long = future_divergent_logs()
        before = decisions("short", short)
        self.assertTrue(before)
        self.assertEqual(before, decisions("long", long)[: len(before)])

        renamed = [NAMES[0], "another-1", "another-2", "another-3"]
        self.assertEqual(hidden_a, decisions("names", variant_a, names=renamed))

    def test_call_and_implicit_pass_are_recorded(self) -> None:
        called = self.build(
            server_log(chi_log()), output=self.root / "chi", player_name=NAMES[1]
        ).record
        self.assertEqual(
            [decision.kind for decision in called.decisions],
            ["call_response", "post_call_discard"],
        )
        self.assertFalse(called.decisions[0].value["actual_is_implicit_pass"])

        passed = self.build(
            server_log(normal_discard_log()),
            output=self.root / "pass",
            player_name=NAMES[1],
        ).record
        implicit = [
            decision
            for decision in passed.decisions
            if decision.value["actual_is_implicit_pass"]
        ]
        self.assertTrue(implicit)
        for decision in implicit:
            self.assertIsInstance(decision.actual_action, PassAction)

    def test_round_results_are_seen_from_the_subject(self) -> None:
        cases = (
            (ron_log(), 0, "deal_in", [(3, 0)]),
            (ron_log(), 3, "ron_win", [(3, 0)]),
            (multi_ron_log(), 0, "deal_in", [(1, 0), (3, 0)]),
            (tsumo_win_log(), 0, "tsumo_win", [(0, None)]),
            (riichi_log(), 0, "draw", []),
        )
        for number, (events, seat, result, wins) in enumerate(cases):
            with self.subTest(number=number):
                record = self.build(
                    server_log(events),
                    output=self.root / f"round-{number}",
                    player_name=NAMES[seat],
                ).record
                (answer,) = record.document["answers"]["rounds"]
                self.assertEqual(answer["subject_result"], result)
                self.assertEqual(
                    [(win["winner"], win["from_seat"]) for win in answer["wins"]], wins
                )
                self.assertEqual(answer["end_scores"], [24000, 26000, 25000, 25000])

    def test_tied_final_score_has_no_guessed_rank(self) -> None:
        events = server_log(normal_discard_log(), scores=(25000,) * 4)
        final = self.build(events).record.document["answers"]["final"]
        self.assertIsNone(final["subject_rank"])

    def test_nothing_is_written_when_the_input_is_not_certain(self) -> None:
        hidden = server_log(normal_discard_log())
        hidden[1]["tehais"][2] = ["?"] * 13
        without_id = server_log(normal_discard_log())
        del without_id[0]["game_uuid"]
        good = server_log(normal_discard_log())
        cases = {
            "unknown event": (server_log(unknown_event_log()), {}),
            "hidden hand": (hidden, {}),
            "no game id": (without_id, {}),
            "other game": (good, {"game_id": GAME_ID[:-1] + "4"}),
            "other mode": (server_log(normal_discard_log(), game_mode="3p"), {}),
            "unknown player": (good, {"player_name": "nobody"}),
            "id without info": (good, {"player_id": "human-1"}),
            "no log": (None, {"game_id": GAME_ID}),
            "no game": (None, {}),
        }
        for name, (events, options) in cases.items():
            with self.subTest(name), self.assertRaises((ReviewError, CorpusError)):
                self.build(events, **options)
            self.assertEqual(self.reviews(), [])
        # 牌譜を開いた対局は、記録を作れなくても除外対象に残る。
        rows = self.excluded()
        self.assertEqual({row["game_id"] for row in rows}, {GAME_ID})
        self.assertEqual(len({row["log_sha256"] for row in rows}), len(rows))

    def test_output_must_be_outside_git_and_is_not_overwritten(self) -> None:
        events = server_log(normal_discard_log())
        worktree = self.root / "worktree"
        (worktree / ".git").mkdir(parents=True)
        (worktree / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        with self.assertRaises(CorpusError):
            self.build(events, output=worktree / "out")
        self.assertFalse((worktree / "out").exists())

        built = self.build(events)
        before = built.path.read_bytes()
        with self.assertRaisesRegex(ReviewError, "上書きしません"):
            self.build(events)
        self.assertEqual(built.path.read_bytes(), before)
        self.assertEqual(len(self.excluded()), 1)

        # 同じ対局でも牌譜のbyte列が違えば、除外一覧に別の行を残す。
        with self.assertRaisesRegex(ReviewError, "上書きしません"):
            self.build(server_log(normal_discard_log(), scores=(1, 2, 3, 4)))
        rows = self.excluded()
        self.assertEqual([row["game_id"] for row in rows], [GAME_ID] * 2)
        self.assertEqual(len({row["log_sha256"] for row in rows}), 2)

    def test_unreadable_exclusion_list_stops_the_build(self) -> None:
        self.output.mkdir()
        (self.output / EXCLUDED_GAMES_FILENAME).write_text("broken\n")
        with self.assertRaises(CorpusError):
            self.build(server_log(normal_discard_log()))
        self.assertEqual(self.reviews(), [])


class FetchTest(ReviewCase):
    def test_one_game_is_fetched_once_and_then_reused(self) -> None:
        payload = log_bytes(server_log(normal_discard_log()))
        transport = FakeTransport({INFO_URL: info_bytes(), LOG_URL: payload})
        built = self.build(game_id=GAME_ID, player_id="human-1", transport=transport)
        self.assertEqual(transport.urls, [INFO_URL, LOG_URL])
        document = built.record.document
        self.assertEqual(document["source"]["log_origin"], "fetched")
        self.assertEqual(document["source"]["log_url"], LOG_URL)
        self.assertEqual(document["source"]["license"]["id"], "CC-BY-4.0")
        self.assertEqual(document["game"]["game_type"], "playtest")
        self.assertEqual(document["answers"]["final"]["subject_rank"], 4)
        self.assertEqual(
            document["answers"]["final"]["subject_rank_source"], "game_info"
        )
        self.assertEqual(
            (self.output / "logs" / f"{GAME_ID}.jsonl.gz").read_bytes(), payload
        )

        again = self.build(game_id=GAME_ID, player_name=NAMES[1], transport=transport)
        self.assertEqual(len(transport.urls), 2)
        self.assertEqual(again.record.document["source"]["log_origin"], "saved")
        self.assertEqual(again.record.document["subject"]["kind"], "bot")

    def test_failed_fetch_leaves_no_record(self) -> None:
        without_id = server_log(normal_discard_log())
        del without_id[0]["game_uuid"]
        other_game = server_log(
            normal_discard_log(), game_uuid="00000000-0000-4000-8000-000000000001"
        )
        for name, responses, error in (
            ("no info", {}, HttpTransportError),
            ("no log", {INFO_URL: info_bytes()}, HttpTransportError),
            ("bad log", {INFO_URL: info_bytes(), LOG_URL: b"x"}, CorpusError),
            ("unknown type", {INFO_URL: info_bytes(game_type="other")}, ReviewError),
            (
                "no game id in log",
                {INFO_URL: info_bytes(), LOG_URL: log_bytes(without_id)},
                ReviewError,
            ),
            (
                "other game in log",
                {INFO_URL: info_bytes(), LOG_URL: log_bytes(other_game)},
                ReviewError,
            ),
        ):
            with self.subTest(name):
                self.output = self.root / name
                with self.assertRaises(error):
                    self.build(
                        game_id=GAME_ID,
                        player_id="human-1",
                        transport=FakeTransport(responses),
                    )
                self.assertEqual(self.reviews(), [])

        # 保存済みの牌譜も、同じ確認を通らなければ使わない。
        with self.assertRaisesRegex(ReviewError, "game_uuid"):
            self.output = self.root / "no game id in log"
            self.build(game_id=GAME_ID, player_id="human-1")
        self.assertEqual(self.reviews(), [])


class EvaluationTest(unittest.TestCase):
    def decisions(self) -> list:
        """見送れる応答1件と、見送りのない打牌1件。"""
        observed: list = []
        materialize_game(
            pon_log(),
            game_id=GAME_ID,
            target_seats={Seat(2): 0},
            game_mode=GAME_MODE,
            decision_observer=observed.append,
        )
        self.assertEqual(
            [item.decision_kind.value for item in observed],
            ["call_response", "post_call_discard"],
        )
        return [item.decision for item in observed]

    def test_failures_become_not_evaluated_and_the_rest_continues(self) -> None:
        decisions = self.decisions()
        for factory, limit, reason, detail in (
            (SleepOnPassPolicy, 2.0, "timeout", None),
            (RaiseOnPassPolicy, 30.0, "policy_error", "RuntimeError"),
            (OtherSeatPolicy, 30.0, "policy_error", "PolicyActionValidationError"),
            (NotAnActionPolicy, 30.0, "policy_error", "PolicyActionValidationError"),
            (ExitOnPassPolicy, 30.0, "worker_failed", None),
        ):
            with self.subTest(reason=reason):
                failed, evaluated = evaluate_decisions(
                    catalog(factory)[STABLE_POLICY],
                    decisions,
                    time_limit_seconds=limit,
                    workers=1,
                )
                self.assertIsNone(failed.action)
                self.assertEqual((failed.reason, failed.detail), (reason, detail))
                self.assertEqual(evaluated.action, decisions[1].legal_actions[0])
                self.assertIsNone(evaluated.reason)

    def test_worker_that_cannot_start_stops_the_build(self) -> None:
        with self.assertRaisesRegex(ReviewError, "起動できません"):
            evaluate_decisions(
                catalog(broken_factory)[STABLE_POLICY],
                self.decisions(),
                time_limit_seconds=30.0,
                workers=2,
            )

    def test_restart_failure_keeps_finished_evaluations(self) -> None:
        """1件目の時間切れの後、作り直したprocessが起動に失敗する。"""
        passable, discard = self.decisions()
        first = discard.legal_actions[0]
        for name, plan, expected in (
            ("recovers", "oxxo", [(first, None), (None, None), (first, None)]),
            (
                "never recovers",
                "oxxx",
                [(first, None), (None, None), (None, "startup_failed")],
            ),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as directory:
                starts = {STARTS_ENV: f"{directory}|{plan}"}
                with mock.patch.dict(os.environ, starts):
                    outcomes = evaluate_decisions(
                        catalog(flaky_start_factory)[STABLE_POLICY],
                        [discard, passable, discard],
                        time_limit_seconds=2.0,
                        workers=1,
                    )
                self.assertEqual(
                    [(outcome.action, outcome.detail) for outcome in outcomes],
                    expected,
                )
                self.assertEqual(outcomes[1].reason, "timeout")
                self.assertEqual(len(os.listdir(directory)), len(plan))

    def test_stable_policy_runs_in_the_worker(self) -> None:
        decisions = self.decisions()
        outcomes = evaluate_decisions(
            POLICY_CATALOG[STABLE_POLICY],
            decisions,
            time_limit_seconds=120.0,
            workers=2,
        )
        for decision, outcome in zip(decisions, outcomes, strict=True):
            self.assertIn(outcome.action, decision.legal_actions)


class RecordTest(ReviewCase):
    def test_not_evaluated_differs_from_agreement(self) -> None:
        record = self.build(
            server_log(pon_log()),
            player_name=NAMES[2],
            catalog=catalog(RaiseOnPassPolicy),
        ).record
        failed, evaluated = record.decisions
        self.assertIsNone(failed.policy_action)
        self.assertEqual(failed.value["policy_choice"]["status"], "not_evaluated")
        self.assertNotIn("agreement", failed.value["policy_choice"])
        self.assertIsNotNone(evaluated.policy_action)

    def test_agreement_ignores_only_the_tsumogiri_flag(self) -> None:
        five = TileType(TileCategory.MANZU, 5)
        hand = DiscardAction(Seat(0), Tile(five), tsumogiri=False)
        drawn = DiscardAction(Seat(0), Tile(five), tsumogiri=True)
        red = DiscardAction(Seat(0), Tile(five, is_red=True), tsumogiri=False)
        self.assertEqual(agreement_between(hand, hand), "exact")
        self.assertEqual(agreement_between(hand, drawn), "same_tile")
        self.assertEqual(agreement_between(hand, red), "different")
        self.assertEqual(agreement_between(hand, PassAction(Seat(0))), "different")

    def test_unknown_or_inconsistent_records_are_rejected(self) -> None:
        document = self.build(server_log(normal_discard_log())).record.document

        def change(path: tuple, value: object) -> dict:
            changed = copy.deepcopy(document)
            target = changed
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            return changed

        decision = document["decisions"][0]
        other = "exact" if decision["policy_choice"]["agreement"] != "exact" else "x"
        cases = {
            "schema": change(("schema",), "other"),
            "version": change(("schema_version",), 2),
            "bool version": change(("schema_version",), True),
            "extra field": change(("extra",), 1),
            "leaked field": change(("decisions", 0, "other_hands"), []),
            "action range": change(("decisions", 0, "actual_action_index"), 99),
            "agreement": change(("decisions", 0, "policy_choice", "agreement"), other),
            "implicit pass": change(("decisions", 0, "actual_is_implicit_pass"), True),
            "name mismatch": change(("subject", "name_confirmed_by_log"), False),
            "ukeire": change(
                ("decisions", 0, "efficiency", "discards", 0, "ukeire_count"), 999
            ),
            "missing discard": change(("decisions", 0, "efficiency", "discards"), []),
            "subject seat": change(("subject", "seat"), 1),
            "answer count": change(("answers", "decisions"), []),
            "round result": change(("answers", "rounds", 0, "subject_result"), "won"),
            "exclusion": change(("independent_evaluation_exclusion", "game_id"), "x"),
        }
        parse_review_document(copy.deepcopy(document))
        for name, value in cases.items():
            with self.subTest(name), self.assertRaises(ReviewError):
                parse_review_document(value)

        broken = self.root / "broken.json"
        broken.write_text('{"schema": 1, "schema": 2}', encoding="utf-8")
        with self.assertRaises(ReviewError):
            load_review_record(broken)

    def test_saved_record_is_readable_without_riichienv(self) -> None:
        path = self.build(server_log(normal_discard_log())).path
        script = (
            "import sys\n"
            "sys.modules['riichienv'] = None\n"
            "from lisjong_arena.riichilab_review.record import load_review_record\n"
            "record = load_review_record(sys.argv[1])\n"
            "print(len(record.decisions), type(record.decisions[0].policy_input).__name__)\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", script, str(path)],
            capture_output=True,
            text=True,
            timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split()[1], "PolicyInput")


if __name__ == "__main__":
    unittest.main()
