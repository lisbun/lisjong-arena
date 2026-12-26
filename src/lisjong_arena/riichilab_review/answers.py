"""答え合わせ区画：他家の手牌、局の結果、最終結果（Issue #663）。

ここで作る値は対局後にだけ分かる。判断側の記録や評価の入力へ渡さない。
"""

from __future__ import annotations

from collections.abc import Sequence

from lisjong.policy_contract.tile import tile_sort_key

from lisjong_arena._decision_value_codec import _tile_to_value
from lisjong_arena.riichienv.adapter.tile_conversion import tile_from_mjai
from lisjong_arena.riichienv.round_result import wind_from_mjai_bakaze

from .errors import ReviewError
from .source import Subject

_SEATS = range(4)


def _tile(pai: str) -> dict[str, object]:
    return _tile_to_value(tile_from_mjai(pai), "answer tile")


def _tiles(values: Sequence[str]) -> list[dict[str, object]]:
    return [_tile(value) for value in values]


def _hand(values: Sequence[str]) -> list[dict[str, object]]:
    ordered = sorted((tile_from_mjai(value) for value in values), key=tile_sort_key)
    return [_tile_to_value(tile, "answer tile") for tile in ordered]


def _remove(hand: list[str], tiles: Sequence[str]) -> None:
    for tile in tiles:
        if tile not in hand:
            raise ReviewError("牌譜から各席の手牌を復元できません")
        hand.remove(tile)


def _apply_to_hands(hands: list[list[str]], event: dict) -> None:
    kind = event["type"]
    if kind == "start_kyoku":
        hands[:] = [list(hand) for hand in event["tehais"]]
    elif kind == "tsumo":
        hands[event["actor"]].append(event["pai"])
    elif kind in ("dahai", "kakan"):
        _remove(hands[event["actor"]], [event["pai"]])
    elif kind in ("chi", "pon", "daiminkan", "ankan"):
        _remove(hands[event["actor"]], event["consumed"])


def other_hands_at(
    events: Sequence[dict], *, seat: int, prefix_indexes: Sequence[int]
) -> list[dict[str, object]]:
    """各判断の時点（``prefix_indexes``番目のeventの直後）の、他家3席の手牌。"""
    wanted = set(prefix_indexes)
    snapshots: dict[int, list[dict[str, object]]] = {}
    hands: list[list[str]] = [[] for _ in _SEATS]
    for index, event in enumerate(events):
        _apply_to_hands(hands, event)
        if index in wanted:
            snapshots[index] = [
                {"concealed_tiles": _hand(hands[other]), "seat": other}
                for other in _SEATS
                if other != seat
            ]
    return [
        {"decision_index": index, "other_hands": snapshots[prefix]}
        for index, prefix in enumerate(prefix_indexes)
    ]


def _deltas(event: dict) -> list[int] | None:
    return event.get("deltas", event.get("delta"))


def _win(event: dict) -> dict[str, object]:
    winner, target = event["actor"], event["target"]
    return {
        "deltas": _deltas(event),
        "from_seat": None if target == winner else target,
        "ura_dora_indicators": _tiles(
            event.get("ura_markers", event.get("uradora_markers", []))
        ),
        "winner": winner,
        "winning_tile": _tile(event["pai"]) if "pai" in event else None,
    }


def _subject_result(wins: list[dict[str, object]], seat: int) -> str:
    if not wins:
        return "draw"
    for win in wins:
        if win["winner"] == seat:
            return "tsumo_win" if win["from_seat"] is None else "ron_win"
    if any(win["from_seat"] == seat for win in wins):
        return "deal_in"
    if all(win["from_seat"] is None for win in wins):
        return "opponent_tsumo"
    return "opponent_ron"


def _final_scores(events: Sequence[dict]) -> list[int] | None:
    scores = events[-1].get("scores")
    if scores is None:
        return None
    if (
        type(scores) is not list
        or len(scores) != len(_SEATS)
        or any(type(score) is not int for score in scores)
    ):
        raise ReviewError("end_gameの最終点を読めません")
    return scores


def round_answers(events: Sequence[dict], *, seat: int) -> list[dict[str, object]]:
    """局ごとの結果。局の終了点は、次局の開始点か``end_game``の最終点を使う。"""
    starts = [i for i, event in enumerate(events) if event["type"] == "start_kyoku"]
    rounds = []
    for index, start in enumerate(starts):
        last = index + 1 == len(starts)
        segment = events[start : len(events) if last else starts[index + 1]]
        opening = segment[0]
        wins = [_win(event) for event in segment if event["type"] == "hora"]
        draws = [event for event in segment if event["type"] == "ryukyoku"]
        if bool(wins) == bool(draws) or len(draws) > 1:
            raise ReviewError("局の結果が和了か流局の一方に決まりません")
        end_scores = (
            _final_scores(events) if last else events[starts[index + 1]]["scores"]
        )
        rounds.append(
            {
                "dealer_seat": opening["oya"],
                "draw": {
                    "deltas": _deltas(draws[0]),
                    "reason": draws[0].get("reason"),
                }
                if draws
                else None,
                "end_scores": end_scores,
                "end_scores_source": None
                if end_scores is None
                else "end_game"
                if last
                else "next_round_start",
                "hand_number": opening["kyoku"],
                "honba": opening["honba"],
                "riichi_sticks": opening.get("kyotaku", opening.get("kyoutaku")),
                "round_index": index,
                "round_wind": wind_from_mjai_bakaze(opening["bakaze"]).value,
                "start_scores": opening["scores"],
                "subject_result": _subject_result(wins, seat),
                "subject_score_delta": None
                if end_scores is None
                else end_scores[seat] - opening["scores"][seat],
                "wins": wins,
            }
        )
    return rounds


def final_answer(events: Sequence[dict], subject: Subject) -> dict[str, object]:
    """最終結果。順位は公開値を優先し、同点の順位規則は推測しない。"""
    scores = _final_scores(events)
    rank, source = subject.rank, None if subject.rank is None else "game_info"
    if rank is None and scores is not None:
        own = scores[subject.seat]
        if scores.count(own) == 1:
            rank, source = 1 + sum(score > own for score in scores), "log_scores"
    return {
        "published_score": subject.score,
        "scores": scores,
        "subject_rank": rank,
        "subject_rank_source": source,
    }


__all__ = ["final_answer", "other_hands_at", "round_answers"]
