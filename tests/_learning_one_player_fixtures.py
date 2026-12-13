"""#637の試験用fixture。実Learning・実Rust worker・実モデル・engineのseedは使わない。

- ``crafted_wall``: 親の配牌・自摸・他家の自摸・ドラ表示牌を指定した合成牌山
- ``StubArm`` / ``StubSummary``: lisjongのPolicy契約だけを満たす偽の腕と偽のGate summary
- ``FAKE_BOUND`` / ``fake_play*``: spawn worker内で偽hostの開始を進める（runnerの試験用）
"""

import hashlib
from types import SimpleNamespace

from lisjong.policy_contract import DiscardAction, RiichiAction, TsumoAction
from lisjong_engine.tile import STANDARD_TILES
from lisjong_engine.wall import DEAD_WALL_SIZE, Wall

from lisjong_arena.learning_one_player_development import runner
from lisjong_arena.learning_one_player_development.binding import PRODUCTION_IDENTITY

# 34種の番号（engineのTileType.id）
M = list(range(0, 9))  # 1m..9m -> M[0]..M[8]
P = list(range(9, 18))
S = list(range(18, 27))
EAST, SOUTH, WEST, NORTH, HAKU, HATSU, CHUN = range(27, 34)
LIVE = 136 - DEAD_WALL_SIZE


def crafted_wall(hand, draws=(), *, others=None, dora=None, ura=None):
    """親の13枚と第1〜k自摸を物理牌で固定した牌山。指定のない位置は残りの牌を順に置く。

    牌は34種の番号か ``(番号, True)``（赤五）。``others`` は ``{(k, 1..3): 牌}`` で、
    親の第k自摸の後に南・西・北家が引く牌を置く（受動ツモ切りなので河に出る）。
    """
    pool = list(STANDARD_TILES)

    def take(spec):
        kind, red = (spec, False) if isinstance(spec, int) else spec
        for tile in pool:
            if tile.tile_type.id == kind and tile.is_red == red:
                pool.remove(tile)
                return tile
        raise ValueError(f"no copy of {spec} left")

    live = [None] * LIVE
    dealer_slots = [*range(0, 4), *range(16, 20), *range(32, 36), 48]
    if len(hand) != 13:
        raise ValueError("the dealer hand needs 13 tiles")
    for slot, spec in zip(dealer_slots, hand, strict=True):
        live[slot] = take(spec)
    for k, spec in enumerate(draws, start=1):
        live[52 + 4 * (k - 1)] = take(spec)
    for (k, offset), spec in (others or {}).items():
        live[52 + 4 * (k - 1) + offset] = take(spec)
    dead = [None] * DEAD_WALL_SIZE
    if dora is not None:
        dead[4] = take(dora)
    if ura is not None:
        dead[5] = take(ura)
    for sequence in (live, dead):
        for index, tile in enumerate(sequence):
            if tile is None:
                sequence[index] = pool.pop(0)
    return Wall(live, dead)


def _discard(decision, prefer_drawn=True, kind=None):
    discards = [a for a in decision.legal_actions if type(a) is DiscardAction]
    if kind is not None:
        chosen = [a for a in discards if _kind(a.tile) == kind]
        return min(chosen, key=lambda a: (a.tsumogiri, a.tile.is_red))
    if prefer_drawn:
        drawn = [a for a in discards if a.tsumogiri]
        if drawn:
            return drawn[0]
    return discards[0]


_OFFSETS = {"manzu": 0, "pinzu": 9, "souzu": 18, "honor": 27}


def _kind(tile):
    return _OFFSETS[tile.tile_type.category.value] + tile.tile_type.rank - 1


class StubArm:
    """ツモ優先、``riichi`` なら立直、宣言牌・その他はツモ切り（``plan`` で打牌を指定可）。

    ``plan`` は ``{判断の番号: 34種の番号}``。呼ばれたcontextを ``contexts`` に残す。
    """

    def __init__(self, *, riichi=True, plan=None, fail_at=None):
        self.riichi, self.plan, self.fail_at = riichi, dict(plan or {}), fail_at
        self.contexts = []
        self.usage = None

    def choose_action(self, decision):
        self.contexts.append(decision)
        index = len(self.contexts)
        if self.fail_at == index:
            raise RuntimeError("synthetic arm failure")
        types = {type(a) for a in decision.legal_actions}
        if TsumoAction in types:
            return next(a for a in decision.legal_actions if type(a) is TsumoAction)
        if self.riichi and RiichiAction in types:
            return next(a for a in decision.legal_actions if type(a) is RiichiAction)
        return _discard(decision, kind=self.plan.get(index))

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        self.usage = {"cpu_seconds": 0.0, "peak_rss_bytes": 1}


class StubSummary:
    """Learning one-player-v1の ``document()`` と同じ形（関係を満たす合成の件数）。"""

    def __init__(self, arm="E"):
        self.arm, self.decisions = arm, 0

    def on_decision(self, trace):
        self.decisions += 1

    def document(self):
        reasons = {
            "in_g": 0,
            "late_turn": self.decisions,
            "meld_or_kan": 0,
            "parent_forced": 0,
            "parent_no_draw": 0,
            "parent_non_discard_available": 0,
            "parent_riichi": 0,
            "pre_draw_tenpai": 0,
            "riichi_declared": 0,
            "tenpai_discard_available": 0,
        }
        return {
            "arm": self.arm,
            "decisions": self.decisions,
            "g_decisions": 0,
            "gate": "monzen-g-v1",
            "reasons": reasons,
            "reentries": 0,
            "schema": PRODUCTION_IDENTITY["summary_schema"],
            "stages": {"declaration": 0, "riichi": 0, "turn": self.decisions},
        }


def _create_arm(arm, **kwargs):
    # C2 never declares riichi, C0 and E do: the arms differ on the same walls
    return StubArm(riichi=arm != "C2")


FAKE_MODELS = {"C0": b"c0\n", "C2": b"c2\n"}
FAKE_IDENTITY = {
    **PRODUCTION_IDENTITY,
    "c0_model_sha256": hashlib.sha256(FAKE_MODELS["C0"]).hexdigest(),
    "c2_model_sha256": hashlib.sha256(FAKE_MODELS["C2"]).hexdigest(),
    "reference_sha256": None,
    "worker_sha256": "3" * 64,
}
FAKE_BOUND = SimpleNamespace(
    host=SimpleNamespace(GateSummary=StubSummary, create_arm=_create_arm),
    models=FAKE_MODELS,
    identity=FAKE_IDENTITY,
    source=SimpleNamespace(worker="/fake/worker"),
)
FAKE_ENVIRONMENT = {"native": {"wheel_sha256": "0" * 64}, "learning": FAKE_IDENTITY}
FAKE_SOURCE = {
    "c0_model": "/fake/C0.model",
    "c2_model": "/fake/C2.model",
    "commit": PRODUCTION_IDENTITY["commit"],
    "reference": None,
    "root": "/fake/learning",
    "worker": "/fake/worker",
}


def rehearsal_plan(count=4, workers=2, label="fixture"):
    return runner.build_plan(
        mode="rehearsal",
        source=FAKE_SOURCE,
        expected_identity=FAKE_IDENTITY,
        environment=FAKE_ENVIRONMENT,
        arena_revision="a" * 40,
        wheel_path="/fake/wheel.whl",
        workers=workers,
        starts={"count": count, "label": label},
    )


def fake_play(task):
    return runner.play_bound_start(task, FAKE_BOUND, FAKE_ENVIRONMENT)


def fake_play_failure(task):
    if task.index == 2:
        raise RuntimeError("synthetic start failure")
    return fake_play(task)


def fake_play_drifted(task):
    item = fake_play(task)
    if task.index == 1:
        item["environment"] = {**FAKE_ENVIRONMENT, "native": {"wheel_sha256": "f" * 64}}
    return item
