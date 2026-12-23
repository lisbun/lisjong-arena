"""段階Aの強さの判定（lisbun/lisjong-project#155 T1 §6）。

```text
D(block) = 6半荘を通した1席あたりの最終点の差（教師 - Stable、ウマ・オカ込み、1,000点 = 1 pt）
区間     = 平均D ± t × SD / √K      K = 40、SDは自由度K-1、tは自由度39のt分布の97.5%点

上から順に当てはめる
  NO-GO         区間の上限が最小効果（3 pt）より小さい
  GO            区間の下限が0より大きい
  INCONCLUSIVE  それ以外
```

- 標本はブロックだけ。半荘や局を、独立した標本とは数えない。
- Kと最小効果は計画で固定した値で、callerは変えられない。結果を見てブロックを足すこともしない。
- GOは「教師のほうが強い」までを示す。最小効果以上の差があることは示さない。
"""

import math
from collections.abc import Sequence

from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    INTERNAL_UNITS_PER_POINT,
    SEAT_RESULTS_PER_ROLE_PER_BLOCK,
)

BLOCKS = 40
MINIMUM_EFFECT = 3
T_QUANTILE = 2.0226909200368
"""自由度39（= BLOCKS - 1）のt分布の97.5%点。"""

NO_GO = "NO-GO"
GO = "GO"
INCONCLUSIVE = "INCONCLUSIVE"

_DIVISOR = SEAT_RESULTS_PER_ROLE_PER_BLOCK * INTERNAL_UNITS_PER_POINT


def judge(differences_internal: Sequence[int]) -> dict[str, object]:
    """ブロックごとの ``S_A - S_B``（内部単位の整数）から、区間と判定を作る。"""
    values = list(differences_internal)
    if len(values) != BLOCKS or any(type(value) is not int for value in values):
        raise ValueError(f"the verdict needs exactly {BLOCKS} integer differences")
    points = [value / _DIVISOR for value in values]
    mean = math.fsum(points) / BLOCKS
    variance = math.fsum((x - mean) ** 2 for x in points) / (BLOCKS - 1)
    half = T_QUANTILE * math.sqrt(variance / BLOCKS)
    lower, upper = mean - half, mean + half
    if upper < MINIMUM_EFFECT:
        label = NO_GO
    elif lower > 0:
        label = GO
    else:
        label = INCONCLUSIVE
    return {
        "blocks": BLOCKS,
        "label": label,
        "lower": lower,
        "mean_d": mean,
        "minimum_effect": MINIMUM_EFFECT,
        "sd": math.sqrt(variance),
        "t_quantile": T_QUANTILE,
        "upper": upper,
    }


__all__ = [
    "BLOCKS",
    "GO",
    "INCONCLUSIVE",
    "MINIMUM_EFFECT",
    "NO_GO",
    "T_QUANTILE",
    "judge",
]
