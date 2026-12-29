"""合成した対局を最後まで進め、全席の全判断を、復元した判断と比べる（段階C、票 v3 §6）。

- 山は、聴牌や槓が起きやすいように乱数で作る。手は ``_at_random`` が選ぶ。台帳のseed、Policy、教師は使わない。
- 復元は1局ずつ行う。局の開始時の点・本場・供託・親は、対局から取ったまま渡す。
- 復元できない判断が1つでもあれば、照合は失敗する。
- 復元できないと分かっている進み方だけは、手を選ぶ時に避ける（``_selectable``）。避けた数は数える。
- 違いは ``explain`` が表の項目で全部説明できる時だけ認める。それ以外は ``problems`` に残り、試験は失敗する。
"""

import itertools
import random
from collections import Counter
from dataclasses import dataclass, field, replace

from _miai_teacher_exceptions import Item, declares_its_own_tiles, explain
from _miai_teacher_legal import SEATS
from _miai_teacher_positions import FULL_WALL, _at_random, random_wall
from _miai_teacher_table_log import (
    ADDED_KAN,
    Choice,
    Difference,
    PlayedRound,
    Restored,
    _declarations,
    _discards,
    _TableLog,
    _without_pass,
    differences,
    input_differences,
    restore,
)
from lisjong import policy_contract as lisjong
from lisjong_engine import action_descriptor as actions
from lisjong_engine.driver import run_hanchan
from lisjong_engine.match_state import MatchState
from lisjong_engine.public_state import PublicTile
from lisjong_engine.round_result import (
    AbortiveDrawReason,
    AbortiveDrawResult,
    ExhaustiveDrawResult,
    WinResult,
)
from lisjong_engine.round_state import RoundState

from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.miai_teacher.errors import TeacherStop
from lisjong_arena.miai_teacher.tiles import tile_name
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai
from lisjong_arena.riichilab_source_pilot.materialization import GameUnsupportedReason

_INDEX = {seat: index for index, seat in enumerate(SEATS)}
_NONE = frozenset()
_KANS = ("ankan", "kakan", "daiminkan")
_END = ({"type": "end_kyoku"}, {"type": "end_game"})
_LAST_RON = {Item.LAST_DISCARD_AFTER_A_KAN, Item.FURITEN_AFTER_A_CALL}
_DRAWN = {"type": "ryukyoku", "reason": "exhaustive_draw", "deltas": [0, 0, 0, 0]}


class _Walls(MatchState):
    """山だけを差し替えた半荘。進行・精算・終了はengineのまま。"""

    def __init__(self, walls, rules, **options) -> None:
        super().__init__(seed=0, rules=rules, **options)
        self._walls = walls
        self.dealt: dict = {}

    def start_round(self) -> RoundState:
        super().start_round()
        state = self._active_round = RoundState(
            next(self._walls),
            round_start_points=self.scores.as_dict(),
            dealer_seat=self.position.dealer_seat,
            prevailing_wind=self.position.prevailing_wind,
            rules=self.rules,
        )
        state.deal()
        self.dealt = {
            seat: [
                tile_name(PublicTile(tile.tile_type, tile.is_red))
                for tile in state.hand_tiles(seat)
            ]
            for seat in SEATS
        }
        return state


class _Player:
    """1半荘を進め、局ごとの記録を作る。"""

    def __init__(
        self, match: _Walls, choose, engine: str, rounds: int, *, must_win: bool = True
    ) -> None:
        self.must_win = must_win
        self.match, self.choose, self.engine = match, choose, engine
        self.left = rounds
        self.found: list[PlayedRound] = []
        self.avoided: Counter[str] = Counter()
        self._reset()

    def _reset(self) -> None:
        self.log, self.choices = _TableLog(), {}
        self.rons: Counter[int] = Counter()

    def selector(self, seat):
        def select(observation, options):
            log = self.log
            if len(log.events) == 1:
                log.start(self.match, observation)
            log.decide(observation)
            decision = build_decision(observation, options)
            context = decision.context
            key = (_INDEX[seat], len(log.events) - 1)
            if key in self.choices:
                raise AssertionError("two decisions at one event")
            self.choices[key] = Choice(
                context.input,
                _without_pass(context.legal_actions),
                _discards(seat, _declarations(self.match, seat, options)),
            )
            allowed = self._selectable(key, decision, options)
            taken = self._forced(observation, allowed)
            if taken is None:
                taken = self.choose(seat, observation, allowed)
            self.rons[key[1]] += type(taken) is actions.RonActionDescriptor
            return taken

        return select

    def _selectable(self, key, decision, options) -> tuple:
        """復元できない進み方になる手を除く。engineだけの手と、3人目のロン。"""
        played = PlayedRound(tuple(self.log.events), self.choices, False)
        kept = []
        for option in options:
            kind = type(option)
            if kind is actions.RonActionDescriptor and self.rons[key[1]] == 2:
                self.avoided["third ron"] += 1
                continue
            if kind in (
                actions.RonActionDescriptor,
                actions.ChiActionDescriptor,
                actions.AnkanActionDescriptor,
            ):
                [action] = [
                    candidate
                    for candidate in decision.mapping.candidates
                    if decision.mapping.resolve(candidate) == option
                ]
                only = Difference(key, frozenset({action}), _NONE, _NONE, _NONE, False)
                if explain(self.engine, played, Restored({}, _NONE), only):
                    self.avoided[f"only the engine: {kind.__name__}"] += 1
                    continue
            kept.append(option)
        return tuple(kept)

    def _forced(self, observation, options):
        """見送ると復元できなくなるロンは、必ず選ぶ。"""
        left = observation.remaining_live_wall_count
        if self.must_win and must_win_here(self.log.events, left):
            for option in options:
                if type(option) is actions.RonActionDescriptor:
                    return option
        return None

    def completed(self, _evidence) -> None:
        result = self.match.active_round.result
        events = [*self.log.events, *self._ending(result), *_END]
        self.found.append(PlayedRound(tuple(events), self.choices, True, result))
        self._reset()
        self.left -= 1
        if not self.left:
            raise _Enough

    def _ending(self, result) -> list[dict]:
        if isinstance(result, WinResult):
            tile = tile_name(
                PublicTile(result.winning_tile.tile_type, result.winning_tile.is_red)
            )
            return [
                _won(
                    _INDEX[winner.seat],
                    _INDEX[result.source_seat or winner.seat],
                    tile,
                )
                for winner in result.winners
            ]
        if isinstance(result, ExhaustiveDrawResult):
            return [_DRAWN]
        assert isinstance(result, AbortiveDrawResult)
        if result.reason is AbortiveDrawReason.NINE_TERMINALS:
            actor = self.log.events[-1]["actor"]
            reason = {"reason": "kyuushu_kyuuhai", "actor": actor}
            return [{**_DRAWN, **reason}]
        return [{**_DRAWN, "reason": result.reason.value}]

    def deliver(self, items: tuple) -> None:
        self.log.deliver(items)


class _Enough(Exception):
    pass


def _won(actor: int, target: int, tile: str) -> dict:
    """点の増減は、合法手の復元には使われない。"""
    return {
        "type": "hora",
        "actor": actor,
        "target": target,
        "pai": tile,
        "deltas": [0, 0, 0, 0],
        "ura_markers": [],
    }


def must_win_here(events: list[dict], left: int) -> bool:
    """ロンを見送ると、そこで局が終わり、記録を復元できなくなる所か。

    最後の打牌と、2人以上での4つ目の槓になる加槓（見送れば四槓散了）だけ。合成の対局の手の選び方で
    あって、対局のルールではない。
    """
    if events[-1]["type"] == "dahai":
        return left == 0
    kans = [event["actor"] for event in events if event["type"] in _KANS]
    return events[-1]["type"] == "kakan" and len(kans) == 4 and len(set(kans)) > 1


def play_wall(
    wall, choose, rules, engine: str, *, must_win: bool = True
) -> PlayedRound:
    """決めた山の1局を、終わりまで進める。"""
    match = _Walls(iter([wall]), rules)
    player = _Player(match, choose, engine, 1, must_win=must_win)
    try:
        run_hanchan(
            match,
            {seat: player.selector(seat) for seat in SEATS},
            on_delivery=player.deliver,
            on_round_evidence_complete=player.completed,
        )
    except _Enough:
        pass
    [played] = player.found
    return played


def play_rounds(
    rng: random.Random, style: str, rules, engine: str, *, rounds: int, scores=None
) -> tuple[list[PlayedRound], Counter]:
    walls = (random_wall(rng, style, live=FULL_WALL) for _ in itertools.count())
    choose = _at_random(rng, style)
    found: list[PlayedRound] = []
    avoided: Counter[str] = Counter()
    while len(found) < rounds:
        match = _Walls(walls, rules, starting_scores=scores)
        player = _Player(match, choose, engine, rounds - len(found))
        try:
            run_hanchan(
                match,
                {seat: player.selector(seat) for seat in SEATS},
                on_delivery=player.deliver,
                on_round_evidence_complete=player.completed,
            )
        except _Enough:
            pass
        found += player.found
        avoided += player.avoided
    return found, avoided


def _alignment_failed(error: TeacherStop) -> bool:
    """見送ったロンの後に記録が続かない時の、所定の失敗。"""
    failed = GameUnsupportedReason.REPLAY_DECISION_ALIGNMENT_FAILED
    return (error.reason, error.detail) == ("game_not_restored", str(failed))


def _with_the_last_ron(
    engine: str, played: PlayedRound
) -> tuple[PlayedRound, Restored, frozenset[Item]] | None:
    """最後の打牌に、復元だけがロンを認める局（項目3・5）の、ロンで終えた比較用の分岐。

    ロンで終える席の全員について、復元だけにあるその牌へのロンを、項目3か5で説明できる時だけ作る。
    engineも認めたロンや、説明できないロンへは差し替えない。
    """
    *before, end = played.events[: -len(_END)]
    last, index = before[-1], len(before) - 1
    if end != _DRAWN or last["type"] != "dahai":
        return None
    others = [seat for seat in range(4) if seat != last["actor"]]
    for count in (1, 2):
        for seats in itertools.combinations(others, count):
            rons = (_won(seat, last["actor"], last["pai"]) for seat in seats)
            branch = replace(played, events=(*before, *rons, *_END))
            try:
                restored = restore(branch.events)
            except TeacherStop:
                continue
            found = {one.key: one for one in differences(branch, restored)}
            items = set()
            for seat in seats:
                one = found.get((seat, index))
                ron = lisjong.RonAction(
                    lisjong.Seat(seat),
                    lisjong.Seat(last["actor"]),
                    tile_from_mjai(last["pai"]),
                )
                if one is None or one.only_engine or one.only_restored != {ron}:
                    break
                why = explain(engine, branch, restored, one)
                if not why or not why <= _LAST_RON:
                    break
                items |= why
            else:
                return branch, restored, frozenset(items)
    return None


@dataclass
class Report:
    """比べた数と、認めた例外と、認められない違い。"""

    decisions: int = 0
    rounds: int = 0
    items: Counter[Item] = field(default_factory=Counter)
    added_kan: int = 0
    scenes: Counter[str] = field(default_factory=Counter)
    problems: list[tuple] = field(default_factory=list)
    branches: list[tuple] = field(default_factory=list)
    """元の記録は復元できず、最後の打牌へのロンで終えた分岐で比べた局。(元の記録, 分岐, 項目)。"""

    def __add__(self, other: Report) -> Report:
        return Report(
            *(getattr(self, n) + getattr(other, n) for n in self.__dataclass_fields__)
        )


def compare(engine: str, played: PlayedRound) -> Report:
    report = Report(rounds=1)
    try:
        restored = restore(played.events)
    except TeacherStop as error:
        branch = _alignment_failed(error) and _with_the_last_ron(engine, played)
        if not branch:
            report.problems.append(("not restored", error.reason, error.detail, played))
            return report
        original, (played, restored, items) = played, branch
        report.branches.append((original, played, items))
    report.decisions = len(played.choices.keys() | restored.choices.keys())
    for key, name in input_differences(played, restored):
        if name == ADDED_KAN:
            report.added_kan += 1
        else:
            report.problems.append(("input", key, name, played))
    for one in differences(played, restored):
        items = explain(engine, played, restored, one)
        if not items:
            report.problems.append(("actions", one.key, one, played))
        else:
            report.items.update(items)
    for key in played.choices.keys() | restored.choices.keys():
        if played.events[key[1]]["type"] == "reach":
            for side in (played, restored):
                if not declares_its_own_tiles(side, key):
                    report.problems.append(("declaration", key, side, played))
    for side in (played, restored):
        for (_, index), choice in side.choices.items():
            if not _ron_names_the_tile(played.events[index], choice):
                report.problems.append(("ron tile", index, choice, played))
    report.scenes = scenes(played)
    return report


def _ron_names_the_tile(event: dict, choice: Choice) -> bool:
    """打牌か加槓の牌へのロンは、赤の区別も含めて、イベントの牌と同じ。"""
    rons = [a for a in choice.actions if type(a) is lisjong.RonAction]
    if event["type"] not in ("dahai", "kakan"):
        return True
    return all(ron.winning_tile == tile_from_mjai(event["pai"]) for ron in rons)


def scenes(played: PlayedRound) -> Counter[str]:
    """票 v3 §6が、必ず含めると決めた場面。"""
    events, found = played.events, Counter()
    by = [
        event["actor"]
        for index, event in enumerate(events)
        if event["type"] in _KANS and events[index + 1]["type"] != "hora"
    ]  # 槍槓で和了された加槓は、成立していない
    if len(by) > 1:
        found["two kans in a round"] += 1
    if (
        isinstance(played.result, AbortiveDrawResult)
        and played.result.reason is AbortiveDrawReason.FOUR_KANS
        and len(by) == 4
        and len(set(by)) > 1
    ):
        found["four kans by two seats"] += 1
    for (seat, index), choice in played.choices.items():
        event = events[index]
        kind, own = event["type"], event.get("actor") == seat
        before = [e for e in events[:index] if e["type"] != "dora"]
        rons = any(type(a) is lisjong.RonAction for a in choice.actions)
        if kind == "tsumo" and own:
            if not any(
                e["type"] == "dahai" and e["actor"] == seat for e in events[:index]
            ):
                found["the first turn"] += 1
            if before[-1]["type"] in _KANS:
                found[f"after a {before[-1]['type']}"] += 1
            if events[index - 1]["type"] == "dora":
                found["after a new dora"] += 1
            elif before[-1]["type"] in _KANS:
                found["before a new dora"] += 1
        if kind in ("chi", "pon") and own:
            found[f"after a {kind}"] += 1
        if kind == "kakan" and rons:
            found["ron on an added kan"] += 1
        if kind == "dahai" and not own and choice.actions:
            if before[-1]["type"] == "reach":
                found["an answer to a riichi"] += 1
            left = choice.input.round.live_wall_tiles_remaining
            if left in (4, 3, 1, 0):
                found[f"an answer with {left} left"] += 1
        if kind == "tsumo" and own:
            left = choice.input.round.live_wall_tiles_remaining
            if left in (4, 3, 1, 0):
                found[f"a turn with {left} left"] += 1
        if choice.declarations:
            found["riichi is possible"] += 1
            tiles = {action.tile for action in choice.declarations}
            if len(tiles) > 1:
                found["riichi with a choice"] += 1
            if len({tile.tile_type for tile in tiles}) < len(tiles):
                found["riichi: red or plain"] += 1
            if len(tiles) < len(choice.declarations):
                found["riichi: drawn or held"] += 1
    return found
