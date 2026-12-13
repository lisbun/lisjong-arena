"""Learning #22計画v1の指標・対応差・分類・推奨（Arena #637）。保存記録だけから導く。

主要指標（分母は全開始。未到達・非発動を含む）:

```text
R10  第1〜10自摸のどれかで立直又はツモが合法になった（0/1）。配牌時点0は含めない
I    親のツモ和了のwinner_points（本場・供託なし）、未和了は0
```

対応差はC2−EとC2−C0。開始を1 blockとして ``paired_evaluation`` の平均・SD（n−1）・SE・
両側95%正規近似CIを使う（SD = 0ならCIは[平均, 平均]）。分類と推奨は計画v1の表の
優先順で、不等号は厳密（等号は次の規則へ落ちる）。Learningのanalysisは件数を合計する
だけで、意味を再定義しない。
"""

from lisjong_arena.paired_evaluation import (
    paired_deltas_from_block_means,
    summarize_paired_deltas,
)

ARMS = ("C2", "C0", "E")
PAIRS = (("C2", "E"), ("C2", "C0"))
SPEED_MARGIN = 0.03
VALUE_MARGIN = 250
RIICHI_STICK = 1000
CURVE_DRAWS = 18
R10_DRAWS = 10
SHANTEN_STRATA = ("0", "1", "2", "3", "4", "5+")
CURVES = ("tenpai_discard", "riichi_legal", "declared", "won", "tenpai_after_discard")

RECOMMENDATIONS = (
    "c2_value_without_speed_loss",
    "c2_matches_reference",
    "c2_comparable_without_semantic_gain",
    "c2_small_value_deficit",
    "c2_below_reference",
    "inconclusive",
)


class MetricsError(ValueError):
    """記録から指標を導けない（形・件数・腕の対応の不一致）。"""


# ---------------------------------------------------------------------------
# per arm-start values
# ---------------------------------------------------------------------------


def r10(record: dict) -> int:
    reached = [
        draw
        for draw in (record["first_riichi_legal"], record["first_tsumo_legal"])
        if draw is not None
    ]
    return int(bool(reached) and min(reached) <= R10_DRAWS)


def income(record: dict) -> int:
    return 0 if record["win"] is None else record["win"]["points"]


def net_income(record: dict) -> int:
    lost_stick = record["accepted"] and record["win"] is None
    return income(record) - RIICHI_STICK * lost_stick


def _curve_draw(record: dict, curve: str) -> int | None:
    if curve == "declared":
        declaration = record["declaration"]
        return None if declaration is None else declaration["draw"]
    if curve == "won":
        return None if record["win"] is None else record["win"]["draw"]
    return record["first_" + curve]


# ---------------------------------------------------------------------------
# classification
# ---------------------------------------------------------------------------


def value_class(lower: float, upper: float) -> str:
    if lower > 0:
        return "value_superior"
    if lower > -VALUE_MARGIN and upper >= 0:
        return "value_noninferior"
    if lower > -VALUE_MARGIN and upper < 0:
        return "value_deficit_within_margin"
    if upper < -VALUE_MARGIN:
        return "value_deficit_beyond_margin"
    return "value_inconclusive"


def speed_class(lower: float, upper: float) -> str:
    if lower > -SPEED_MARGIN:
        return "speed_noninferior"
    if upper < -SPEED_MARGIN:
        return "speed_deficit_beyond_margin"
    return "speed_inconclusive"


def semantic_class(income_ci: tuple, speed_ci: tuple) -> str:
    if income_ci[0] > 0 and speed_ci[0] > -SPEED_MARGIN:
        return "semantic_gain"
    if income_ci[1] < 0 or speed_ci[1] < -SPEED_MARGIN:
        return "semantic_loss"
    return "semantic_inconclusive"


def recommendation(value: str, speed: str, semantic: str) -> str:
    """計画v1の推奨表（上から最初に当てはまるもの）。"""
    noninferior_speed = speed == "speed_noninferior"
    if value == "value_superior" and noninferior_speed:
        return "c2_value_without_speed_loss"
    if value == "value_noninferior" and noninferior_speed:
        if semantic == "semantic_gain":
            return "c2_matches_reference"
        return "c2_comparable_without_semantic_gain"
    if value == "value_deficit_within_margin" and noninferior_speed:
        return "c2_small_value_deficit"
    if value == "value_deficit_beyond_margin" or speed == "speed_deficit_beyond_margin":
        return "c2_below_reference"
    return "inconclusive"


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------


def _rate(numerator: int, denominator: int) -> float | None:
    return None if denominator == 0 else numerator / denominator


def _paired(starts: list[dict], left: str, right: str, value) -> dict:
    blocks = {
        arm: tuple(
            (start["index"], float(value(start["arms"][arm]))) for start in starts
        )
        for arm in (left, right)
    }
    summary = summarize_paired_deltas(
        paired_deltas_from_block_means(blocks[left], blocks[right])
    )
    return summary.to_document()


def _arm_metrics(starts: list[dict], arm: str) -> dict:
    records = [start["arms"][arm] for start in starts]
    count = len(records)
    wins = [r["win"] for r in records if r["win"] is not None]
    declarations = [r["declaration"] for r in records if r["declaration"] is not None]
    curves = {}
    for curve in CURVES:
        draws = [_curve_draw(r, curve) for r in records]
        curves[curve] = [
            sum(1 for d in draws if d is not None and d <= k)
            for k in range(1, CURVE_DRAWS + 1)
        ]
    strata = {}
    for name in SHANTEN_STRATA:
        members = [
            (start, start["arms"][arm])
            for start in starts
            if _stratum(start["dealt_shanten"]) == name
        ]
        strata[name] = {
            "income_total": sum(income(r) for _, r in members),
            "r10_count": sum(r10(r) for _, r in members),
            "starts": len(members),
        }
    return {
        "accepted": sum(r["accepted"] for r in records),
        "curves": curves,
        "declaration": {
            "count": len(declarations),
            "multi_kind_count": sum(len(d["wait_kinds"]) >= 2 for d in declarations),
            "multi_kind_rate": _rate(
                sum(len(d["wait_kinds"]) >= 2 for d in declarations), len(declarations)
            ),
            "unseen_mean": _rate(
                sum(d["unseen"] for d in declarations), len(declarations)
            ),
        },
        "decisions": sum(r["decisions"] for r in records),
        "income_mean": sum(income(r) for r in records) / count,
        "incidental": {
            "double_riichi": sum(w["double_riichi"] for w in wins),
            "ippatsu": sum(w["ippatsu"] for w in wins),
            "tenhou": sum(w["tenhou"] for w in wins),
            "ura_wins": sum(w["ura"] > 0 for w in wins),
        },
        "net_income_mean": sum(net_income(r) for r in records) / count,
        "r10_count": sum(r10(r) for r in records),
        "r10_rate": sum(r10(r) for r in records) / count,
        "riichi_legal_tsumo_chosen": sum(
            r["riichi_legal_tsumo_chosen"] for r in records
        ),
        "strata": strata,
        "win_count": len(wins),
        "win_points_mean": _rate(sum(w["points"] for w in wins), len(wins)),
        "win_rate": len(wins) / count,
    }


def _stratum(shanten: int) -> str:
    return str(shanten) if shanten < 5 else "5+"


def _divergence(starts: list[dict], left: str, right: str) -> dict:
    histogram: dict[str, int] = {}
    for start in starts:
        a = start["arms"][left]["actions"]
        b = start["arms"][right]["actions"]
        if a == b:
            continue
        first = next(
            (i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b))
        )
        key = str(first + 1)
        histogram[key] = histogram.get(key, 0) + 1
    return {
        "first_decision": dict(sorted(histogram.items(), key=lambda kv: int(kv[0]))),
        "starts": sum(histogram.values()),
    }


def _learning_totals(analyses: list[dict], arm: str) -> dict:
    totals = {"decisions": 0, "g_decisions": 0, "reentries": 0}
    stages: dict[str, int] = {}
    reasons: dict[str, int] = {}
    for analysis in analyses:
        document = analysis[arm]
        for key in totals:
            totals[key] += document[key]
        for key, value in document["stages"].items():
            stages[key] = stages.get(key, 0) + value
        for key, value in document["reasons"].items():
            reasons[key] = reasons.get(key, 0) + value
    return {**totals, "reasons": reasons, "stages": stages}


def summarize(starts: list[dict], analyses: list[dict]) -> dict:
    """全開始の記録から計画v1の指標・対応差・分類・推奨を導く。"""
    if len(starts) < 2 or len(starts) != len(analyses):
        raise MetricsError("summaries need at least two starts with analyses")
    pairs = {}
    for left, right in PAIRS:
        name = f"{left}-{right}"
        speed = _paired(starts, left, right, r10)
        value = _paired(starts, left, right, income)
        discordant = [
            sum(
                r10(s["arms"][left]) == a and r10(s["arms"][right]) == b for s in starts
            )
            for a, b in ((1, 0), (0, 1))
        ]
        pairs[name] = {
            "income": value,
            "net_income": _paired(starts, left, right, net_income),
            "r10": speed,
            "r10_discordant": {"left_only": discordant[0], "right_only": discordant[1]},
            "divergence": _divergence(starts, left, right),
        }
    reference = pairs["C2-E"]
    value = value_class(
        reference["income"]["interval_lower"], reference["income"]["interval_upper"]
    )
    speed = speed_class(
        reference["r10"]["interval_lower"], reference["r10"]["interval_upper"]
    )
    semantic_pair = pairs["C2-C0"]
    semantic = semantic_class(
        (
            semantic_pair["income"]["interval_lower"],
            semantic_pair["income"]["interval_upper"],
        ),
        (
            semantic_pair["r10"]["interval_lower"],
            semantic_pair["r10"]["interval_upper"],
        ),
    )
    return {
        "arms": {arm: _arm_metrics(starts, arm) for arm in ARMS},
        "classification": {
            "recommendation": recommendation(value, speed, semantic),
            "semantic": semantic,
            "speed": speed,
            "speed_slower_within_margin": speed == "speed_noninferior"
            and reference["r10"]["interval_upper"] < 0,
            "value": value,
        },
        "dealt": {
            "engine_tenpai": sum(start["dealt_engine_tenpai"] for start in starts),
            "shanten_strata": {
                name: sum(_stratum(s["dealt_shanten"]) == name for s in starts)
                for name in SHANTEN_STRATA
            },
        },
        "learning": {arm: _learning_totals(analyses, arm) for arm in ARMS},
        "margins": {"income_points": VALUE_MARGIN, "r10_rate": SPEED_MARGIN},
        "pairs": pairs,
        "starts": len(starts),
    }


__all__ = [
    "ARMS",
    "CURVES",
    "PAIRS",
    "RECOMMENDATIONS",
    "SPEED_MARGIN",
    "VALUE_MARGIN",
    "MetricsError",
    "income",
    "net_income",
    "r10",
    "recommendation",
    "semantic_class",
    "speed_class",
    "summarize",
    "value_class",
]
