"""教師2席と自作席2席の1半荘と、その記録の検査（#654 段階C）。山・Policy・教師はすべて合成。"""

import copy
import dataclasses
import itertools
import json
import random
import unittest
from collections import Counter
from unittest import mock

from _miai_teacher_fixtures import (
    ARENA_REVISION,
    BOT,
    MEASURED,
    InProcessBot,
    needs_stage_a_engine,
)
from _miai_teacher_positions import FULL_WALL, SyntheticMatch, random_wall
from lisjong.policy_contract import DiscardAction, PassAction, RonAction
from test_miai_teacher_own_seat import RandomPolicy

from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import canonical_line
from lisjong_arena.miai_teacher import block, own_games
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.mjai_stream import require_visible
from lisjong_arena.miai_teacher.own_games import (
    OwnGames,
    OwnGameSpec,
    comparable,
    read_own_hanchan,
    require_same_requests,
)
from lisjong_arena.miai_teacher.own_seat import read_record

REFUSED = (EngineAabbRecordError, ValueError)
RUN, OTHER_RUN = "0" * 32, "1" * 32
OWN = {"configuration": {"model_sha256": "d" * 64}, "identity": "own-test-v1"}
ENVIRONMENT = {
    **MEASURED,
    "arena": {
        **MEASURED["arena"],
        "provenance": {
            **MEASURED["arena"]["provenance"],
            "lisjong_arena_revision": ARENA_REVISION,
        },
    },
}
SPEC = OwnGameSpec(
    seed=0,
    teacher=BOT,
    own=canonical_line(OWN),
    arena_revision=ARENA_REVISION,
    environment=canonical_line(ENVIRONMENT),
    plan_digest="2" * 64,
)


class OwnPolicy(RandomPolicy):
    participant = OWN


def playing(style: str, *, bot=InProcessBot, environment=ENVIRONMENT):
    """台帳のseedを使わず、合成した山で対局する。"""

    def match(seed, rules):
        rng = random.Random(f"own games {style}")
        walls = (random_wall(rng, style, live=FULL_WALL) for _ in itertools.count())
        return SyntheticMatch(walls, rules=rules)

    return (
        mock.patch.multiple(
            block, SandboxedBot=bot, measure_environment=lambda path: environment
        ),
        mock.patch.multiple(own_games, MatchState=match, own_scope=lambda: "x.scope"),
    )


def play(
    style,
    placement,
    number=0,
    *,
    run_id=RUN,
    policy=None,
    check=lambda: None,
    **patches,
):
    InProcessBot.created = []
    first, second = playing(style, **patches)
    with first, second:
        games = OwnGames(
            SPEC,
            policy or (lambda i: OwnPolicy(random.Random(f"{number} {i}"), 0.5)),
            wheel_path="unused",
            check=check,
        )
        return games.play(placement, run_id)


@needs_stage_a_engine
class OwnGamesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 加槓・暗槓への応答を含む。教師は鳴かず、ツモ切りだけをする
        cls.games = [("riichi", 2), ("last tiles", 4, 1), ("calls", 5), ("calls", 1, 1)]
        cls.data = {game: play(*game) for game in cls.games}

    def _read(self, data, placement, **changes):
        given = {"spec": SPEC, "placement": placement, "run_id": RUN, **changes}
        return read_own_hanchan(data, **given)

    def test_a_hanchan_is_saved_and_read(self):
        kinds, rounds = Counter(), 0
        for (_, placement, *_), data in self.data.items():
            found = self._read(data, placement)
            document = json.loads(data)
            self.assertEqual(
                {x.seat for x in found.own_seats}
                | {row["seat"] for row in found.teacher_seats},
                {0, 1, 2, 3},
            )
            for record, requests in zip(
                found.own_seats, document["requests"], strict=True
            ):
                self.assertEqual(len(record.decisions), len(requests))
                kinds.update(item["kind"] for item in requests)
                rounds = max(rounds, requests[-1]["round"])
        self.assertEqual(
            set(kinds),
            {
                *("turn", "riichi_discard", "discard_reaction"),
                *("kakan_reaction", "ankan_reaction"),
            },
        )
        self.assertGreater(rounds, 3)

    def test_only_the_values_of_the_run_may_change(self):
        game = self.games[0]
        again = play(*game, run_id=OTHER_RUN)
        self.assertNotEqual(again, self.data[game])
        self.assertEqual(comparable(again), comparable(self.data[game]))
        self.assertNotIn(OTHER_RUN.encode(), comparable(again))
        with self.assertRaisesRegex(TeacherStop, "another run"):
            self._read(again, game[1])
        with self.assertRaises(ValueError):
            comparable(again[:-10])

    def test_a_record_of_something_else_is_refused(self):
        (_, placement, *_), data = next(iter(self.data.items()))
        other = dataclasses.replace(SPEC, plan_digest="3" * 64)
        model = dataclasses.replace(
            SPEC, own=canonical_line({**OWN, "configuration": {}})
        )
        for name, changes in {
            "placement": {"placement": placement + 1},
            "plan": {"spec": other},
            "model": {"spec": model},
            "seed": {"spec": dataclasses.replace(SPEC, seed=1)},
            "run": {"run_id": OTHER_RUN},
        }.items():
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                self._read(data, **{"placement": placement, **changes})
        with self.assertRaises(ValueError):
            self._read(data, 6)

    # -- 判断と、engineが求めた手 -------------------------------------------

    def _changed(self, game, change, message="", *, readable=True):
        document = json.loads(self.data[game])
        change(document)
        if readable:  # 自席の記録だけでは気づけない変更であること
            for record in document["own_seats"]:
                read_record(record)
        with self.assertRaisesRegex(TeacherStop, message):
            self._read(canonical_line(document).encode(), game[1])

    def test_a_lost_reaction_is_found_even_when_the_totals_agree(self):
        game = self.games[0]

        def lose(document, *, also=None):
            own = document["own_seats"][0]
            passes = self._inner_passes(own)
            del own["decisions"][passes[0]]
            if also is not None:  # 別の1件も消し、総数だけを合わせる
                del document["requests"][0][passes[also]]
                for name in ("selector_call_counts", "policy_call_counts"):
                    document["hanchan"][name][own["seat"]] -= 1

        self._changed(game, lose, "request")
        self._changed(game, lambda d: lose(d, also=1), "request .* differs")
        self._changed(game, lambda d: lose(d, also=-1), "request .* differs")

    @staticmethod
    def _inner_passes(own) -> list[int]:
        """局の最後でない見送り。最後のものを消すと、行だけで気づく。"""
        items = own["decisions"]
        return [
            index
            for index, (item, after) in enumerate(itertools.pairwise(items))
            if item["chosen"]["kind"] == "pass"
            and after["round_ordinal"] == item["round_ordinal"]
        ]

    def test_the_last_choice_of_a_round_is_compared(self):
        """局の最後の手は、行からは分からない。engineが適用した手と比べる。"""
        done = Counter()
        for game in self.games:
            document = json.loads(self.data[game])
            for seat, own in enumerate(document["own_seats"]):
                record = read_record(own)
                for index, (item, after) in enumerate(
                    itertools.pairwise((*record.decisions, None))
                ):
                    if after and after.round_ordinal == item.round_ordinal:
                        continue
                    kind = type(item.chosen)
                    if len(item.decision.legal_actions) < 2 or done[kind]:
                        continue
                    chosen = own["decisions"][index]["chosen"]
                    other = next(
                        x
                        for x in own["decisions"][index]["legal_actions"]
                        if x != chosen and x["kind"] != "riichi"
                    )

                    def swap(document, seat=seat, index=index, other=other):
                        one = document["own_seats"][seat]["decisions"][index]
                        one["chosen"] = other

                    with self.subTest(kind=kind):
                        self._changed(game, swap, r"\['chosen'\]")
                    done[kind] += 1
        self.assertLessEqual({DiscardAction, PassAction, RonAction}, set(done))

    def test_the_real_round_numbers_are_compared(self):
        def later(document):
            for item in document["own_seats"][0]["decisions"]:
                item["round_ordinal"] += 1

        def both(document):
            later(document)
            for item in document["requests"][0]:
                item["round"] += 1

        self._changed(self.games[0], later, r"\['round'\]")
        self._changed(self.games[0], both, "IndexError|the round records")

    def test_requests_are_compared_one_by_one(self):
        game = self.games[0]
        record = self._read(self.data[game], game[1]).own_seats[0]
        requests = json.loads(self.data[game])["requests"][0]
        require_same_requests(record, requests)
        changes = {
            "lost and extra": [requests[1], *requests[1:]],
            "swapped": [requests[1], requests[0], *requests[2:]],
            "lost": requests[:-1],
            "extra": [*requests, requests[-1]],
            "a new field": [{**requests[0], "more": 1}, *requests[1:]],
        }
        for name in requests[0]:
            changes[name] = [{**requests[0], name: None}, *requests[1:]]
        for name, changed in changes.items():
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                require_same_requests(record, changed)

    def test_every_position_in_a_round_is_different(self):
        """位置・種類の組が、席ごとに1つの判断だけを指す。"""
        for data in self.data.values():
            for requests in json.loads(data)["requests"]:
                names = ("round", "discards", "calls", "kans", "kind")
                places = [tuple(item[n] for n in names) for item in requests]
                self.assertEqual(len(places), len(set(places)))

    # -- 記録の改変 ---------------------------------------------------------

    def test_changed_records_are_refused(self):
        def points(document):
            document["hanchan"]["kyokus"][0]["points_before"][0] += 100

        def transcript(document):
            document["teacher_seats"][0]["transcript"][3][1] = '{"type":"hora"}'

        def usage(document):
            document["run"]["teacher_usage"][0]["memory_peak_bytes"] = -1

        def swap(name):
            return lambda document: document[name].reverse()

        def twice(name):
            def change(document):
                document[name][1] = copy.deepcopy(document[name][0])

            return change

        def drop(*path):
            def change(document):
                for name in path[:-1]:
                    document = document[name]
                del document[path[-1]]

            return change

        def both_seats(document):
            for name in ("own_seats", "requests"):
                document[name].reverse()

        def one_of_each(document):
            own = document["own_seats"][0]
            index = self._inner_passes(own)[0]
            del own["decisions"][index], document["requests"][0][index]

        def identity(document):
            for seat in document["hanchan"]["seats"]:
                if seat["policy_identity"] == OWN["identity"]:
                    seat["policy_identity"] = "another"

        cases = {
            "the order of both seats": both_seats,
            "a decision and its request": one_of_each,
            "the name of a participant": identity,
            "a new field of a teacher": lambda d: d["teacher_seats"][0].update(more=1),
            "a new field of the run": lambda d: d["run"].update(more=1),
            "points": points,
            "transcript": transcript,
            "usage": usage,
            "a decision line": drop("teacher_seats", 0, "decision_lines", 0),
            "a teacher seat": drop("teacher_seats", 1),
            "the usage of a teacher": drop("run", "teacher_usage", 1),
            "an own seat": drop("own_seats", 1),
            "the requests of a seat": drop("requests", 1),
            "the last request": drop("requests", 0, -1),
            "a fact": drop("event_facts", "kyokus", 0),
            "a round": drop("hanchan", "kyokus", 0),
            "a field": drop("event_facts"),
            "a new field": lambda d: d.update(more=1),
            "another schema": lambda d: d.update(schema="v0"),
            **{
                f"{kind.__name__} {name}": kind(name)
                for kind in (swap, twice)
                for name in ("own_seats", "requests", "teacher_seats")
            },
        }
        for name, change in cases.items():
            with self.subTest(name=name):
                self._changed(self.games[0], change)
        data = self.data[self.games[0]]
        for changed in (b" " + data, data[:-1], data[:-9], b"", b"\xff", b"[]\n"):
            with self.subTest(changed=changed[:9]), self.assertRaises(TeacherStop):
                self._read(changed, self.games[0][1])

    def test_every_number_keeps_its_type(self):
        """0・False・0.0 のように、``==`` では同じになる値への変更が、どの項目でも止まる。"""

        def others(value):
            if type(value) is int:
                yield float(value)
                if value in (0, 1):
                    yield bool(value)
            elif type(value) is bool:
                yield int(value)

        def places(value, path=()):
            items = value.items() if type(value) is dict else enumerate(value)
            for name, item in items:
                if type(item) in (dict, list):
                    yield from places(item, (*path, name))
                else:
                    yield path, name, item

        def named(path):
            return ".".join("*" if type(x) is int else x for x in path)

        game = self.games[-1]
        document = json.loads(self.data[game])
        done = set()

        def attempt(label):
            done.add(label)
            data = canonical_line(document).encode()
            with self.subTest(label=label), self.assertRaises(TeacherStop):
                self._read(data, game[1])

        def every(root, prefix, write=lambda: None):
            for path, name, value in list(places(root)):
                for other in others(value):
                    label = f"{prefix}{named((*path, name))} {type(other).__name__}"
                    if label in done:
                        continue
                    at = root
                    for step in path:
                        at = at[step]
                    at[name] = other
                    write()
                    attempt(label)
                    at[name] = value
                    write()

        every(document, "")
        transcript = document["teacher_seats"][0]["transcript"]
        lines = document["own_seats"][0]["lines"]
        for prefix, rows in (("own", lines), ("teacher", transcript)):
            for index, row in enumerate(rows):
                event = json.loads(row if prefix == "own" else row[0])

                def write(rows=rows, index=index, event=event):
                    text = json.dumps(event, separators=(",", ":"))
                    if type(rows[index]) is str:
                        rows[index] = text
                    else:
                        rows[index][0] = text

                every(event, f"{prefix} {event['type']} ", write)
        self.assertLessEqual(
            {
                *("seed bool", "seed float", "placement bool", "placement float"),
                *("requests.*.*.round bool", "requests.*.*.round float"),
                *("requests.*.*.chosen.actor float", "teacher_seats.*.seat bool"),
                *("requests.*.*.chosen.tsumogiri int", "own dahai tsumogiri int"),
                *("own start_kyoku scores.* float", "teacher tsumo actor float"),
            },
            done,
        )
        self.assertEqual(canonical_line(document).encode(), self.data[game])

        start = next(e for e in map(json.loads, lines) if e["type"] == "start_kyoku")
        seat = document["own_seats"][0]["seat"]
        require_visible({**start, "scores": [0, 1, 0, 0]}, seat)
        for name, value in (("scores", [0, True, 0, 0]), ("tehais", [["?", 1]] * 4)):
            with self.subTest(name=name), self.assertRaises(TeacherStop):
                require_visible({**start, name: value}, seat)

    def test_a_seat_of_another_game_is_refused(self):
        """同じ条件・同じ席でも、別の対局の記録は混ぜられない。"""
        game = self.games[0]
        other = json.loads(play("calls", game[1]))

        def mix(document):
            for name in ("own_seats", "requests"):
                document[name][0] = other[name][0]
            seat = other["own_seats"][0]["seat"]
            for name in ("selector_call_counts", "policy_call_counts"):
                document["hanchan"][name][seat] = other["hanchan"][name][seat]

        self._changed(game, mix, "IndexError|the round records")

    # -- 実行 ---------------------------------------------------------------

    def test_the_seats_that_were_loaded_are_those_of_the_spec(self):
        class Another(OwnPolicy):
            participant = {**OWN, "configuration": {"model_sha256": "e" * 64}}

        shared = OwnPolicy(random.Random(0), 0.5)
        for policy in (lambda i: Another(random.Random(i), 0.5), lambda i: shared):
            with self.assertRaisesRegex(TeacherStop, "participant_mismatch"):
                play("riichi", 0, policy=policy)
            self.assertTrue(all(bot.closed for bot in InProcessBot.created))
        with self.assertRaisesRegex(TeacherStop, "environment_mismatch"):
            play("riichi", 0, environment=MEASURED | {"host": {}})

    def test_both_seats_are_compared_with_the_value_fixed_before(self):
        """共有した設定を、席ごとに、または対局の途中で書き換えても通らない。"""

        def settings(letter):
            return {**OWN, "configuration": {"model_sha256": letter * 64}}

        class Unused(OwnPolicy):
            def choose_action(self, decision):
                raise AssertionError("the game has started")

        for first, second in ("de", "ed", "ee"):
            shared = copy.deepcopy(OWN)
            spec = dataclasses.replace(SPEC, own=canonical_line(shared))
            letters = iter((first, second))

            def policy(index, shared=shared, letters=letters):
                shared.update(settings(next(letters)))
                found = Unused(random.Random(index), 0.5)
                found.participant = copy.deepcopy(shared)
                return found

            one, two = playing("calls")
            with self.subTest(letters=first + second), one, two:
                games = OwnGames(spec, policy, wheel_path="unused")
                with self.assertRaisesRegex(TeacherStop, "participant_mismatch"):
                    games.play(1, RUN)
                self.assertEqual(spec, SPEC)

        class Changing(OwnPolicy):
            def choose_action(self, decision):
                self.participant = settings("e")
                return super().choose_action(decision)

        with self.assertRaisesRegex(TeacherStop, "participant_mismatch"):
            play("calls", 1, policy=lambda i: Changing(random.Random(f"1 {i}"), 0.5))

    def test_the_conditions_do_not_change_with_the_given_values(self):
        own, environment = copy.deepcopy(OWN), copy.deepcopy(ENVIRONMENT)
        spec = dataclasses.replace(
            SPEC, own=canonical_line(own), environment=canonical_line(environment)
        )
        before = spec.digest
        own["configuration"]["model_sha256"] = "e" * 64
        environment["host"].clear()
        self.assertEqual((spec, spec.digest), (SPEC, before))
        found = json.loads(spec.own)
        found["configuration"].clear()
        self.assertEqual(spec.digest, before)

    def test_a_policy_is_new_in_every_hanchan(self):
        kept = {}

        def policy(index):
            return kept.setdefault(index, OwnPolicy(random.Random(index), 0.5))

        first, second = playing("riichi")
        with first, second:
            games = OwnGames(SPEC, policy, wheel_path="unused")
            games.play(0, RUN)
            with self.assertRaisesRegex(TeacherStop, "a policy is used again"):
                games.play(0, RUN)

    def test_a_wrong_hanchan_is_not_returned(self):
        """読む時の検査に、対局した時点でも通ること。"""
        real = own_games._request

        def request(asked, rounds):
            return {**real(asked, rounds), "round": rounds + 1}

        with (
            mock.patch.object(own_games, "_request", request),
            self.assertRaisesRegex(TeacherStop, "request 0 differs"),
        ):
            play("calls", 1, 1)

    def test_a_stop_names_the_seat(self):
        class Failing(OwnPolicy):
            def choose_action(self, decision):
                raise TeacherStop("event_stream_mismatch", "from the policy")

        def check():
            raise TeacherStop("time_limit")

        with self.assertRaises(TeacherStop) as caught:
            play("riichi", 0, policy=lambda i: Failing(random.Random(i), 0.5))
        self.assertIn(caught.exception.context["seat"], (2, 3))
        self.assertEqual(caught.exception.context["lines"], [])
        with self.assertRaisesRegex(TeacherStop, "time_limit"):
            play("riichi", 0, check=check)
        self.assertEqual([x.owner for x in InProcessBot.created], ["x.scope"] * 2)
        self.assertTrue(all(bot.closed for bot in InProcessBot.created))


class OwnGameSpecTest(unittest.TestCase):
    def test_wrong_values_are_refused(self):
        def provenance(**changes):
            arena = ENVIRONMENT["arena"]
            found = {**arena["provenance"], **changes}
            changed = {**ENVIRONMENT, "arena": {**arena, "provenance": found}}
            return canonical_line(changed)

        for changes in (
            {"seed": True},
            {"seed": -1},
            {"own": OWN},
            {"own": json.dumps(OWN, indent=1)},
            {"own": canonical_line({"identity": "x"})},
            {"own": canonical_line({**OWN, "identity": ""})},
            {"own": canonical_line({**OWN, "identity": BOT.identity})},
            {"environment": ENVIRONMENT},
            {"plan_digest": None},
            {"plan_digest": "2" * 63},
            {"arena_revision": "main"},
            {"arena_revision": "0" * 40},
            {"environment": provenance(lisjong_engine_revision="0" * 40)},
        ):
            with self.subTest(changes=changes), self.assertRaises(REFUSED):
                dataclasses.replace(SPEC, **changes)


if __name__ == "__main__":
    unittest.main()
