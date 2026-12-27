"""牌譜への答え（段階B）のtest用の部品。牌譜は合成で、Miaiのコード・重みは使わない。

``play`` はRiichiEnvで合成の半荘を1つ打つ。``FakeLogTeacher`` は、復元した合法手を
``--analyze`` と同じ形で並べる偽の教師で、牌譜とは無関係に手を選ぶ。
"""

import json
import math
import random
from collections import Counter
from collections.abc import Callable

from _riichilab_source_pilot_fixtures import (
    END_EVENTS,
    NEUTRAL_1,
    NEUTRAL_2,
    NEUTRAL_3,
    RYUKYOKU,
    dahai,
    reach,
    reach_accepted,
    start_game,
    start_kyoku,
    tsumo,
)
from lisjong import policy_contract as lisjong
from lisjong.hand_evaluation import calculate_shanten
from riichienv import ActionType, RiichiEnv
from riichienv.hand import HandEvaluator

from lisjong_arena.miai_teacher.log_answers import (
    SeatScript,
    Situation,
    Step,
    prepare_game,
)
from lisjong_arena.riichienv.adapter.tile_conversion import (
    tile_from_physical_id,
    tile_to_mjai,
)

MODE = "4p-red-half"
_NAMES = [f"{rank}{suit}" for suit in "mps" for rank in range(1, 10)] + [*"ESWNPFC"]
_CLAIMS = (
    (ActionType.TSUMO, 0.9),
    (ActionType.RON, 0.7),
    (ActionType.RIICHI, 0.6),
    (ActionType.ANKAN, 0.8),
    (ActionType.KAKAN, 0.8),
    (ActionType.DAIMINKAN, 0.5),
    (ActionType.PON, 0.25),
    (ActionType.CHI, 0.1),
)


def _pick(observation, rng: random.Random):
    """向聴数を下げる向きに、乱数を混ぜて打つ。立直・鳴き・槓・和了を一通り起こす。"""
    by_type: dict = {}
    # RiichiEnvは手と席を毎回違う順で返す。乱数を使う前に、決まった順へ並べる
    for action in sorted(observation.legal_actions(), key=lambda a: a.to_mjai()):
        by_type.setdefault(action.action_type, []).append(action)
    for kind, chance in _CLAIMS:
        if kind in by_type and rng.random() < chance:
            return rng.choice(by_type[kind])
    if ActionType.PASS in by_type:
        return by_type[ActionType.PASS][0]
    hand = [tile_from_physical_id(tile) for tile in observation.hand]

    def cost(action):
        rest = list(hand)
        rest.remove(tile_from_physical_id(action.tile))
        return calculate_shanten(rest) + 0.9 * rng.random()

    return min(by_type[ActionType.DISCARD], key=cost)


def play(seed: int) -> list[dict]:
    rng = random.Random(seed)
    env = RiichiEnv(game_mode=MODE, seed=seed)
    observations = env.reset()
    while not env.done():
        observations = env.step(
            {seat: _pick(observations[seat], rng) for seat in sorted(observations)}
        )
    return [json.loads(e) if isinstance(e, str) else e for e in env.mjai_log]


RIICHI_HAND = "1m 2m 3m 4m 5m 6m 7m 8m 9m 9s 9s 4p".split()


def riichi_log(held: str, drawn: str, *turns: tuple[str, bool, bool]) -> list[dict]:
    """席0が ``RIICHI_HAND`` と ``held`` を持ち、最初に ``drawn`` をツモる局。

    ``turns`` は席0の各手番の（切る牌、ツモ切り、立直）。2巡目からは北をツモる。
    """
    events = [
        start_game(),
        start_kyoku([[*RIICHI_HAND, held], NEUTRAL_1, NEUTRAL_2, NEUTRAL_3]),
    ]
    for index, (tile, tsumogiri, declared) in enumerate(turns):
        events.append(tsumo(0, "N" if index else drawn))
        if declared:
            events.append(reach(0))
        events.append(dahai(0, tile, tsumogiri=tsumogiri))
        if declared:
            events.append(reach_accepted(0))
        for seat in (1, 2, 3):
            pai = "ES"[index]  # 席0は鳴けない
            events += [tsumo(seat, pai), dahai(seat, pai, tsumogiri=True)]
    return [*events, RYUKYOKU, *END_EVENTS]


KAN_HAND = "1m 2m 3m 7m 8m 9m E E 3p 5p".split()
_KAN_OTHERS = (
    "2p 3p 6p 7p 8p 1s 2s 4s 5s 6s 7s 8s 9s".split(),
    "2p 2p 7p 8p 8p W W N N C C F F".split(),
    "P P F F 6s 6s 7s 7s 8s 8s W W C".split(),
)


def kan_round(
    drawn: str,
    *turns: tuple[str, bool, bool],
    kan: str = "4p 4p 4p 4p",
    draws: tuple[str, ...] = (),
    river: str = "S",
    hand: list[str] | None = None,
    dora: str = "9m",
) -> list[dict]:
    """席0が最初のツモで ``kan`` を暗槓し、嶺上から ``drawn`` をツモる局（配牌から流局まで）。

    暗槓の後は 123m 789m EE 3p5p ＋ ``drawn``。4pを暗槓すれば、3p5pの4p待ちは使い切り。``turns`` は
    席0の各手番の（切る牌、ツモ切り、立直）。2巡目からは ``draws``、なければ北をツモる。
    """
    kan_tiles = kan.split()
    own = [*(KAN_HAND if hand is None else hand), *kan_tiles[:3]]
    events = [
        start_kyoku([own, *map(list, _KAN_OTHERS)], dora_marker="1s"),
        tsumo(0, kan_tiles[3]),
        {"type": "ankan", "actor": 0, "consumed": kan_tiles},
        {"type": "dora", "dora_marker": dora},
    ]
    later = iter(draws)
    for index, (tile, tsumogiri, declared) in enumerate(turns):
        events.append(tsumo(0, next(later, "N") if index else drawn))
        if declared:
            events.append(reach(0))
        events.append(dahai(0, tile, tsumogiri=tsumogiri))
        if declared:
            events.append(reach_accepted(0))
        for seat in (1, 2, 3):
            events += [tsumo(seat, river), dahai(seat, river, tsumogiri=True)]
            river = "1p"  # 席0は鳴けない
    return [*events, RYUKYOKU, END_EVENTS[0]]


def kan_log(drawn: str, *turns: tuple[str, bool, bool], **more) -> list[dict]:
    return [start_game(), *kan_round(drawn, *turns, **more), END_EVENTS[1]]


def script_of(events: list[dict], seat: int = 0) -> SeatScript:
    game = prepare_game(
        events, game_id="synthetic", bot_ids=(1, 2, 3, 4), game_mode=MODE
    )
    return game.seats[seat]


# -- 偽の教師 -----------------------------------------------------------------


def encode(action) -> dict:
    """lisjongの手を、MJAIの返答の形にする。"""
    actor = int(action.actor)

    def names(tiles):
        return [tile_to_mjai(tile) for tile in tiles]

    match action:
        case lisjong.PassAction():
            return {"type": "none"}
        case lisjong.RiichiAction():
            return {"type": "reach", "actor": actor}
        case lisjong.KyuushuKyuuhaiAction():
            return {"type": "ryukyoku", "actor": actor, "reason": "kyuushu"}
        case lisjong.DiscardAction():
            pai = tile_to_mjai(action.tile)
            done = action.tsumogiri
            return {"type": "dahai", "actor": actor, "pai": pai, "tsumogiri": done}
        case lisjong.AnkanAction():
            return {"type": "ankan", "actor": actor, "consumed": names(action.tiles)}
        case lisjong.TsumoAction():
            pai = tile_to_mjai(action.winning_tile)
            return {"type": "hora", "actor": actor, "target": actor, "pai": pai}
        case lisjong.RonAction():
            pai, target = tile_to_mjai(action.winning_tile), int(action.target)
            return {"type": "hora", "actor": actor, "target": target, "pai": pai}
    kind = {
        lisjong.ChiAction: "chi",
        lisjong.PonAction: "pon",
        lisjong.DaiminkanAction: "daiminkan",
    }[type(action)]
    return {
        "type": kind,
        "actor": actor,
        "target": int(action.target),
        "pai": tile_to_mjai(action.called_tile),
        "consumed": names(action.consumed_tiles),
    }


def _encode_for(step: Step, action) -> dict:
    if type(action) is not lisjong.KakanAction:
        return encode(action)
    own = step.decision.decision.input.players[int(action.actor)].melds
    kind = action.added_tile.tile_type
    pon = next(
        meld
        for meld in own
        if meld.kind is lisjong.MeldKind.PON and meld.tiles[0].tile_type == kind
    )
    return {
        "type": "kakan",
        "actor": int(action.actor),
        "pai": tile_to_mjai(action.added_tile),
        "consumed": [tile_to_mjai(tile) for tile in pon.tiles],
    }


def environment_waits(held: Counter) -> set[int]:
    """RiichiEnvが答える待ち。13枚の手にしか答えないので、暗槓の分は、手にない字牌の刻子で埋める。"""
    held = Counter({kind: count for kind, count in held.items() if count})
    for honor in range(27, 34):
        if held.total() < 13 and honor not in held:
            held[honor] = 3
    ids = [4 * kind + n for kind in held for n in range(held[kind])]
    return set(HandEvaluator(sorted(ids)).get_waits())


def _keeps_a_wait(step: Step, declaration) -> bool:
    """Miaiと同じく、自分で4枚持つ牌を除いた待ちが残るか。待ちはRiichiEnvに聞く。"""
    observed = step.decision.decision.input
    hand = [tile_to_mjai(tile) for tile in observed.own_hand.concealed_tiles]
    hand.remove(tile_to_mjai(declaration.tile))
    melds = observed.players[int(observed.self_seat)].melds
    kans = [tile_to_mjai(tile) for meld in melds for tile in meld.tiles]
    held = Counter(_NAMES.index(name.removesuffix("r")) for name in hand)
    owned = held + Counter(_NAMES.index(name.removesuffix("r")) for name in kans)
    return any(owned[wait] < 4 for wait in environment_waits(held))


def candidates(step: Step) -> list[dict]:
    """並べる手。立直は宣言牌ごとに分け、待ちを自分で使い切った宣言牌は挙げない。"""
    found = []
    for action in step.decision.decision.legal_actions:
        if type(action) is lisjong.RiichiAction:
            found += [
                {**encode(x), "type": "reach_dahai"}
                for x in step.declarations
                if _keeps_a_wait(step, x)
            ]
        else:
            found.append(_encode_for(step, action))
    return found


def silence() -> dict:
    return {
        "acted": False,
        "chosen_action": -1,
        "frames_consumed": 0,
        "reply": None,
        "top_k": [],
    }


class FakeLogTeacher:
    """1席分。``order`` は並べる手の順を、``change`` は答えを1つだけ書き換える。"""

    def __init__(
        self,
        script: SeatScript,
        *,
        order: Callable[[Step, list[dict]], list[dict]] | None = None,
        change: Callable[[Step, dict], object] = lambda step, answer: None,
    ) -> None:
        self._steps = iter(script.steps)
        self._order = order or self._shuffled
        self._change = change
        self._pending: tuple[int, dict] | None = None

    @staticmethod
    def _shuffled(step: Step, found: list[dict]) -> list[dict]:
        random.Random(step.line.event_index).shuffle(found)
        return found

    def exchange(self, line: bytes, _deadline: float) -> bytes:
        step = next(self._steps)
        assert line.decode("ascii") == step.line.text
        answer = self._answer(step)
        self._change(step, answer)
        return json.dumps(answer).encode()

    def _answer(self, step: Step) -> dict:
        answer = silence()
        if step.situation is Situation.SILENT:
            return answer  # 新しい判断が来るまで、宣言牌を覚えている
        pending, self._pending = self._pending, None
        if step.situation is Situation.OWN_REACH and pending is not None:
            chosen, reply = pending
            return answer | {"acted": True, "chosen_action": chosen, "reply": reply}
        if step.situation not in (Situation.CHOICE, Situation.SINGLE):
            return answer
        listed = self._order(step, candidates(step))
        # 実物の表示と同じく、合計1の確率を有効6桁で書く
        weights = [math.exp(-0.7 * n) for n in range(len(listed))]
        shares = [float(f"{x / sum(weights):.6g}") for x in weights]
        answer["top_k"] = [
            {"action_id": 100 + n, "label": "x", "logit": -n, "mjai": m, "prob": p}
            for n, (m, p) in enumerate(zip(listed, shares, strict=True))
        ]
        reply = listed[0]
        if reply["type"] == "reach_dahai":
            self._pending = 100, {**reply, "type": "dahai"}
            reply = {"type": "reach", "actor": reply["actor"]}
        return answer | {"acted": True, "chosen_action": 100, "reply": reply}


def recorded_table(script: SeatScript) -> dict[str, list]:
    """``_miai_teacher_fake_bot`` のrecordedが引く表（それまでの行のdigestから答え）。"""
    from _miai_teacher_fake_bot import digest

    bot, lines, table = FakeLogTeacher(script), [], {}
    for step in script.steps:
        lines.append(step.line.text.encode("ascii"))
        table[digest(lines)] = [json.loads(bot.exchange(lines[-1], 0.0)), None]
    return table
