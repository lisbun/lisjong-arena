"""教師bot接続のtest用の部品。Miaiのコード・重みは使わない。"""

import json
import time
import unittest

from _engine_aabb_protocol_fixtures import ARENA_REVISION, ENVIRONMENT, INCUMBENT
from _miai_teacher_fake_bot import reply as passive_reply
from lisjong.policy_contract import DiscardAction, PassAction
from lisjong_engine import action_descriptor as actions
from lisjong_engine.observation import ObservationDecisionKind, SeatObservation
from lisjong_engine.public_state import (
    PublicDiscard,
    PublicRiichiStatus,
    SeatDiscards,
    SeatMelds,
    SeatRiichiState,
    SeatScore,
)
from lisjong_engine.rules import RiichiAnkanPolicy
from lisjong_engine.seat import Seat
from lisjong_engine.wind import Wind

from lisjong_arena.miai_teacher.block import BlockSpec
from lisjong_arena.miai_teacher.mjai_stream import SEAT_INDEX, SEATS
from lisjong_arena.miai_teacher.rules import ENGINE_REVISION
from lisjong_arena.miai_teacher.sandbox import (
    BoundFile,
    ExternalBot,
    SandboxLimits,
    SystemFile,
)
from lisjong_arena.miai_teacher.tiles import tile_from_name, tile_name

E, S, W, N = SEATS
KIND = ObservationDecisionKind
LIMITS = SandboxLimits(
    memory_bytes=1 << 30,
    tasks=8,
    cpu_percent=100,
    runtime_seconds=3_600,
    scratch_bytes=1 << 20,
    reply_seconds=30.0,
    line_bytes=1 << 16,
    output_bytes=1 << 24,
    start_seconds=60.0,
    stop_seconds=5.0,
)
BOT = ExternalBot(
    identity="fake-teacher-v1",
    argv=("/bot/program", "{seat}"),
    files=(BoundFile("/somewhere/program", "/bot/program", "b" * 64),),
    system_files=(SystemFile("/lib/x86_64-linux-gnu/libm.so.6", "c" * 64),),
    limits=LIMITS,
)

needs_stage_a_engine = unittest.skipUnless(
    hasattr(RiichiAnkanPolicy, "PRESERVE_CONCEALED_WAIT_ONLY"),
    "the installed lisjong-engine does not have the rules of stage A",
)
"""段階Aのルールで局を進める試験に付ける。skipは成功ではない（CIの専用jobがskipを失敗にする）。"""

SEED = 472_005
MEASURED = {
    "arena": {
        **ENVIRONMENT,
        "provenance": {
            **ENVIRONMENT["provenance"],
            "lisjong_engine_revision": ENGINE_REVISION,
        },
    },
    "host": {
        "kernel": "6.0",
        "machine": "x86_64",
        "sandbox_files": {"/usr/bin/sh": "e" * 64},
        "systemd": "255",
    },
}
SPEC = BlockSpec(
    seed=SEED,
    teacher=BOT,
    policy=INCUMBENT,
    arena_revision=ARENA_REVISION,
    environment=MEASURED,
    replay_placements=(0,),
)


class PassivePolicy:
    """鳴かず・立直せず、ツモった牌をそのまま切る。"""

    created: list = []

    def __init__(self):
        PassivePolicy.created.append(self)

    def choose_action(self, decision):
        for action in decision.legal_actions:
            if isinstance(action, PassAction):
                return action
            if isinstance(action, DiscardAction) and action.tsumogiri:
                return action
        return decision.legal_actions[-1]


def tiles(text: str) -> tuple:
    """``"1m 5pr E"`` のような空白区切りの牌。"""
    return tuple(tile_from_name(name) for name in text.split())


def observe(
    viewer: Seat,
    kind: ObservationDecisionKind,
    hand: str,
    *,
    drawn: str | None = None,
    wall: int,
    rivers: dict | None = None,
    melds: dict | None = None,
    dora: str = "9s",
    sticks: int = 0,
    scores: tuple = (25_000,) * 4,
    established: tuple = (),
    honba: int = 0,
) -> SeatObservation:
    """東1局の観測。``rivers`` は ``{席: [(牌, ツモ切り, 立直宣言), ...]}``。"""
    rivers = rivers or {}
    order = iter(range(100))
    return SeatObservation(
        viewer_seat=viewer,
        decision_kind=kind,
        hand_number=1,
        honba=honba,
        riichi_sticks=sticks,
        hand_tiles=tiles(hand) + (() if drawn is None else tiles(drawn)),
        drawn_tile=None if drawn is None else tile_from_name(drawn),
        discards=tuple(
            SeatDiscards(
                seat,
                tuple(
                    PublicDiscard(
                        order=next(order),
                        tile=tile_from_name(name),
                        is_tsumogiri=tsumogiri,
                        is_riichi_declaration=declared,
                    )
                    for name, tsumogiri, declared in rivers.get(seat, ())
                ),
            )
            for seat in SEATS
        ),
        melds=tuple(SeatMelds(s, tuple((melds or {}).get(s, ()))) for s in SEATS),
        dora_indicators=tiles(dora),
        remaining_live_wall_count=wall,
        scores=tuple(SeatScore(s, p) for s, p in zip(SEATS, scores, strict=True)),
        dealer_seat=E,
        prevailing_wind=Wind.EAST,
        riichi_states=tuple(
            SeatRiichiState(
                seat,
                PublicRiichiStatus.ESTABLISHED
                if seat in established
                else PublicRiichiStatus.NONE,
            )
            for seat in SEATS
        ),
    )


def encode(action, observation: SeatObservation) -> dict:
    """合法手を、Miaiの出力と同じ形のMJAIにする（``select_action`` の逆の対応）。"""
    actor = SEAT_INDEX[observation.viewer_seat]

    def names(items):
        return [tile_name(tile) for tile in items]

    if isinstance(action, actions.PassActionDescriptor):
        return {"type": "none"}
    if isinstance(action, actions.DiscardActionDescriptor):
        return {
            "type": "dahai",
            "actor": actor,
            "pai": tile_name(action.tile),
            "tsumogiri": action.is_tsumogiri,
        }
    if isinstance(action, actions.RiichiActionDescriptor):
        return {"type": "reach", "actor": actor}
    if isinstance(action, actions.AnkanActionDescriptor):
        return {"type": "ankan", "actor": actor, "consumed": names(action.tiles)}
    if isinstance(action, actions.KakanActionDescriptor):
        kind = action.tile.tile_type
        own = next(m for m in observation.melds if m.seat is observation.viewer_seat)
        pon = next(m for m in own.melds if {t.tile_type for t in m.tiles} == {kind})
        pai = tile_name(action.tile)
        consumed = names(pon.tiles)
        return {"type": "kakan", "actor": actor, "pai": pai, "consumed": consumed}
    if isinstance(action, actions.NineTerminalsActionDescriptor):
        return {"type": "ryukyoku", "actor": actor, "reason": "kyuushu"}
    win = {"type": "hora", "actor": actor, "pai": tile_name(action.tile)}
    if isinstance(action, actions.TsumoActionDescriptor):
        return {**win, "target": actor}
    target = SEAT_INDEX[action.from_seat]
    if isinstance(action, actions.RonActionDescriptor):
        return {**win, "target": target}
    kind = {
        actions.ChiActionDescriptor: "chi",
        actions.PonActionDescriptor: "pon",
        actions.DaiminkanActionDescriptor: "daiminkan",
    }[type(action)]
    return {
        **win,
        "type": kind,
        "target": target,
        "consumed": names(action.consumed_tiles),
    }


class InProcessBot:
    """``SandboxedBot`` と同じ形の、同じprocess内で動く偽bot（隔離しない）。"""

    created: list = []

    def __init__(self, bot, seat, owner=None):
        self.seat = seat
        self.owner = owner
        self.lines = []
        self.finished = False
        self.closed = False
        InProcessBot.created.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_exception):
        self.closed = True

    def answer(self, event):
        return passive_reply(event, self.seat)

    def exchange(self, line, deadline):
        assert deadline > time.monotonic()
        self.lines.append(line)
        reply = self.answer(json.loads(line))
        return json.dumps(reply, separators=(",", ":")).encode()

    def usage(self):
        count = len(self.lines)
        return {"cpu_microseconds": 10 * count, "memory_peak_bytes": 1_000 + count}

    def finish(self):
        self.finished = True


class BrokenAtTheEnd:
    """終端（EOF）だけを読めない標準出力。そこまでの行は正しく届く。"""

    def __init__(self, stream):
        self._stream = stream

    def read(self, size):
        if chunk := self._stream.read(size):
            return chunk
        raise OSError(5, "Input/output error")

    def close(self):
        self._stream.close()
