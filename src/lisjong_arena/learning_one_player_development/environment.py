"""Learning #22の簡易一人麻雀1開始（Arena #637）。engineの局進行を変えずに使う。

```text
局      東1局、親（東家）が評価する腕。13枚配牌、親は最大18自摸（第k自摸はdeal後の
        通常山の 4(k-1) 枚目）。他家は受動ツモ切りだけ、反応windowは全席見逃し
        （ロン・鳴きなし）。親の18打目の反応windowを閉じた時点で打ち切る
規則    RuleSet.default() から四風連打の途中流局だけを外す（ONE_PLAYER_RULES）。
        他家の受動ツモ切りで局が切れないようにするため。他の規則・採点は既定のまま
終局    親のツモ和了、または親18打後の打切り。それ以外（流局・ロン・槓・九種九牌の
        選択、想定外のphase）はSTOP
```

親の判断ごとに、engineの合法集合がLearning host（one-player-v1）の段階の契約に
収まることをArenaが先に確かめる（Policyの検査で代えない）:

```text
立直前   ツモ牌あり・副露なし。打牌（1つ以上）と、該当すれば立直・ツモ・暗槓・九種九牌
宣言牌   立直宣言後の新しい判断。打牌だけ。全候補でengineの待ち牌種とlisjongの
         effective_tile_types、独立に数えた未見枚数とlisjongのukeire_countが一致し、
         待ちが空でないこと
成立後   ツモ切り1つと、該当すればツモ・暗槓
```

選ばれた行動は、descriptor → engineの合法行動へ戻し、物理牌が手牌にあり、公開牌
（牌種・赤）が一致し、ツモ切りの区別がツモ牌と一致し、同じ公開牌の最小物理IDで
あることを確かめてから適用する。DecisionContextはArena既存の ``build_decision``
（player-safeなSeatObservationだけ）から毎回新しく作る。

開始記録は客観的な事実だけを持つ。LearningのGate analysisは呼び出し側が別に保存する。
"""

import random
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace

import lisjong_engine.match_state as _match_state
from lisjong.hand_evaluation import calculate_shanten
from lisjong.policy_contract import (
    DiscardAction,
    execute_policy_with_trace,
)
from lisjong.policy_contract import (
    TileCategory as PolicyTileCategory,
)
from lisjong.structural_efficiency import (
    StructuralShantenEvaluator,
    effective_tile_types,
    evaluate_post_discard_hands,
    known_tile_counts,
    post_discard_concealed_hand,
    ukeire_count,
)
from lisjong_engine.action_descriptor import DiscardActionDescriptor
from lisjong_engine.action_projection import project_legal_actions
from lisjong_engine.legal_action import (
    AnkanLegalAction,
    DiscardLegalAction,
    NineTerminalsLegalAction,
    PassLegalAction,
    ReactionOrigin,
    RiichiLegalAction,
    TsumoLegalAction,
)
from lisjong_engine.match_state import MatchState
from lisjong_engine.observation_builder import build_seat_observation
from lisjong_engine.round_allocation import (
    create_round_random_provenance,
    create_round_wall,
)
from lisjong_engine.round_phase import RoundPhase
from lisjong_engine.round_result import WinResult
from lisjong_engine.rules import RuleSet
from lisjong_engine.seat import Seat
from lisjong_engine.tile import STANDARD_TILES, Tile
from lisjong_engine.wall import DEAD_WALL_SIZE, Wall
from lisjong_engine.win_context import RiichiStatus, WinMethod
from lisjong_engine.winning import find_winning_tile_types
from lisjong_engine.yaku import Yaku

from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    EXPECTED_RULES,
    locked_rules,
    rules_document,
)
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.overall_champion_aabb.lock import document_identity

ARM_SEAT = Seat.EAST
MAX_DRAWS = 18
DEALT_TILES = 13
LIVE_TILES = 136 - DEAD_WALL_SIZE
_SEAT_ORDER = (Seat.EAST, Seat.SOUTH, Seat.WEST, Seat.NORTH)

EXPECTED_ONE_PLAYER_RULES = {
    **EXPECTED_RULES,
    "four_winds_abortive_draw_enabled": False,
}
ONE_PLAYER_RULES_DIGEST = (
    "67d8d6ce23bb9764eab809911ee31e887606a77e4dc0b6498ad4bb92ab6c24fd"
)
"""``EXPECTED_ONE_PLAYER_RULES`` のdocument identity（import時に照合する）。"""

_POLICY_KIND_OFFSETS = {
    PolicyTileCategory.MANZU: 0,
    PolicyTileCategory.PINZU: 9,
    PolicyTileCategory.SOUZU: 18,
    PolicyTileCategory.HONOR: 27,
}
_INCIDENTAL_YAKU = {
    Yaku.TENHOU: "tenhou",
    Yaku.DOUBLE_RIICHI: "double_riichi",
    Yaku.IPPATSU: "ippatsu",
}


class OnePlayerStop(RuntimeError):
    """契約外の局面・合法集合・照合不一致。開始・腕を問わず全体を止める（STOP）。"""


def one_player_rules() -> RuleSet:
    """locked rules（#575等と同じ既定値）から四風連打の途中流局だけを外す。"""
    rules = replace(locked_rules(), four_winds_abortive_draw_enabled=False)
    if rules_document(rules) != EXPECTED_ONE_PLAYER_RULES:
        raise OnePlayerStop("one-player rules drifted from the fixed document")
    return rules


# ---------------------------------------------------------------------------
# walls
# ---------------------------------------------------------------------------


def seed_wall(seed: int) -> Wall:
    """engineがmatch seedの東1局（ordinal 1）に使う牌山（MatchStateとは別に導く）。"""
    return create_round_wall(create_round_random_provenance(seed, 1))


def synthetic_wall(label: str, index: int) -> Wall:
    """試験・リハーサル用の合成牌山。engineのseedを使わず、labelとindexで決まる。"""
    if type(label) is not str or not label or type(index) is not int or index < 0:
        raise ValueError("synthetic walls need a label and a non-negative index")
    tiles = list(STANDARD_TILES)
    random.Random(f"{label}:{index}").shuffle(tiles)
    return Wall(tiles[:LIVE_TILES], tiles[LIVE_TILES:])


@contextmanager
def _injected_wall(wall: Wall) -> Iterator[None]:
    if _match_state.create_round_wall is not create_round_wall:
        raise OnePlayerStop("the engine wall factory is already replaced")
    _match_state.create_round_wall = lambda provenance: wall
    try:
        yield
    finally:
        _match_state.create_round_wall = create_round_wall


def _start_round(wall: Wall, match_seed: int | None, rules: RuleSet):
    """東1局を配牌まで進める。``match_seed`` なら引数の牌山はseedから独立に導いたもの。"""
    if match_seed is None:
        # 合成牌山：engineのseedを使わず、MatchStateの牌山生成だけを差し替える
        with _injected_wall(wall):
            match = MatchState(seed=0, rules=rules)
            round_state = match.start_round()
    else:
        if _match_state.create_round_wall is not create_round_wall:
            raise OnePlayerStop("the engine wall factory is replaced in a seeded run")
        match = MatchState(seed=match_seed, rules=rules)
        round_state = match.start_round()
    _require_wall(round_state, wall)
    return match, round_state


def _require_wall(round_state, wall: Wall) -> None:
    """配牌・通常山・王牌が ``wall`` と物理IDで一致し、136枚がそろうこと。"""
    live = wall.remaining_tiles
    expected = {seat: [] for seat in _SEAT_ORDER}
    position = 0
    for size in (4, 4, 4, 1):
        for seat in _SEAT_ORDER:  # 親は東家
            expected[seat].extend(tile.id for tile in live[position : position + size])
            position += size
    hands = {
        seat: sorted(t.id for t in round_state.hand_tiles(seat)) for seat in _SEAT_ORDER
    }
    every = [
        *(i for seat in _SEAT_ORDER for i in hands[seat]),
        *(t.id for t in round_state.remaining_tiles),
        *(t.id for t in round_state.dead_wall_tiles),
    ]
    if (
        round_state.dealer_seat is not ARM_SEAT
        or any(hands[seat] != sorted(expected[seat]) for seat in _SEAT_ORDER)
        or round_state.remaining_tiles != live[position:]
        or round_state.dead_wall_tiles != wall.dead_wall_tiles
        or sorted(every) != list(range(136))
    ):
        raise OnePlayerStop("the dealt round does not match the bound wall")


# ---------------------------------------------------------------------------
# checks
# ---------------------------------------------------------------------------


def _policy_kind(tile_type) -> int:
    return _POLICY_KIND_OFFSETS[tile_type.category] + tile_type.rank - 1


def _stage(round_state) -> str:
    status = round_state.riichi_status(ARM_SEAT)
    if round_state.phase is RoundPhase.AWAITING_RIICHI_DISCARD:
        return "declaration"
    if round_state.is_riichi_established(ARM_SEAT):
        return "accepted"
    if status is RiichiStatus.NONE:
        return "turn"
    raise OnePlayerStop("riichi is declared but neither pending nor accepted")


def _require_stage_set(stage: str, actions: tuple, round_state) -> None:
    """engineの合法集合がLearning one-player-v1の段階の契約に収まること。"""
    drawn = round_state.drawn_tile_id
    discards = [a for a in actions if type(a) is DiscardLegalAction]
    others = {type(a) for a in actions if type(a) is not DiscardLegalAction}
    if drawn is None or round_state.melds(ARM_SEAT) or not discards:
        raise OnePlayerStop(
            f"{stage}: the arm turn has no draw, has melds or no discard"
        )
    if stage == "turn":
        allowed = {RiichiLegalAction, TsumoLegalAction, AnkanLegalAction}
        allowed.add(NineTerminalsLegalAction)
    elif stage == "declaration":
        allowed = set()
    else:
        allowed = {TsumoLegalAction, AnkanLegalAction}
        if len(discards) != 1 or discards[0].tile_id != drawn:
            raise OnePlayerStop("accepted riichi: the only discard must be tsumogiri")
    if not others <= allowed or len(actions) != len(set(actions)):
        raise OnePlayerStop(
            f"{stage}: unexpected legal action types {sorted(map(str, others))}"
        )


def _require_mapping(legal, descriptor, round_state) -> None:
    """選ばれた打牌のdescriptorと物理牌の対応（最小物理ID・ツモ切り区別）。"""
    if type(legal) is not DiscardLegalAction:
        return
    hand = {t.id: t for t in round_state.hand_tiles(ARM_SEAT)}
    tile = hand.get(legal.tile_id)
    drawn = round_state.drawn_tile_id
    if tile is None or type(descriptor) is not DiscardActionDescriptor:
        raise OnePlayerStop("the chosen discard is not a physical tile in hand")
    tsumogiri = legal.tile_id == drawn
    same = [
        i
        for i, t in hand.items()
        if t.tile_type == tile.tile_type
        and t.is_red == tile.is_red
        and (i == drawn) == tsumogiri
    ]
    if (
        descriptor.is_tsumogiri != tsumogiri
        or descriptor.tile.tile_type.id != tile.tile_type.id
        or descriptor.tile.is_red != tile.is_red
        or legal.tile_id != min(same)
    ):
        raise OnePlayerStop("the chosen discard does not map to its canonical tile")


def _engine_waits(hand: tuple[Tile, ...], removed: int) -> tuple[int, ...]:
    rest = [t for t in hand if t.id != removed]
    if len(rest) != len(hand) - 1:
        raise OnePlayerStop("the declaration discard is not in hand")
    return tuple(sorted(t.id for t in find_winning_tile_types(rest)))


def _visible_kind_counts(observation) -> list[int]:
    """観測から独立に数えた、親に見える牌種ごとの枚数（手牌・全河・ドラ表示牌）。"""
    counts = [0] * 34
    if len(observation.hand_tiles) != DEALT_TILES + 1 or any(
        seat.melds for seat in observation.melds
    ):
        raise OnePlayerStop("the declaration hand is not 14 closed tiles")
    tiles = [*observation.hand_tiles, *observation.dora_indicators]
    for seat in observation.discards:
        tiles.extend(discard.tile for discard in seat.discards)
    for tile in tiles:
        counts[tile.tile_type.id] += 1
    if max(counts) > 4:
        raise OnePlayerStop("more than four copies of a kind are visible")
    return counts


def _declaration_check(decision, mapping_resolve, round_state, observation):
    """宣言牌の全候補で、engineの待ちとlisjongの待ち・未見枚数を照合する。"""
    context = decision.context
    candidates = [a for a in context.legal_actions if type(a) is DiscardAction]
    if len(candidates) != len(context.legal_actions):
        raise OnePlayerStop("declaration: the context offers non-discards")
    evaluator = StructuralShantenEvaluator()
    known = known_tile_counts(context.input)
    visible = _visible_kind_counts(observation)
    hand = round_state.hand_tiles(ARM_SEAT)
    found = {}
    for evaluation in evaluate_post_discard_hands(context.input, candidates, evaluator):
        legal = mapping_resolve(evaluation.action)
        engine = _engine_waits(hand, legal.tile_id)
        post = evaluation.post_discard_hand
        if evaluation.post_discard_shanten != 0:
            raise OnePlayerStop(
                "declaration: lisjong does not see the candidate tenpai"
            )
        waits = tuple(
            sorted(_policy_kind(t) for t in effective_tile_types(post, 0, evaluator))
        )
        unseen = sum(4 - visible[kind] for kind in engine)
        if (
            not engine
            or waits != engine
            or unseen != ukeire_count(post, known, 0, evaluator)
        ):
            raise OnePlayerStop(
                "declaration: engine and lisjong waits or unseen counts differ"
            )
        found[legal.tile_id] = {"unseen": unseen, "wait_kinds": list(engine)}
    return found


def _first_tenpai_discard(hand: tuple[Tile, ...]) -> bool:
    return any(_engine_waits(hand, tile.id) for tile in hand)


def _action_code(legal, round_state) -> str:
    if type(legal) is TsumoLegalAction:
        return "t"
    if type(legal) is RiichiLegalAction:
        return "r"
    if type(legal) is not DiscardLegalAction:
        raise OnePlayerStop(f"the arm chose {type(legal).__name__}, outside the round")
    tile = next(t for t in round_state.hand_tiles(ARM_SEAT) if t.id == legal.tile_id)
    return (
        f"d{tile.tile_type.id}"
        + ("r" if tile.is_red else "")
        + ("g" if legal.tile_id == round_state.drawn_tile_id else "")
    )


def _win_record(result, draw: int, accepted: bool) -> dict[str, object]:
    if (
        type(result) is not WinResult
        or result.method is not WinMethod.TSUMO
        or len(result.winners) != 1
        or result.winners[0].seat is not ARM_SEAT
    ):
        raise OnePlayerStop("the round ended other than by the arm's tsumo")
    winner = result.winners[0]
    facts = set()
    for candidate in winner.score_selection.max_score_candidates:
        yaku = {m.yaku for m in candidate.hand_value.yaku_evaluation.matches}
        dora = candidate.hand_value.dora_count
        facts.add(
            (
                candidate.winner_points,
                tuple(name for key, name in _INCIDENTAL_YAKU.items() if key in yaku),
                0 if dora is None else dora.ura,
            )
        )
    if len(facts) != 1:
        raise OnePlayerStop("the top score candidates disagree on the recorded facts")
    ((points, incidental, ura),) = facts
    if type(points) is not int or points <= 0:
        raise OnePlayerStop("the tsumo has no positive winner points")
    riichi = winner.context.riichi_status is not RiichiStatus.NONE
    if riichi != accepted or (ura and not riichi):
        raise OnePlayerStop("the win's riichi facts disagree with the round")
    return {
        "double_riichi": "double_riichi" in incidental,
        "draw": draw,
        "ippatsu": "ippatsu" in incidental,
        "points": points,
        "riichi": riichi,
        "tenhou": "tenhou" in incidental,
        "ura": ura,
    }


# ---------------------------------------------------------------------------
# one start
# ---------------------------------------------------------------------------


def _require_riichi_stick(accepted: bool, paid: int, declaration) -> None:
    """供託の支払いが立直の成立と一致し、全席見逃しなので宣言と成立が一致すること。"""
    if paid != -1000 * accepted or accepted != (declaration is not None):
        raise OnePlayerStop("the riichi stick does not match the accepted riichi")


def play_start(arm, summary, wall: Wall, *, match_seed: int | None, rules: RuleSet):
    """1開始・1腕を最後まで進め、客観記録を返す（armとsummaryはcallerが新しく作る）。

    ``match_seed`` がNoneなら合成牌山、そうでなければ ``wall`` は ``seed_wall(seed)``。
    Policyの例外は捕まえない（callerのwithでworkerを回収してSTOP）。
    """
    match, round_state = _start_round(wall, match_seed, rules)
    dealt = round_state.hand_tiles(ARM_SEAT)
    record = {
        "accepted": False,
        "actions": [],
        "dealt_engine_tenpai": bool(find_winning_tile_types(dealt)),
        "dealt_shanten": None,
        "declaration": None,
        "decisions": 0,
        "draws": 0,
        "first_riichi_legal": None,
        "first_tenpai_after_discard": None,
        "first_tenpai_discard": None,
        "first_tsumo_legal": None,
        "riichi_legal_tsumo_chosen": 0,
        "win": None,
    }
    arm_discards = 0
    while True:
        phase = round_state.phase
        seat = round_state.current_seat
        if phase is RoundPhase.FINISHED:
            break
        if phase is RoundPhase.AWAITING_DRAW:
            if arm_discards == MAX_DRAWS:
                break  # 親の18打目の反応windowを閉じた
            if seat is ARM_SEAT:
                record["draws"] += 1
            round_state.draw(seat)
        elif phase is RoundPhase.AWAITING_REACTIONS:
            target = round_state.pending_discard.tile.id
            round_state.resolve_reactions(
                {
                    reacting: PassLegalAction(ReactionOrigin.DISCARD, target)
                    for reacting in round_state.reacting_seats
                },
                expected_revision=round_state.revision,
            )
        elif phase is RoundPhase.AWAITING_DISCARD and seat is not ARM_SEAT:
            # 受動ツモ切り（engineがapply時に合法性を再導出して照合する）
            round_state.apply(
                seat,
                DiscardLegalAction(round_state.drawn_tile_id),
                expected_revision=round_state.revision,
            )
        elif (
            phase in (RoundPhase.AWAITING_DISCARD, RoundPhase.AWAITING_RIICHI_DISCARD)
            and seat is ARM_SEAT
        ):
            legal = _arm_decision(arm, summary, match, round_state, record)
            if type(legal) is DiscardLegalAction:
                arm_discards += 1
                if record[
                    "first_tenpai_after_discard"
                ] is None and find_winning_tile_types(round_state.hand_tiles(ARM_SEAT)):
                    record["first_tenpai_after_discard"] = record["draws"]
        else:
            raise OnePlayerStop(f"unexpected phase {phase.name} for {seat}")
    # 立直の成立は最終stateから読み、支払った供託と照合する
    record["accepted"] = round_state.is_riichi_established(ARM_SEAT)
    _require_riichi_stick(
        record["accepted"],
        round_state.riichi_payment_deltas.get(ARM_SEAT, 0),
        record["declaration"],
    )
    if round_state.phase is RoundPhase.FINISHED:
        record["win"] = _win_record(
            round_state.result, record["draws"], record["accepted"]
        )
    elif round_state.result is not None or record["draws"] != MAX_DRAWS:
        raise OnePlayerStop("the round was cut before the arm's 18th discard")
    return record


def _arm_decision(arm, summary, match, round_state, record):
    draw = record["draws"]
    stage = _stage(round_state)
    snapshot = round_state.legal_actions(ARM_SEAT)
    _require_stage_set(stage, snapshot.actions, round_state)
    types = {type(a) for a in snapshot.actions}
    riichi_legal = RiichiLegalAction in types
    tsumo_legal = TsumoLegalAction in types
    if riichi_legal and record["first_riichi_legal"] is None:
        record["first_riichi_legal"] = draw
    if tsumo_legal and record["first_tsumo_legal"] is None:
        record["first_tsumo_legal"] = draw
    if record["first_tenpai_discard"] is None and (
        riichi_legal
        or stage != "turn"
        or (
            draw == MAX_DRAWS
            and _first_tenpai_discard(round_state.hand_tiles(ARM_SEAT))
        )
    ):
        record["first_tenpai_discard"] = draw
    projection = project_legal_actions(snapshot, round_state)
    observation = build_seat_observation(match, ARM_SEAT)
    decision = build_decision(observation, projection.options)
    if record["dealt_shanten"] is None:
        own = decision.context.input.own_hand
        record["dealt_shanten"] = calculate_shanten(
            post_discard_concealed_hand(own.concealed_tiles, own.drawn_tile)
        )

    def resolve(action):
        return projection.resolve(decision.mapping.resolve(action))

    waits = None
    if stage == "declaration":
        waits = _declaration_check(decision, resolve, round_state, observation)
    action = execute_policy_with_trace(arm, decision.context, summary)
    descriptor = decision.mapping.resolve(action)
    legal = projection.resolve(descriptor)
    if legal not in snapshot.actions:
        raise OnePlayerStop("the chosen action is not in the engine legal set")
    _require_mapping(legal, descriptor, round_state)
    record["actions"].append(_action_code(legal, round_state))
    record["decisions"] += 1
    if riichi_legal and type(legal) is TsumoLegalAction:
        record["riichi_legal_tsumo_chosen"] += 1
    if waits is not None:
        if record["declaration"] is not None:
            raise OnePlayerStop("a second riichi declaration")
        record["declaration"] = {"draw": draw, **waits[legal.tile_id]}
    round_state.apply(ARM_SEAT, legal, expected_revision=snapshot.revision)
    return legal


def _self_check() -> None:
    if document_identity(EXPECTED_ONE_PLAYER_RULES) != ONE_PLAYER_RULES_DIGEST:
        raise OnePlayerStop("ONE_PLAYER_RULES_DIGEST does not match the document")


_self_check()


__all__ = [
    "ARM_SEAT",
    "EXPECTED_ONE_PLAYER_RULES",
    "MAX_DRAWS",
    "ONE_PLAYER_RULES_DIGEST",
    "OnePlayerStop",
    "one_player_rules",
    "play_start",
    "seed_wall",
    "synthetic_wall",
]
