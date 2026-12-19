"""per-opponent exact structural-wait targetのbackend-neutralなvalue contract。

`training_labels`が`lisjong-engine` execution seamから読んだomniscient state
に対して使うのと同じ

```text
OpponentIdentity              相対offset + absolute seat + seat windのbinding
StructuralWaitUnavailableReason
OpponentStructuralWait
structural_wait_for_hand()    stable 13-equivalentだけをlabel化する境界
```

は、`lisjong` value（`Tile` / `PublicMeld`）だけに依存しており、どの
execution backendからprivileged stateを取得したかに依存しない。

`phase4_raw_corpus`と`stage_a0_tenpai_feasibility`が同じsemanticsを再実装
しないよう、engine非依存の部分だけをここへ置く。`training_labels`は引き続き
これらを再exportし、既存importは変わらない。Tenpai / wait semanticsそのものの
正本はArenaではなく
`lisjong.belief.exact_wait_ground_truth.exact_hand_belief_with_waits()`である。
"""

from dataclasses import dataclass
from enum import Enum

from lisjong.belief import SCALE, TILE_TYPE_COUNT, exact_hand_belief_with_waits
from lisjong.policy_contract import Seat, Wind

_STABLE_EQUIVALENT_TILE_COUNT = 13
_MELD_STRUCTURAL_EQUIVALENT_COUNT = 3


class StructuralWaitUnavailableReason(Enum):
    """structural-wait targetだけがgenerateできなかったknown unsupported state。

    expected-count targetやanchor eligibilityへは影響しない。
    """

    UNSTABLE_HAND_SIZE = "unstable_hand_size"
    """`len(concealed) + 3 * len(melds) != 13`のtransient / 14-equivalent state。

    exact wait builderがstable 13-equivalent handだけを受け付けるための、
    このtarget固有のavailability条件である。expected-count targetはこの条件を
    共有しない。
    """


@dataclass(frozen=True, slots=True)
class OpponentIdentity:
    """target opponent rowのlogical identity。

    tensor row indexだけをidentityの正本にしない。viewerからの相対offsetに
    加えてabsolute seatとseat windを明示的にbindingするため、dealer / viewer
    rotationが起きてもrow identityは対応するopponentへ正しく追従する。
    """

    seat: Seat
    wind: Wind
    viewer_relative_offset: int

    def __post_init__(self) -> None:
        if not isinstance(self.seat, Seat):
            raise TypeError("seat must be a lisjong Seat")
        if not isinstance(self.wind, Wind):
            raise TypeError("wind must be a lisjong Wind")
        if self.viewer_relative_offset not in (1, 2, 3):
            raise ValueError("viewer_relative_offset must be 1, 2 or 3")


@dataclass(frozen=True, slots=True)
class OpponentStructuralWait:
    """1 opponentのexact structural wait target、またはそのunavailable reason。

    `mask`は34 base tile kindのbinary multi-labelであり、`1`はその基本牌種を
    加えるとrealized handがstructurallyに完成することを表す。非聴牌の
    all-zero maskはvalid labelであり、`unavailable_reason`が設定された状態
    （maskが`None`）とは明確に区別する。
    """

    identity: OpponentIdentity
    mask: tuple[int, ...] | None
    unavailable_reason: StructuralWaitUnavailableReason | None

    def __post_init__(self) -> None:
        if not isinstance(self.identity, OpponentIdentity):
            raise TypeError("identity must be an OpponentIdentity")
        if (self.mask is None) == (self.unavailable_reason is None):
            raise ValueError("exactly one of mask / unavailable_reason must be set")
        if self.mask is not None:
            if len(self.mask) != TILE_TYPE_COUNT:
                raise ValueError(f"mask must contain exactly {TILE_TYPE_COUNT} values")
            for value in self.mask:
                if value not in (0, 1):
                    raise ValueError("mask values must be exactly 0 or 1")

    @property
    def is_available(self) -> bool:
        return self.mask is not None


def structural_wait_for_hand(
    identity: OpponentIdentity,
    concealed_tiles: tuple,
    own_melds: tuple,
) -> OpponentStructuralWait:
    """stable 13-equivalent handのときだけexact structural wait maskを作る。

    stable条件はこのtarget固有のavailability条件として先に判定し、known
    unsupported stateだけをreason codeにする。条件を満たしたあとの
    `exact_hand_belief_with_waits()`のfailureはunexpectedであり、
    `unavailable`へ丸めずそのまま伝播させる。
    """
    structural_size = len(concealed_tiles) + _MELD_STRUCTURAL_EQUIVALENT_COUNT * len(
        own_melds
    )
    if structural_size != _STABLE_EQUIVALENT_TILE_COUNT:
        return OpponentStructuralWait(
            identity=identity,
            mask=None,
            unavailable_reason=(StructuralWaitUnavailableReason.UNSTABLE_HAND_SIZE),
        )

    belief = exact_hand_belief_with_waits(concealed_tiles, own_melds)
    mask = []
    for index in range(TILE_TYPE_COUNT):
        raw = belief.wait_probability_raw[index]
        if raw not in (0, SCALE):
            raise ValueError(
                "exact structural wait ground truth must be binary 0 / SCALE"
            )
        mask.append(1 if raw == SCALE else 0)

    return OpponentStructuralWait(
        identity=identity,
        mask=tuple(mask),
        unavailable_reason=None,
    )


WAIT_MECHANISM_NAMES = (
    "tanki",
    "shanpon",
    "kanchan",
    "penchan",
    "ryanmen_low_side",
    "ryanmen_high_side",
    "kokushi",
)
"""`OpponentWaitMechanisms`のfield順。lisjong `HandBelief`のmechanism table順と同じ。"""

_MECHANISM_RAW_FIELDS = {
    "tanki": "tanki_wait_probability_raw",
    "shanpon": "shanpon_wait_probability_raw",
    "kanchan": "kanchan_wait_probability_raw",
    "penchan": "penchan_wait_probability_raw",
    "ryanmen_low_side": "ryanmen_low_side_probability_raw",
    "ryanmen_high_side": "ryanmen_high_side_probability_raw",
    "kokushi": "kokushi_wait_probability_raw",
}


@dataclass(frozen=True, slots=True)
class OpponentWaitMechanisms:
    """1 opponentのexact structural waitを、7つのwait mechanismへ分けたbinary table。

    lisjong-arena#647 HB0のopt-in診断専用である。意味はlisjong
    `exact_hand_belief_with_waits()`のmechanism tableをそのまま使い、Arenaでは
    再定義しない（七対子の待ちは`tanki`、国士の待ちは`kokushi`、両面は待ち牌の
    rankが元のtaatsuより低い側か高い側か）。multi-labelであり、同じ牌種が複数の
    mechanismで1になってよい。各tableは34 base tile kindの0 / 1で、7 tableの
    論理和は同じhandの`OpponentStructuralWait.mask`と一致する（作成側で検査する）。
    既存のstructural wait targetやschemaには含めない。
    """

    identity: OpponentIdentity
    tanki: tuple[int, ...]
    shanpon: tuple[int, ...]
    kanchan: tuple[int, ...]
    penchan: tuple[int, ...]
    ryanmen_low_side: tuple[int, ...]
    ryanmen_high_side: tuple[int, ...]
    kokushi: tuple[int, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, OpponentIdentity):
            raise TypeError("identity must be an OpponentIdentity")
        for name in WAIT_MECHANISM_NAMES:
            table = getattr(self, name)
            if type(table) is not tuple or len(table) != TILE_TYPE_COUNT:
                raise ValueError(
                    f"{name} must be a tuple of exactly {TILE_TYPE_COUNT} values"
                )
            for value in table:
                if type(value) is not int or value not in (0, 1):
                    raise ValueError(f"{name} values must be exactly 0 or 1")

    def union(self) -> tuple[int, ...]:
        """7 mechanismの論理和（34 base tile kind）。"""
        return tuple(
            1 if any(getattr(self, name)[index] for name in WAIT_MECHANISM_NAMES) else 0
            for index in range(TILE_TYPE_COUNT)
        )


def _binary_table(raw_table: object, name: str) -> tuple[int, ...]:
    """exact builderのraw table（0 / SCALE）を0 / 1へ変換する。それ以外は拒否する。"""
    if raw_table is None:
        raise ValueError(f"exact structural wait ground truth must provide {name}")
    values = tuple(raw_table)
    if len(values) != TILE_TYPE_COUNT:
        raise ValueError(f"{name} must contain exactly {TILE_TYPE_COUNT} values")
    for raw in values:
        if type(raw) is not int or raw not in (0, SCALE):
            raise ValueError(
                f"exact structural wait ground truth {name} must be binary 0 / SCALE"
            )
    return tuple(1 if raw == SCALE else 0 for raw in values)


def structural_wait_with_mechanisms_for_hand(
    identity: OpponentIdentity,
    concealed_tiles: tuple,
    own_melds: tuple,
) -> tuple[OpponentStructuralWait, OpponentWaitMechanisms | None]:
    """structural wait maskと7 mechanism tableを、builderの1回の呼び出しから作る。

    lisjong-arena#647 HB0のopt-in診断である。stable 13-equivalentでないhandは
    `structural_wait_for_hand()`と同じreason codeのunavailableで、mechanismは
    `None`にする。stableなhandでは、wait / mechanismのraw値がすべて0 / SCALEで
    あること、7 tableがそろっていること、7 tableの論理和がwait maskと一致する
    ことを検査し、満たさなければ`ValueError`をそのまま伝播させる。
    `structural_wait_for_hand()`の挙動は変えない。
    """
    structural_size = len(concealed_tiles) + _MELD_STRUCTURAL_EQUIVALENT_COUNT * len(
        own_melds
    )
    if structural_size != _STABLE_EQUIVALENT_TILE_COUNT:
        return (
            OpponentStructuralWait(
                identity=identity,
                mask=None,
                unavailable_reason=StructuralWaitUnavailableReason.UNSTABLE_HAND_SIZE,
            ),
            None,
        )

    belief = exact_hand_belief_with_waits(concealed_tiles, own_melds)
    mask = _binary_table(belief.wait_probability_raw, "wait_probability_raw")
    mechanisms = OpponentWaitMechanisms(
        identity=identity,
        **{
            name: _binary_table(getattr(belief, field), field)
            for name, field in _MECHANISM_RAW_FIELDS.items()
        },
    )
    if mechanisms.union() != mask:
        raise ValueError(
            "the union of the wait mechanism tables must equal the structural wait mask"
        )
    return (
        OpponentStructuralWait(identity=identity, mask=mask, unavailable_reason=None),
        mechanisms,
    )


__all__ = [
    "WAIT_MECHANISM_NAMES",
    "OpponentIdentity",
    "OpponentStructuralWait",
    "OpponentWaitMechanisms",
    "StructuralWaitUnavailableReason",
    "structural_wait_for_hand",
    "structural_wait_with_mechanisms_for_hand",
]
