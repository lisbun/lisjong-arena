"""1卓ごとの照合と、HB0の集計値（lisjong-arena#647 C-2・C-3・B1〜B3・F1・F2）。

照合はすべてfail closedで、どれか1つでも満たさなければrun全体をSTOPにする。

- `start_game.game_uuid`がmanifestのUUIDと一致する（必須）。`game_mode`があれば
  `4p-red-half`。
- 既存validatorの結果を捨てない: 全局で4席の配牌がそろい再構成でき、伏せ・欠落の
  ツモが0で、局数・ツモ数が独立列挙と一致する。
- replayが受理し、漏洩検査・公開stateの不整合が0。対局単位の拒否理由の許容
  listは空（既定STOP）。
- producerの`DecisionAnchor`と独立列挙のkey集合・decision種別・適用済みprefix・
  response batch・観測者の打牌数・立直成立が一致する。
- 行動mappingの非対応は許容しない（F2により暗槓への国士ロンも含めて既定STOP）。
- hidden行の手牌サイズ・既知位置の牌数が整合し、全席の物理inventory（4家の
  手牌・副露・鳴かれていない河・ドラ表示牌）が牌種ごとに4枚以下、赤5が色ごとに
  1枚以下である。これはproducerが作ったstateに対する独立な計算で、独立な二重
  replayではない。

出力は集計値だけで、UUID・行・手牌を含めない。supportの目安は経験的なもので、
精度・区間・検出力を保証しない（B3）。
"""

from collections import Counter
from collections.abc import Mapping

from lisjong.belief import TILE_TYPE_COUNT, red_five_index, tile_type_index
from lisjong.policy_contract.meld import MeldKind
from lisjong.policy_contract.riichi import RiichiState
from lisjong.policy_contract.seat import Seat
from lisjong.policy_contract.tile import TileCategory, TileType

from lisjong_arena.phase2_training_anchor.structural_wait import WAIT_MECHANISM_NAMES
from lisjong_arena.riichilab_downstream_qualification.behavior import ActionFamily
from lisjong_arena.riichilab_downstream_qualification.hidden_truth import (
    HiddenStateTruth,
)
from lisjong_arena.riichilab_downstream_qualification.player_safe import (
    PlayerSafeDecisionSnapshot,
)
from lisjong_arena.riichilab_downstream_qualification.replay import (
    GameReplayResult,
    ObservedDecision,
)
from lisjong_arena.riichilab_hb0_feasibility.enumerator import (
    CALL_RESPONSE,
    EnumeratedDecision,
    Enumeration,
)
from lisjong_arena.riichilab_hb0_feasibility.guards import Hb0Stop, require
from lisjong_arena.riichilab_hb0_feasibility.manifest import PilotGame
from lisjong_arena.riichilab_hb0_feasibility.raw_reader import GameRecords

GAME_MODE = "4p-red-half"
SEAT_COUNT = 4
OPPONENTS_PER_DECISION = 3
_MAX_COPIES = 4
_MAX_RED_PER_SUIT = 1
_SUITS = (
    (TileCategory.MANZU, "m"),
    (TileCategory.PINZU, "p"),
    (TileCategory.SOUZU, "s"),
)
_HONORS = ("E", "S", "W", "N", "P", "F", "C")

CATEGORIES = ("riichi_accepted", "riichi_declared", "open", "menzen_non_riichi")
TURN_BUCKETS = ("1-6", "7-12", "13+")
WAIT_CLASSES = ("1_9", "2_8", "3_7", "4_6", "5", "wind", "dragon")
SHAPES = (
    "ryanmen",
    "ryanmen_low_side",
    "ryanmen_high_side",
    "kanchan",
    "penchan",
    "shanpon",
    "tanki",
    "kokushi",
)
GUIDED_SHAPES = ("ryanmen", "kanchan", "penchan", "shanpon", "tanki")
SUPPORT_GUIDE = {
    "riichi_positive_episodes": 200,
    "riichi_positive_uuids": 50,
    "wait_class_episodes": 20,
    "wait_class_uuids": 10,
    "shape_episodes": 20,
    "shape_uuids": 10,
}
"""立直の形別supportの経験的な目安（B3。結果を見て変えない）。"""


def _tile_tables() -> tuple[tuple[str, ...], tuple[str, ...]]:
    labels = [""] * TILE_TYPE_COUNT
    classes = [""] * TILE_TYPE_COUNT
    by_rank = {1: "1_9", 9: "1_9", 2: "2_8", 8: "2_8", 3: "3_7", 7: "3_7"}
    by_rank.update({4: "4_6", 6: "4_6", 5: "5"})
    for category, suffix in _SUITS:
        for rank in range(1, 10):
            index = tile_type_index(TileType(category, rank))
            labels[index] = f"{rank}{suffix}"
            classes[index] = by_rank[rank]
    for rank, label in enumerate(_HONORS, start=1):
        index = tile_type_index(TileType(TileCategory.HONOR, rank))
        labels[index] = label
        classes[index] = "wind" if rank <= 4 else "dragon"
    if "" in labels or "" in classes:
        raise RuntimeError("tile label table is incomplete")
    return tuple(labels), tuple(classes)


TILE_LABELS, TILE_WAIT_CLASSES = _tile_tables()


def physical_inventory_is_consistent(
    snapshot: PlayerSafeDecisionSnapshot, hidden: HiddenStateTruth
) -> bool:
    """全席の既知位置の物理牌が、牌種ごとに4枚以下・赤5が色ごとに1枚以下か。"""
    counts = [0] * TILE_TYPE_COUNT
    reds = [0, 0, 0]

    def add(tile) -> None:
        counts[tile_type_index(tile.tile_type)] += 1
        if tile.is_red:
            reds[red_five_index(tile.tile_type.category)] += 1

    for tile in snapshot.own_concealed_tiles:
        add(tile)
    for melds in snapshot.public.melds:
        for meld in melds:
            for tile in meld.tiles:
                add(tile)
    for discards in snapshot.public.discards:
        for discard in discards:
            if discard.called_by is None:
                add(discard.tile)
    for tile in snapshot.public.dora_indicators:
        add(tile)
    for row in hidden.rows:
        for index, count in enumerate(row.expected_counts.counts):
            counts[index] += count
        for suit, present in enumerate(row.expected_counts.red_five_present):
            reds[suit] += 1 if present else 0
    return all(count <= _MAX_COPIES for count in counts) and all(
        red <= _MAX_RED_PER_SUIT for red in reds
    )


def check_game(
    game: PilotGame,
    records: GameRecords,
    enumeration: Enumeration,
    replay: GameReplayResult,
) -> tuple[tuple[EnumeratedDecision, ObservedDecision], ...]:
    """1卓の全照合。満たさなければ`Hb0Stop`。返り値はkey順の(期待, 観測)の組。"""
    start = records.events[0]
    require(start.get("type") == "start_game", "start_game_missing")
    require(start.get("game_uuid") == game.game_id, "start_game_uuid_mismatch")
    names = start.get("names")
    require(
        type(names) is list and len(names) == SEAT_COUNT, "start_game_names_invalid"
    )
    if "game_mode" in start:
        require(start["game_mode"] == GAME_MODE, "game_mode_mismatch")

    validation = records.validation
    coverage = validation.hidden_information
    require(validation.lifecycle_valid is True, "validation_lifecycle_invalid")
    require(
        coverage.masked_tsumo_count == 0 and coverage.missing_tsumo_count == 0,
        "validation_masked_or_missing_tsumo",
    )
    require(
        coverage.all_seat_initial_hand_rounds
        == coverage.reconstructable_rounds
        == coverage.round_count,
        "validation_hidden_coverage_incomplete",
    )
    require(coverage.round_count == enumeration.rounds, "round_count_mismatch")
    require(coverage.actual_tsumo_count == enumeration.tsumo_count, "tsumo_mismatch")

    require(replay.game_id == game.game_id, "replay_game_id_mismatch")
    if not replay.replayable:
        reason = replay.unsupported_reason
        raise Hb0Stop(f"game_rejected:{'none' if reason is None else reason.value}")
    require(replay.rounds == enumeration.rounds, "round_count_mismatch")
    require(replay.leakage_check_failures == 0, "leakage_check_failed")
    require(replay.replay_consistency_failures == 0, "public_state_inconsistent")

    expected = {decision.key: decision for decision in enumeration.decisions}
    require(len(expected) == len(enumeration.decisions), "enumerator_duplicate_key")
    produced: dict[tuple[int, int, int], ObservedDecision] = {}
    for decision in replay.decisions:
        anchor = decision.anchor
        require(anchor is not None, "producer_anchor_missing")
        assert anchor is not None
        key = (anchor.round_ordinal, anchor.record_index, int(anchor.actor))
        require(key not in produced, "producer_duplicate_key")
        produced[key] = decision
    require(produced.keys() == expected.keys(), "decision_key_mismatch")

    checked = []
    for key in sorted(expected):
        wanted = expected[key]
        observed = produced[key]
        anchor = observed.anchor
        assert anchor is not None
        snapshot = observed.snapshot
        viewer = snapshot.viewer_seat
        require(anchor.actor == viewer, "anchor_actor_mismatch")
        require(snapshot.decision_kind.value == wanted.kind, "decision_kind_mismatch")
        require(
            anchor.applied_prefix_length
            == wanted.applied_prefix_length
            == snapshot.visible_event_index,
            "applied_prefix_mismatch",
        )
        batch = wanted.applied_prefix_length if wanted.kind == CALL_RESPONSE else None
        require(anchor.response_batch_start == batch, "response_batch_mismatch")
        require(observed.bot_id == game.seat_bots[wanted.actor], "bot_mismatch")
        require(
            len(snapshot.public.discards[int(viewer)])
            == wanted.observer_prior_discards,
            "observer_discard_count_mismatch",
        )
        require(
            (snapshot.public.riichi_states[int(viewer)] is RiichiState.ACCEPTED)
            == wanted.observer_riichi_accepted,
            "observer_riichi_state_mismatch",
        )
        if observed.mapped.family is ActionFamily.UNSUPPORTED:
            reason = observed.mapped.unsupported_reason
            raise Hb0Stop(
                f"decision_unsupported:{'none' if reason is None else reason.value}"
            )
        hidden = observed.hidden
        require(hidden.viewer_seat == viewer, "hidden_viewer_mismatch")
        require(
            hidden.concealed_size_consistent and hidden.tile_conservation_consistent,
            "hidden_state_inconsistent",
        )
        for row in hidden.rows:
            require(row.concealed_size_is_consistent, "hidden_row_size_inconsistent")
            require(
                (row.structural_wait.mask is None) == (row.wait_mechanisms is None),
                "wait_mechanisms_presence_mismatch",
            )
        require(
            physical_inventory_is_consistent(snapshot, hidden),
            "physical_inventory_exceeded",
        )
        checked.append((wanted, observed))
    return tuple(checked)


def target_category(snapshot: PlayerSafeDecisionSnapshot, seat: Seat) -> str:
    """判断時点の公開情報によるtarget席の区分（C-3）。暗槓だけなら門前。"""
    state = snapshot.public.riichi_states[int(seat)]
    if state is RiichiState.ACCEPTED:
        return "riichi_accepted"
    if state is RiichiState.DECLARED:
        return "riichi_declared"
    if any(
        meld.kind is not MeldKind.ANKAN for meld in snapshot.public.melds[int(seat)]
    ):
        return "open"
    return "menzen_non_riichi"


def turn_bucket(prior_discards: int) -> str:
    """巡目＝その局で観測者が既に行った打牌数＋1。"""
    turn = prior_discards + 1
    if turn <= 6:
        return "1-6"
    if turn <= 12:
        return "7-12"
    return "13+"


def _episode_counts(episodes: set[tuple[str, int, int]]) -> dict[str, int]:
    return {
        "episodes": len(episodes),
        "uuids": len({episode[0] for episode in episodes}),
    }


class Hb0Aggregate:
    """照合済みの卓だけを集計する。部分的な列挙を全体の分母にしない。"""

    def __init__(self) -> None:
        self._games = 0
        self._rounds = 0
        self._tsumo = 0
        self._decisions_by_observer: Counter[str] = Counter()
        self._mode_present = 0
        self._slices: Counter[str] = Counter()
        self._wait_status: Counter[str] = Counter()
        self._wait_status_by_observer: Counter[str] = Counter()
        self._mechanism_rows = 0
        self._mechanism_positive_rows: Counter[str] = Counter()
        self._dimension_rows: Counter[str] = Counter()
        self._category_episodes: dict[str, set[tuple[str, int, int]]] = {}
        self._riichi_zero_rows = 0
        self._riichi_groups: dict[str, set[tuple[str, int, int]]] = {}
        self._red_rows: Counter[str] = Counter()
        self._red_episodes: dict[str, set[tuple[str, int, int]]] = {
            suffix: set() for _, suffix in _SUITS
        }

    def add_game(
        self,
        game: PilotGame,
        records: GameRecords,
        enumeration: Enumeration,
        replay: GameReplayResult,
    ) -> None:
        checked = check_game(game, records, enumeration, replay)
        self._games += 1
        self._rounds += enumeration.rounds
        self._tsumo += enumeration.tsumo_count
        if "game_mode" in records.events[0]:
            self._mode_present += 1
        for wanted, observed in checked:
            self._add_decision(game, wanted, observed)

    def _group(self, name: str) -> set[tuple[str, int, int]]:
        return self._riichi_groups.setdefault(name, set())

    def _add_decision(
        self, game: PilotGame, wanted: EnumeratedDecision, observed: ObservedDecision
    ) -> None:
        snapshot = observed.snapshot
        viewer = snapshot.viewer_seat
        observer = str(int(viewer))
        self._decisions_by_observer[observer] += 1
        self._slices[wanted.slice_name] += 1
        bucket = turn_bucket(wanted.observer_prior_discards)
        accepted_opponents = sum(
            snapshot.public.riichi_states[seat] is RiichiState.ACCEPTED
            for seat in range(SEAT_COUNT)
            if seat != int(viewer)
        )
        for row in observed.hidden.rows:
            target = row.identity.seat
            category = target_category(snapshot, target)
            episode = (game.game_id, wanted.round_ordinal, int(target))
            mask = row.structural_wait.mask
            if mask is None:
                reason = row.structural_wait.unavailable_reason
                assert reason is not None
                status = "unavailable"
                self._wait_status[f"unavailable:{reason.value}"] += 1
            elif any(mask):
                status = "positive"
            else:
                status = "negative"
            self._wait_status[status] += 1
            self._wait_status_by_observer[f"{observer}|{status}"] += 1
            dimensions = {
                "category_turn": f"{category}/{bucket}",
                "decision_slice": wanted.slice_name,
                "observer_seat": observer,
                "target_offset": str(row.identity.viewer_relative_offset),
                "target_dealer": (
                    "dealer" if target == snapshot.dealer_seat else "non_dealer"
                ),
                "target_selected": (
                    "teacher_seat"
                    if int(target) in game.teacher_seats
                    else "other_seat"
                ),
                "observer_riichi": snapshot.public.riichi_states[int(viewer)].value,
                "accepted_riichi_opponents": str(accepted_opponents),
            }
            for dimension, value in dimensions.items():
                self._dimension_rows[f"{dimension}|{value}|{status}"] += 1
            self._category_episodes.setdefault(f"{category}|{status}", set()).add(
                episode
            )

            for suit, (_, suffix) in enumerate(_SUITS):
                if row.expected_counts.red_five_present[suit]:
                    self._red_rows[suffix] += 1
                    self._red_episodes[suffix].add(episode)

            mechanisms = row.wait_mechanisms
            if mechanisms is not None:
                self._mechanism_rows += 1
                for name in WAIT_MECHANISM_NAMES:
                    if any(getattr(mechanisms, name)):
                        self._mechanism_positive_rows[name] += 1

            if category != "riichi_accepted" or mask is None:
                continue
            if not any(mask):
                self._riichi_zero_rows += 1
                self._group("zero_wait").add(episode)
                continue
            assert mechanisms is not None
            self._group("positive").add(episode)
            for index, value in enumerate(mask):
                if value:
                    self._group(f"class:{TILE_WAIT_CLASSES[index]}").add(episode)
                    self._group(f"tile:{TILE_LABELS[index]}").add(episode)
            low = any(mechanisms.ryanmen_low_side)
            high = any(mechanisms.ryanmen_high_side)
            flags = {
                "ryanmen": low or high,
                "ryanmen_low_side": low,
                "ryanmen_high_side": high,
                "kanchan": any(mechanisms.kanchan),
                "penchan": any(mechanisms.penchan),
                "shanpon": any(mechanisms.shanpon),
                "tanki": any(mechanisms.tanki),
                "kokushi": any(mechanisms.kokushi),
            }
            for shape, present in flags.items():
                if present:
                    self._group(f"shape:{shape}").add(episode)

    def to_value(self) -> dict[str, object]:
        decisions = sum(self._decisions_by_observer.values())
        rows = decisions * OPPONENTS_PER_DECISION
        observers = [str(seat) for seat in range(SEAT_COUNT)]
        dimensions: dict[str, dict[str, dict[str, int]]] = {}
        for key, count in sorted(self._dimension_rows.items()):
            dimension, value, status = key.split("|")
            dimensions.setdefault(dimension, {}).setdefault(value, {})[status] = count
        categories = {}
        for category in CATEGORIES:
            entry = {}
            for status in ("positive", "negative", "unavailable"):
                counts = _episode_counts(
                    self._category_episodes.get(f"{category}|{status}", set())
                )
                entry[f"{status}_episodes"] = counts["episodes"]
                entry[f"{status}_uuids"] = counts["uuids"]
            categories[category] = entry
        unavailable = {
            key.split(":", 1)[1]: count
            for key, count in sorted(self._wait_status.items())
            if key.startswith("unavailable:")
        }
        exact_wait_rows = self._wait_status["positive"] + self._wait_status["negative"]
        positive = _episode_counts(self._group("positive"))
        zero = _episode_counts(self._group("zero_wait"))
        return {
            "denominators": {
                "games": self._games,
                "rounds": self._rounds,
                "decisions": decisions,
                "opponent_rows": rows,
                "decisions_by_observer_seat": {
                    seat: self._decisions_by_observer[seat] for seat in observers
                },
                "opponent_rows_by_observer_seat": {
                    seat: self._decisions_by_observer[seat] * OPPONENTS_PER_DECISION
                    for seat in observers
                },
            },
            "validation_totals": {"rounds": self._rounds, "tsumo": self._tsumo},
            "start_game": {
                "game_mode_present": self._mode_present,
                "game_mode_absent": self._games - self._mode_present,
            },
            "decision_slices": dict(sorted(self._slices.items())),
            "surfaces": {
                "player_safe_snapshot": {
                    "exact_decisions": decisions,
                    "known_unsupported_decisions": 0,
                    "game_rejected_decisions": 0,
                    "unknown_decisions": 0,
                },
                "hidden_counts_red": {"exact_rows": rows},
                "structural_wait": {
                    "exact_rows": exact_wait_rows,
                    "positive_rows": self._wait_status["positive"],
                    "negative_rows": self._wait_status["negative"],
                    "unavailable_rows": unavailable,
                    "by_observer_seat": {
                        seat: {
                            status: self._wait_status_by_observer[f"{seat}|{status}"]
                            for status in ("positive", "negative", "unavailable")
                        }
                        for seat in observers
                    },
                },
                "wait_mechanisms": {
                    "rows": self._mechanism_rows,
                    "rows_with_mechanism": {
                        name: self._mechanism_positive_rows[name]
                        for name in WAIT_MECHANISM_NAMES
                    },
                },
            },
            "row_strata": dimensions,
            "category_episodes": categories,
            "riichi_accepted_support": {
                "positive_episodes": positive["episodes"],
                "positive_uuids": positive["uuids"],
                "zero_wait": {
                    "rows": self._riichi_zero_rows,
                    "episodes": zero["episodes"],
                    "uuids": zero["uuids"],
                },
                "wait_classes": {
                    name: _episode_counts(self._group(f"class:{name}"))
                    for name in WAIT_CLASSES
                },
                "shapes": {
                    name: _episode_counts(self._group(f"shape:{name}"))
                    for name in SHAPES
                },
                "tiles_low_support": {
                    label: len(self._group(f"tile:{label}")) for label in TILE_LABELS
                },
            },
            "red_five": {
                suffix: {
                    "rows": self._red_rows[suffix],
                    "episodes": len(self._red_episodes[suffix]),
                }
                for _, suffix in _SUITS
            },
        }


def evaluate_support_guide(riichi_support: Mapping[str, object]) -> dict[str, object]:
    """立直の形別supportの目安を判定する（B3・C-4）。

    HB0.2とHB0.3の対象卓は重ならないので、両方の`riichi_accepted_support`を足した
    値に適用する。HB0.2単独（10卓）では判定しない。kokushiと34牌ごとの値は報告だけ。
    """
    guide = SUPPORT_GUIDE
    classes = riichi_support["wait_classes"]
    shapes = riichi_support["shapes"]
    assert isinstance(classes, Mapping) and isinstance(shapes, Mapping)
    class_met = {
        name: classes[name]["episodes"] >= guide["wait_class_episodes"]
        and classes[name]["uuids"] >= guide["wait_class_uuids"]
        for name in WAIT_CLASSES
    }
    shape_met = {
        name: shapes[name]["episodes"] >= guide["shape_episodes"]
        and shapes[name]["uuids"] >= guide["shape_uuids"]
        for name in GUIDED_SHAPES
    }
    total_met = (
        riichi_support["positive_episodes"] >= guide["riichi_positive_episodes"]
        and riichi_support["positive_uuids"] >= guide["riichi_positive_uuids"]
    )
    return {
        "total": total_met,
        "wait_classes": class_met,
        "shapes": shape_met,
        "all_met": total_met and all(class_met.values()) and all(shape_met.values()),
    }


__all__ = [
    "CATEGORIES",
    "GUIDED_SHAPES",
    "SHAPES",
    "SUPPORT_GUIDE",
    "WAIT_CLASSES",
    "Hb0Aggregate",
    "check_game",
    "evaluate_support_guide",
    "physical_inventory_is_consistent",
    "target_category",
    "turn_bucket",
]
