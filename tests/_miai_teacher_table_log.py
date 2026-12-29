"""合成した1局をengineで進め、同じ局の全席のMJAIを作って、復元した合法手と比べる（段階C）。

```text
山と決めた手 --engine--> 判断ごとの観測と合法手（engineの側）
                    \\--> 全席のMJAI --prepare_game（RiichiEnv）--> 同じ判断の合法手（復元の側）
```

- 山・手牌・手はすべて合成。台帳のseed、Policy、教師、牌譜は使わない。
- 比べるのは、見送りを除いた合法手の集合。見送りだけの判断は「手がない」と同じに扱う。
- 立直できる判断では、立直を選ぶかどうかによらず、宣言牌も比べる。
- engineはどちらの版でも動く。どの版で動いているかは、渡すRuleSetと環境で決まる。
"""

import copy
from collections.abc import Sequence
from dataclasses import dataclass, replace

from _miai_teacher_legal import SEATS
from _miai_teacher_positions import label
from _riichilab_source_pilot_fixtures import RYUKYOKU
from lisjong import policy_contract as lisjong
from lisjong_engine import action_descriptor as actions
from lisjong_engine.action_projection import project_legal_actions
from lisjong_engine.driver import run_hanchan
from lisjong_engine.legal_action import RiichiLegalAction
from lisjong_engine.match_state import MatchState
from lisjong_engine.observation import ObservationDecisionKind
from lisjong_engine.public_state import PublicMeldType, PublicTile
from lisjong_engine.round_progress import (
    DiscardProgress,
    DoraIndicatorRevealedProgress,
    KanConfirmedProgress,
    KanDeclaredProgress,
    MeldCalledProgress,
    RiichiDeclaredProgress,
    RiichiEstablishedProgress,
    RiichiFailedProgress,
)
from lisjong_engine.round_state import RoundState
from lisjong_engine.wall import Wall

from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.miai_teacher.log_answers import Situation, prepare_game
from lisjong_arena.miai_teacher.tiles import tile_name
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai

MODE = "4p-red-half"
WALL_OFFSET = 14
"""復元の残り牌は王牌を含む84枚から、engineは70枚から数える。"""
_INDEX = {seat: index for index, seat in enumerate(SEATS)}
_KIND = ObservationDecisionKind
_WINDS = {"east": "E", "south": "S", "west": "W", "north": "N"}
_CALLS = {
    PublicMeldType.CHI: "chi",
    PublicMeldType.PON: "pon",
    PublicMeldType.DAIMINKAN: "daiminkan",
}

Actions = frozenset
Key = tuple[int, int]
"""(席, 判断の直前のイベントの位置)。"""


@dataclass(frozen=True)
class Choice:
    """1つの判断の、見送りを除いた合法手と、立直の宣言牌。"""

    input: lisjong.PolicyInput
    actions: Actions
    declarations: Actions


@dataclass(frozen=True)
class PlayedRound:
    events: tuple[dict, ...]
    choices: dict[Key, Choice]
    ended: bool
    """局が終わるまで進んだか。偽なら、必要な所まで進めて打ち切った。"""
    result: object = None
    """engineの終局の結果。打ち切った時はNone。"""


class _Enough(Exception):
    pass


class _OneRound(MatchState):
    """山だけを差し替えた1局。"""

    def __init__(self, wall: Wall, rules) -> None:
        super().__init__(seed=0, rules=rules)
        self._wall = wall
        self.dealt: dict = {}

    def start_round(self) -> RoundState:
        super().start_round()
        state = self._active_round = RoundState(
            self._wall,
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


def _names(tiles) -> list[str]:
    return [tile_name(tile) for tile in tiles]


class _TableLog:
    """公開の事実と、手番の判断で見えたツモ牌から、全席のMJAIを作る。"""

    def __init__(self) -> None:
        self.events: list[dict] = [
            {"type": "start_game", "names": ["a", "b", "c", "d"]}
        ]
        self._pons: dict = {}

    def start(self, match: _OneRound, observation) -> None:
        self.events.append(
            {
                "type": "start_kyoku",
                "bakaze": _WINDS[observation.prevailing_wind.value],
                "dora_marker": tile_name(observation.dora_indicators[0]),
                "kyoku": observation.hand_number,
                "honba": observation.honba,
                "kyotaku": observation.riichi_sticks,
                "oya": _INDEX[observation.dealer_seat],
                "scores": [item.points for item in observation.scores],
                "tehais": [match.dealt[seat] for seat in SEATS],
            }
        )

    def decide(self, observation) -> None:
        """自席の番だけ、イベントが先に要る。"""
        actor = _INDEX[observation.viewer_seat]
        if observation.decision_kind is _KIND.RIICHI_DISCARD:
            self.events.append({"type": "reach", "actor": actor})
        elif (
            observation.decision_kind is _KIND.TURN
            and observation.drawn_tile is not None
        ):
            tile = tile_name(observation.drawn_tile)
            self.events.append({"type": "tsumo", "actor": actor, "pai": tile})

    def deliver(self, items: tuple) -> None:
        # 宣言牌が鳴かれた時、engineは鳴きの後に成立を並べる。MJAIでは成立が先
        called = any(isinstance(item, MeldCalledProgress) for item in items)
        for item in sorted(
            items,
            key=lambda x: called and not isinstance(x, RiichiEstablishedProgress),
        ):
            self._add(item)

    def _add(self, fact) -> None:
        if isinstance(fact, RiichiDeclaredProgress | RiichiFailedProgress):
            return
        if isinstance(fact, KanConfirmedProgress):
            return
        if isinstance(fact, DoraIndicatorRevealedProgress):
            self.events.append(
                {"type": "dora", "dora_marker": tile_name(fact.indicator)}
            )
            return
        if not hasattr(fact, "seat"):
            return  # 局の結果
        actor = _INDEX[fact.seat]
        if isinstance(fact, DiscardProgress):
            event = {
                "type": "dahai",
                "pai": tile_name(fact.tile),
                "tsumogiri": fact.is_tsumogiri,
            }
        elif isinstance(fact, RiichiEstablishedProgress):
            event = {"type": "reach_accepted"}
        elif isinstance(fact, MeldCalledProgress | KanDeclaredProgress):
            event = self._meld(fact)
        else:
            raise AssertionError(f"an unknown fact: {type(fact).__name__}")
        self.events.append({"type": event.pop("type"), "actor": actor, **event})

    def _meld(self, fact) -> dict:
        meld = fact.meld
        tiles = list(meld.tiles)
        if meld.meld_type is PublicMeldType.ANKAN:
            return {"type": "ankan", "consumed": _names(tiles)}
        kind = tiles[0].tile_type
        if isinstance(fact, KanDeclaredProgress):
            pon = self._pons[fact.seat, kind]
            for tile in pon:
                tiles.remove(tile)
            added = tile_name(tiles[0])
            return {"type": "kakan", "pai": added, "consumed": _names(pon)}
        if meld.meld_type is PublicMeldType.PON:
            self._pons[fact.seat, kind] = tuple(meld.tiles)
        tiles.remove(meld.called_tile)
        return {
            "type": _CALLS[meld.meld_type],
            "target": _INDEX[meld.from_seat],
            "pai": tile_name(meld.called_tile),
            "consumed": _names(tiles),
        }


def _without_pass(found: Sequence) -> Actions:
    return frozenset(x for x in found if type(x) is not lisjong.PassAction)


def _declarations(match: MatchState, seat, options: tuple) -> tuple:
    """同じ状態のコピーで立直を選び、engineが次に聞く打牌の合法手を得る。"""
    if not any(type(x) is actions.RiichiActionDescriptor for x in options):
        return ()
    branch = copy.deepcopy(match.active_round)
    branch.apply(seat, RiichiLegalAction(), expected_revision=branch.revision)
    return project_legal_actions(branch.legal_actions(seat), branch).options


def _discards(seat, options: tuple) -> Actions:
    return frozenset(
        lisjong.DiscardAction(
            lisjong.Seat(_INDEX[seat]), _tile(option.tile), option.is_tsumogiri
        )
        for option in options
    )


def _tile(tile) -> lisjong.Tile:
    from lisjong_arena.lisjong_engine.domain_conversion import tile_from_public_tile

    return tile_from_public_tile(tile)


def play_scene(wall: Wall, steps, rules, *, left_tiles: int) -> PlayedRound:
    """``steps`` を順に選び、残りが ``left_tiles`` 枚の判断まで、ツモ切りと見送りで進める。

    次の手番に着いたら打ち切り、その手番は記録しない。残した判断は、すべて結果が決まっている。
    """
    match, log = _OneRound(wall, rules), _TableLog()
    left, choices, ended, result = list(steps), {}, False, None

    def selector(seat):
        def select(observation, options):
            if len(log.events) == 1:
                log.start(match, observation)
            now = observation.remaining_live_wall_count
            if observation.decision_kind is _KIND.TURN and now < left_tiles:
                raise _Enough
            log.decide(observation)
            context = build_decision(observation, options).context
            key = (_INDEX[seat], len(log.events) - 1)
            if key in choices:
                raise AssertionError("two decisions at one event")
            choices[key] = Choice(
                context.input,
                _without_pass(context.legal_actions),
                _discards(seat, _declarations(match, seat, options)),
            )
            named = {label(option): option for option in options}
            if left and left[0][0] is seat and left[0][1] in named:
                return named[left.pop(0)[1]]
            if "pass" in named:
                return named["pass"]
            return named[min(named, key=lambda x: (not x.endswith("drawn"), x))]

        return select

    def completed(_evidence) -> None:
        nonlocal ended, result
        ended, result = True, match.active_round.result
        raise _Enough

    try:
        run_hanchan(
            match,
            {seat: selector(seat) for seat in SEATS},
            on_delivery=log.deliver,
            on_round_evidence_complete=completed,
        )
    except _Enough:
        pass
    if left:
        raise AssertionError(f"the round ended before {left[0]}")
    end = [RYUKYOKU, {"type": "end_kyoku"}, {"type": "end_game"}]
    return PlayedRound((*log.events, *end), choices, ended, result)


@dataclass(frozen=True)
class Restored:
    choices: dict[Key, Choice]
    unresolved: frozenset[Key]
    """判断の機会はあったが、復元できなかった所。"""


def restore(events: Sequence[dict]) -> Restored:
    """段階Bと同じ入口で復元する。"""
    game = prepare_game(
        [dict(event) for event in events],
        game_id="synthetic",
        bot_ids=(0, 1, 2, 3),
        game_mode=MODE,
    )
    choices, unresolved = {}, set()
    for script in game.seats:
        for step in script.steps:
            key = (script.seat, step.line.event_index)
            if step.situation is Situation.UNRESOLVED:
                unresolved.add(key)
            if step.decision is not None:
                context = step.decision.decision
                choices[key] = Choice(
                    context.input,
                    _without_pass(context.legal_actions),
                    frozenset(step.declarations),
                )
    return Restored(choices, frozenset(unresolved))


@dataclass(frozen=True)
class Difference:
    key: Key
    only_engine: Actions
    only_restored: Actions
    declarations_only_engine: Actions
    declarations_only_restored: Actions
    unresolved: bool


def differences(played: PlayedRound, restored: Restored) -> list[Difference]:
    """全判断の、合法手と宣言牌の違い。"""
    none = Choice(None, frozenset(), frozenset())
    found = []
    for key in sorted({*played.choices, *restored.choices, *restored.unresolved}):
        ours = played.choices.get(key, none)
        theirs = restored.choices.get(key, none)
        unresolved = key in restored.unresolved
        if unresolved or (ours.actions, ours.declarations) != (
            theirs.actions,
            theirs.declarations,
        ):
            found.append(
                Difference(
                    key,
                    ours.actions - theirs.actions,
                    theirs.actions - ours.actions,
                    ours.declarations - theirs.declarations,
                    theirs.declarations - ours.declarations,
                    unresolved,
                )
            )
    return found


ADDED_KAN = "added kan"


def with_added_kan(event: dict, players: tuple) -> tuple | None:
    """``event`` の加槓を、対象のポンへ先に入れた ``players``。対象がちょうど1つでなければNone。"""
    if event["type"] != "kakan":
        return None
    added = tile_from_mjai(event["pai"])
    used = sorted(map(repr, map(tile_from_mjai, event["consumed"])))
    actor = players[event["actor"]]
    pons = [
        index
        for index, meld in enumerate(actor.melds)
        if meld.kind is lisjong.MeldKind.PON and sorted(map(repr, meld.tiles)) == used
    ]
    if len(pons) != 1:
        return None
    melds = list(actor.melds)
    pon = melds[pons[0]]
    if pon.called_tile.tile_type != added.tile_type:
        return None
    melds[pons[0]] = replace(
        pon, kind=lisjong.MeldKind.KAKAN, tiles=(*pon.tiles, added)
    )
    changed = list(players)
    changed[event["actor"]] = replace(actor, melds=tuple(melds))
    return tuple(changed)


def input_differences(played: PlayedRound, restored: Restored) -> list[tuple[Key, str]]:
    """両方にある判断の、席から見える入力の違い。残り牌数は数え方の差（14）を除く。

    加槓への応答で、復元だけが加槓の牌を先に副露へ入れる違いは ``ADDED_KAN`` と呼ぶ。対象のポンに
    その牌（赤の区別を含む）が1枚加わる以外の違いが少しでもあれば、``players`` のまま返す。
    """
    found = []
    for key in played.choices.keys() & restored.choices.keys():
        ours, theirs = played.choices[key].input, restored.choices[key].input
        for name in ("self_seat", "players"):
            if getattr(ours, name) != getattr(theirs, name):
                shown = with_added_kan(played.events[key[1]], ours.players)
                early = name == "players" and shown == theirs.players
                found.append((key, ADDED_KAN if early else name))
        if (
            sorted(map(repr, ours.own_hand.concealed_tiles)),
            ours.own_hand.drawn_tile,
        ) != (
            sorted(map(repr, theirs.own_hand.concealed_tiles)),
            theirs.own_hand.drawn_tile,
        ):
            found.append((key, "own_hand"))
        for name in ours.round.__dataclass_fields__:
            one, other = getattr(ours.round, name), getattr(theirs.round, name)
            if name == "live_wall_tiles_remaining":
                one += WALL_OFFSET
            if one != other:
                found.append((key, name))
    return sorted(found)
