"""Learning #29 計画v1.1の対応差・判定・選択表（#642）。保存記録だけから導く。

R10・I・純収入と腕ごとの補助集計は#637の定義（``learning_one_player_development.metrics``）の
まま。開始を1 blockとする対応差は6組すべてに平均・SD（n−1）・SE・両側95%区間を出す。

```text
判定する比較  M2−M0（主）、M2−HS（固定四人親のG内打牌）
判定の区間    両側97.5%（片側0.0125 = 0.05 / 4経路、Bonferroni）。95%は併記だけ
順1  価値経路 LI > 0 かつ LR > −0.03、または 速度経路 LR > 0 かつ LI > −250
順2  UI < −250 または UR < −0.03
順3  LI > −250 かつ LR > −0.03（同等の証明ではない）
順4  その他
```

不等号は厳密で、等号は条件を満たさない。補正の対象は4つの肯定経路だけで、劣後や逆転まで
同時に保証しない。M2−Eは#637の収入・速度の分類と推奨の分岐を95%区間で併記するだけで、
#637の判定（C2−C0を含む）を再評価しない。残りの3組は区間だけの記述。
"""

from lisjong_arena.learning_one_player_development import metrics as shared
from lisjong_arena.learning_one_player_development.metrics import (
    SHANTEN_STRATA,
    SPEED_MARGIN,
    VALUE_MARGIN,
    MetricsError,
    income,
    net_income,
    r10,
    speed_class,
    value_class,
)

from .binding import ARMS

PAIRS = (
    ("M2", "M0"),
    ("M2", "HS"),
    ("M2", "E"),
    ("M0", "HS"),
    ("M0", "E"),
    ("HS", "E"),
)
JUDGED = {
    "M2-M0": ("m2_gain", "m2_worse"),
    "M2-HS": ("exceeds_parent", "below_parent"),
}
"""判定する比較と、順1・順2の分類名。"""
FAMILY_ALPHA = 0.05
POSITIVE_PATHS = 4
JUDGED_Z = 2.241402727604945
"""標準正規の 1 − FAMILY_ALPHA / POSITIVE_PATHS 分位点（両側97.5%）。固定値で持つ。"""
NO_GAIN = "no_demonstrated_gain"
INCONCLUSIVE = "inconclusive"

SELECTIONS = (
    "select_m2",
    "select_m2_without_claim_over_m0",
    "user_decision_m0_reversal",
    "not_selected_below_parent",
    "not_confirmed_m2_research_candidate",
    "not_confirmed",
)


def judged_interval(summary: dict) -> tuple[float, float]:
    """95%と同じ平均・SEから、判定に使う両側97.5%区間を作る。"""
    half = JUDGED_Z * summary["standard_error"]
    return summary["mean_delta"] - half, summary["mean_delta"] + half


def positive_paths(value: tuple, speed: tuple) -> dict[str, bool]:
    """順1の2経路。``value`` は収入（点）、``speed`` はR10（割合）の (下限, 上限)。"""
    return {
        "speed": speed[0] > 0 and value[0] > -VALUE_MARGIN,
        "value": value[0] > 0 and speed[0] > -SPEED_MARGIN,
    }


def classify(name: str, value: tuple, speed: tuple) -> str:
    """計画v1.1 §1の4分類（上から最初に当てはまるもの）。"""
    better, worse = JUDGED[name]
    if any(positive_paths(value, speed).values()):
        return better
    if value[1] < -VALUE_MARGIN or speed[1] < -SPEED_MARGIN:
        return worse
    if value[0] > -VALUE_MARGIN and speed[0] > -SPEED_MARGIN:
        return NO_GAIN
    return INCONCLUSIVE


def is_reversal(classification: str, value: tuple, speed: tuple) -> bool:
    """逆転：M2−M0が ``m2_gain`` でなく、収入かR10の上限が0未満。"""
    return classification != "m2_gain" and (value[1] < 0 or speed[1] < 0)


def selection(parent: str, m0: str, reversal: bool) -> str:
    """計画v1.1 §2の能力モデルの選択表。四人評価・Stable採用の判断ではない。"""
    if (
        parent not in (*JUDGED["M2-HS"], NO_GAIN, INCONCLUSIVE)
        or m0 not in (*JUDGED["M2-M0"], NO_GAIN, INCONCLUSIVE)
        or (reversal and m0 == "m2_gain")
        or (m0 == "m2_worse" and not reversal)
    ):
        raise MetricsError("the classifications cannot occur together")
    if parent == "exceeds_parent":
        if reversal:
            return "user_decision_m0_reversal"
        if m0 == "m2_gain":
            return "select_m2"
        return "select_m2_without_claim_over_m0"
    if parent == "below_parent":
        return "not_selected_below_parent"
    if m0 == "m2_gain":
        return "not_confirmed_m2_research_candidate"
    return "not_confirmed"


def reference_branch(value: str, speed: str) -> str:
    """#637の推奨表のうち、C2−C0に依存しない部分をM2−Eに当てた記述。"""
    if speed == "speed_noninferior":
        if value == "value_superior":
            return "value_without_speed_loss"
        if value == "value_noninferior":
            return "comparable_to_reference"
        if value == "value_deficit_within_margin":
            return "small_value_deficit"
    if value == "value_deficit_beyond_margin" or speed == "speed_deficit_beyond_margin":
        return "below_reference"
    return INCONCLUSIVE


def _pair(starts: list[dict], left: str, right: str) -> dict:
    discordant = [
        sum(r10(s["arms"][left]) == a and r10(s["arms"][right]) == b for s in starts)
        for a, b in ((1, 0), (0, 1))
    ]
    return {
        "divergence": shared._divergence(starts, left, right),
        "income": shared._paired(starts, left, right, income),
        "net_income": shared._paired(starts, left, right, net_income),
        "r10": shared._paired(starts, left, right, r10),
        "r10_discordant": {"left_only": discordant[0], "right_only": discordant[1]},
    }


def _judgement(name: str, pair: dict) -> dict:
    value, speed = judged_interval(pair["income"]), judged_interval(pair["r10"])
    return {
        "classification": classify(name, value, speed),
        "income_interval": list(value),
        "positive_paths": positive_paths(value, speed),
        "r10_interval": list(speed),
    }


def summarize(starts: list[dict], analyses: list[dict]) -> dict:
    """全開始の記録から6組の対応差、2つの判定、選択表、記述的な参照を導く。"""
    if len(starts) < 2 or len(starts) != len(analyses):
        raise MetricsError("summaries need at least two starts with analyses")
    pairs = {f"{a}-{b}": _pair(starts, a, b) for a, b in PAIRS}
    judged = {name: _judgement(name, pairs[name]) for name in JUDGED}
    main = judged["M2-M0"]
    reversal = is_reversal(
        main["classification"],
        tuple(main["income_interval"]),
        tuple(main["r10_interval"]),
    )
    reference = pairs["M2-E"]
    value = value_class(
        reference["income"]["interval_lower"], reference["income"]["interval_upper"]
    )
    speed = speed_class(
        reference["r10"]["interval_lower"], reference["r10"]["interval_upper"]
    )
    return {
        "arms": {arm: shared._arm_metrics(starts, arm) for arm in ARMS},
        "dealt": {
            "engine_tenpai": sum(start["dealt_engine_tenpai"] for start in starts),
            "shanten_strata": {
                name: sum(shared._stratum(s["dealt_shanten"]) == name for s in starts)
                for name in SHANTEN_STRATA
            },
        },
        "judgement": {
            "comparisons": judged,
            "m0_reversal": reversal,
            "selection": selection(
                judged["M2-HS"]["classification"], main["classification"], reversal
            ),
        },
        "learning": {arm: shared._learning_totals(analyses, arm) for arm in ARMS},
        "pairs": pairs,
        "reference_637": {
            "branch": reference_branch(value, speed),
            "pair": "M2-E",
            "speed": speed,
            "value": value,
        },
        "starts": len(starts),
    }


def rules_document() -> dict:
    """planに残す判定の規則（実行前に固定し、結果と一緒に照合する）。"""
    return {
        "family_alpha": FAMILY_ALPHA,
        "income_margin_points": VALUE_MARGIN,
        "judged_pairs": list(JUDGED),
        "judged_z": JUDGED_Z,
        "pairs": [f"{a}-{b}" for a, b in PAIRS],
        "positive_paths": POSITIVE_PATHS,
        "r10_margin_rate": SPEED_MARGIN,
    }


__all__ = [
    "INCONCLUSIVE",
    "JUDGED",
    "JUDGED_Z",
    "NO_GAIN",
    "PAIRS",
    "SELECTIONS",
    "MetricsError",
    "classify",
    "is_reversal",
    "judged_interval",
    "positive_paths",
    "reference_branch",
    "rules_document",
    "selection",
    "summarize",
]
