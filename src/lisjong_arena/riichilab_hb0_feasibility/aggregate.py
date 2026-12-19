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
- hidden行は、viewerから見た3他家（相対offset 1・2・3）の実際の席・自風に
  一致し、各channel（期待枚数・構造待ち・待ち形）のidentityがその行と同じ。
  構造待ちの有無は手牌サイズ（stable 13-equivalentか）と一致し、構造聴牌は
  maskから導出した値、副露数は公開snapshotの副露と一致する（R2）。
- 赤5は縮約前の実枚数（`concealed_red_five_counts`）を使い、同じ他家の中の
  重複も数える。構造待ちがunavailableの行も同じ検査を受ける（R2）。
- hidden行の手牌サイズ・既知位置の牌数が整合し、全席の物理inventory（4家の
  手牌・副露・鳴かれていない河・ドラ表示牌）が牌種ごとに4枚以下、赤5が色ごとに
  1枚以下である。これはproducerが作ったstateに対する独立な計算で、独立な二重
  replayではない。

出力は集計値だけで、UUID・行・手牌を含めない。supportの目安は経験的なもので、
精度・区間・検出力を保証しない（B3）。

層別（B3・C-3、R4）は、各区分値・状態（正例・負例・unavailable）ごとに行数・
episode数・UUID数を出す。episode＝(UUID, 局instance, target席)で、区分内に1行でも
あればその区分のepisodeとする（集合で数え、区分間で足さない）。区分は、
category×巡目、category、判断slice、観測席、target席（絶対・相対offset）、親子、
採用席とその他、target bot（採用botのidか`non_teacher`）、自分の立直、成立済みの
他家立直数、待ち牌区分（正例行のmulti-label）である。赤5は色ごとに保有・非保有の
行・episode・UUIDを数える。
"""

from collections import Counter
from collections.abc import Mapping

from lisjong.belief import TILE_TYPE_COUNT, red_five_index, tile_type_index
from lisjong.policy_contract.meld import MeldKind
from lisjong.policy_contract.riichi import RiichiState
from lisjong.policy_contract.seat import Seat
from lisjong.policy_contract.tile import TileCategory, TileType
from lisjong.policy_contract.wind import Wind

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
_STABLE_STRUCTURAL_SIZE = 13
_MELD_EQUIVALENT = 3
_WINDS_FROM_DEALER = (Wind.EAST, Wind.SOUTH, Wind.WEST, Wind.NORTH)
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
        red_counts = row.concealed_red_five_counts
        require(red_counts is not None, "red_five_counts_missing")
        assert red_counts is not None
        for suit, red in enumerate(red_counts):
            reds[suit] += red
    return all(count <= _MAX_COPIES for count in counts) and all(
        red <= _MAX_RED_PER_SUIT for red in reds
    )


def _five_index(category: TileCategory) -> int:
    return tile_type_index(TileType(category, 5))


def check_hidden_rows(
    snapshot: PlayerSafeDecisionSnapshot, hidden: HiddenStateTruth
) -> None:
    """hidden行のidentity・channel・値の整合を、公開snapshotから独立に照合する（R2）。

    producerの`HiddenStateTruth`契約（offsetの順序とviewer除外）より強く、
    実際の3他家の席・自風、channelごとのidentity、手牌サイズと構造待ちの有無、
    構造聴牌、副露数、赤5の実枚数と保有flagの対応を値として確かめる。
    """
    viewer = int(snapshot.viewer_seat)
    dealer = int(snapshot.dealer_seat)
    require(hidden.viewer_seat == snapshot.viewer_seat, "hidden_viewer_mismatch")
    require(len(hidden.rows) == OPPONENTS_PER_DECISION, "hidden_row_count_mismatch")
    seen = set()
    for offset, row in enumerate(hidden.rows, start=1):
        seat = (viewer + offset) % SEAT_COUNT
        identity = row.identity
        require(
            int(identity.seat) == seat
            and identity.viewer_relative_offset == offset
            and identity.wind is _WINDS_FROM_DEALER[(seat - dealer) % SEAT_COUNT],
            "hidden_row_identity_mismatch",
        )
        seen.add(seat)
        mechanisms = row.wait_mechanisms
        require(
            row.expected_counts.identity == identity
            and row.structural_wait.identity == identity
            and (mechanisms is None or mechanisms.identity == identity),
            "hidden_row_channel_identity_mismatch",
        )
        counts = row.expected_counts
        stable = (
            counts.concealed_size + _MELD_EQUIVALENT * row.meld_count
            == _STABLE_STRUCTURAL_SIZE
        )
        mask = row.structural_wait.mask
        require((mask is not None) == stable, "hidden_row_wait_availability_mismatch")
        require(
            (mask is None) == (mechanisms is None), "wait_mechanisms_presence_mismatch"
        )
        require(
            row.structural_tenpai == (None if mask is None else any(mask)),
            "hidden_row_tenpai_mismatch",
        )
        melds = snapshot.public.melds[seat]
        require(
            row.meld_count == len(melds)
            and row.open_meld_count
            == sum(meld.kind is not MeldKind.ANKAN for meld in melds),
            "hidden_row_meld_mismatch",
        )
        red_counts = row.concealed_red_five_counts
        require(
            red_counts is not None and len(red_counts) == len(_SUITS),
            "red_five_counts_missing",
        )
        assert red_counts is not None
        for suit, (category, _) in enumerate(_SUITS):
            red = red_counts[suit]
            require(type(red) is int and red >= 0, "red_five_counts_invalid")
            require(
                counts.red_five_present[suit] == (red > 0),
                "red_five_channel_mismatch",
            )
            require(
                red <= counts.counts[_five_index(category)],
                "red_five_count_exceeds_fives",
            )
    require(seen == set(range(SEAT_COUNT)) - {viewer}, "hidden_row_identity_mismatch")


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
        check_hidden_rows(snapshot, hidden)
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


_STATUSES = ("positive", "negative", "unavailable")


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
        self._dimension_rows: Counter[tuple[str, str, str]] = Counter()
        self._dimension_episodes: dict[
            tuple[str, str, str], set[tuple[str, int, int]]
        ] = {}
        self._category_episodes: dict[str, set[tuple[str, int, int]]] = {}
        self._riichi_zero_rows = 0
        self._riichi_groups: dict[str, set[tuple[str, int, int]]] = {}
        self._red_rows: Counter[tuple[str, str]] = Counter()
        self._red_episodes: dict[tuple[str, str], set[tuple[str, int, int]]] = {}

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
            teacher = int(target) in game.teacher_seats
            dimensions = [
                ("category_turn", f"{category}/{bucket}"),
                ("target_category", category),
                ("decision_slice", wanted.slice_name),
                ("observer_seat", observer),
                ("target_seat", str(int(target))),
                ("target_offset", str(row.identity.viewer_relative_offset)),
                (
                    "target_dealer",
                    "dealer" if target == snapshot.dealer_seat else "non_dealer",
                ),
                ("target_selected", "teacher_seat" if teacher else "other_seat"),
                (
                    "target_bot",
                    str(game.seat_bots[int(target)]) if teacher else "non_teacher",
                ),
                ("observer_riichi", snapshot.public.riichi_states[int(viewer)].value),
                ("accepted_riichi_opponents", str(accepted_opponents)),
            ]
            if mask is not None:
                classes = {
                    TILE_WAIT_CLASSES[i] for i, value in enumerate(mask) if value
                }
                dimensions.extend(("wait_class", name) for name in sorted(classes))
            for dimension, value in dimensions:
                key = (dimension, value, status)
                self._dimension_rows[key] += 1
                self._dimension_episodes.setdefault(key, set()).add(episode)
            self._category_episodes.setdefault(f"{category}|{status}", set()).add(
                episode
            )

            red_counts = row.concealed_red_five_counts
            assert red_counts is not None  # check_gameで確認済み
            for suit, (_, suffix) in enumerate(_SUITS):
                holding = "holding" if red_counts[suit] > 0 else "not_holding"
                self._red_rows[(suffix, holding)] += 1
                self._red_episodes.setdefault((suffix, holding), set()).add(episode)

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
        strata: dict[str, dict[str, dict[str, dict[str, int]]]] = {}
        for key, count in sorted(self._dimension_rows.items()):
            dimension, value, status = key
            strata.setdefault(dimension, {}).setdefault(value, {})[status] = {
                "rows": count,
                **_episode_counts(self._dimension_episodes[key]),
            }
        categories = {}
        for category in CATEGORIES:
            entry = {}
            for status in _STATUSES:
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
        by_observer_rows = {
            seat: self._decisions_by_observer[seat] * OPPONENTS_PER_DECISION
            for seat in observers
        }
        red_five = {}
        for _, suffix in _SUITS:
            red_five[suffix] = {
                holding: {
                    "rows": self._red_rows[(suffix, holding)],
                    **_episode_counts(self._red_episodes.get((suffix, holding), set())),
                }
                for holding in ("holding", "not_holding")
            }
        return {
            "denominators": {
                "games": self._games,
                "rounds": self._rounds,
                "decisions": decisions,
                "opponent_rows": rows,
                "decisions_by_observer_seat": {
                    seat: self._decisions_by_observer[seat] for seat in observers
                },
                "opponent_rows_by_observer_seat": by_observer_rows,
            },
            "validation_totals": {"rounds": self._rounds, "tsumo": self._tsumo},
            "start_game": {
                "game_mode_present": self._mode_present,
                "game_mode_absent": self._games - self._mode_present,
            },
            "decision_slices": dict(sorted(self._slices.items())),
            "surfaces": {
                "player_safe_snapshot": {
                    "all_decisions": decisions,
                    "exact_decisions": decisions,
                    "known_unsupported_decisions": 0,
                    "game_rejected_decisions": 0,
                    "unknown_decisions": 0,
                    "exact_decisions_by_observer_seat": {
                        seat: self._decisions_by_observer[seat] for seat in observers
                    },
                },
                "hidden_counts_red": {
                    "all_rows": rows,
                    "exact_rows": rows,
                    "exact_rows_by_observer_seat": by_observer_rows,
                },
                # 全Oに対する提供率 = exact_rows / all_rows。stable対象率 =
                # stable_rows / all_rows（構造待ちの有無はstableと一致することを照合済み）。
                "structural_wait": {
                    "all_rows": rows,
                    "stable_rows": exact_wait_rows,
                    "exact_rows": exact_wait_rows,
                    "positive_rows": self._wait_status["positive"],
                    "negative_rows": self._wait_status["negative"],
                    "unavailable_rows": unavailable,
                    "by_observer_seat": {
                        seat: {
                            "all_rows": by_observer_rows[seat],
                            **{
                                status: self._wait_status_by_observer[
                                    f"{seat}|{status}"
                                ]
                                for status in _STATUSES
                            },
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
            "strata": strata,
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
            "red_five": red_five,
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
    "check_hidden_rows",
    "evaluate_support_guide",
    "physical_inventory_is_consistent",
    "target_category",
    "turn_bucket",
]
