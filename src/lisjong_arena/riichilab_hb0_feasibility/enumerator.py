"""replayとは独立にdecision keyを数える軽い構文追跡（lisjong-arena#647 C-2・B1・F1）。

player-safe projection・seat state・hidden truthを持たず、検証済みevent列の
event type・actor・九種九牌のreasonだけを見る。replayの出力（`DecisionAnchor`）と
key集合・decision種別・適用済みprefixを照合し、producer側の欠落・重複・取り違えを
検出するための独立な期待値である。

```text
未解決（pending）     作るevent      解消するevent（同じactor、これ以外はSTOP）
TURN                 tsumo          dahai / ankan / kakan / reach / hora（自摸）/ 九種九牌の流局
RIICHI_DISCARD       reach          dahai
POST_CALL_DISCARD    chi / pon      dahai
```

pending中に許すのは`dora` / `reach_accepted`だけである。pendingがない
`chi` / `pon` / `daiminkan` / `hora` / `none`は他家のtriggerへのresponseである。
responseは、開いているtrigger（直前の`dahai`・`kakan`・`ankan`。次の`tsumo`・
副露・局境界で閉じる）がある場合だけ受け付ける（R1）。

- responseのactorはtriggerのactorと異なる。
- `chi` / `pon` / `daiminkan`は`dahai`のtriggerにだけ応じ、`target`はtriggerのactor。
- responseの`hora`の`target`はtriggerのactor。TURNの`hora`の`target`は自分自身。

これは合法手集合の再実装ではなく、記録された判断contextの構文検査である（手牌・
役・点数・優先順位は見ない）。
`ryukyoku`の扱い（F1）:

- pendingがTURNで、reasonが九種九牌の表記 → TURNのdecision。
- pendingがTURN以外、またはTURNで九種九牌以外・不明のreason → STOP。
- pendingがない → decisionではない（ただし九種九牌の表記ならSTOP）。

それ以外の矛盾（actorの欠落・pendingのactor違い・局外のaction・未知のevent
type・未解決のままの局終了）もすべてSTOPにする。
"""

from dataclasses import dataclass

from lisjong_arena.riichilab_hb0_feasibility.guards import Hb0Stop, require

TURN = "turn"
RIICHI_DISCARD = "riichi_discard"
POST_CALL_DISCARD = "post_call_discard"
CALL_RESPONSE = "call_response"

_KYUSHU_REASONS = frozenset({"kyushukyuhai", "kyuushukyuuhai", "yao9"})
_RESPONSE_TYPES = frozenset({"chi", "pon", "daiminkan", "hora", "none"})
_CALL_TYPES = frozenset({"chi", "pon", "daiminkan"})
_TRIGGER_TYPES = frozenset({"dahai", "kakan", "ankan"})
# pending種別ごとに、同じactorが解消に使えるaction（R1）。
_PENDING_ACTIONS = {
    TURN: frozenset({"dahai", "ankan", "kakan", "reach", "hora"}),
    RIICHI_DISCARD: frozenset({"dahai"}),
    POST_CALL_DISCARD: frozenset({"dahai"}),
}
_ACTION_TYPES = frozenset(
    {"dahai", "chi", "pon", "daiminkan", "ankan", "kakan", "reach", "hora", "none"}
)
_DEFERRED_TYPES = frozenset({"hora", "none"})
_INTERLEAVABLE_TYPES = frozenset({"dora", "reach_accepted"})
_LIFECYCLE_TYPES = frozenset({"start_game", "end_game"})


@dataclass(frozen=True, slots=True)
class EnumeratedDecision:
    """1件のdecision。keyは (round_ordinal, record_index, actor)。"""

    round_ordinal: int
    record_index: int
    actor: int
    kind: str
    action: str
    applied_prefix_length: int
    observer_prior_discards: int
    observer_riichi_accepted: bool

    @property
    def key(self) -> tuple[int, int, int]:
        return (self.round_ordinal, self.record_index, self.actor)

    @property
    def slice_name(self) -> str:
        """打牌直前などの利用場面の区分（B1）。強制手かどうかは主張しない。"""
        if self.kind == TURN and self.action == "dahai":
            if self.observer_riichi_accepted:
                return "turn_discard_after_riichi"
            return "turn_discard"
        if self.kind in (RIICHI_DISCARD, POST_CALL_DISCARD) and self.action == "dahai":
            return self.kind
        return f"{self.kind}_{self.action}"


@dataclass(frozen=True, slots=True)
class Enumeration:
    rounds: int
    tsumo_count: int
    decisions: tuple[EnumeratedDecision, ...]


def _actor(event: dict[str, object]) -> int | None:
    if "actor" not in event:
        return None
    actor = event["actor"]
    require(type(actor) is int and 0 <= actor <= 3, "enumerator_invalid_actor")
    assert type(actor) is int
    return actor


def _target(event: dict[str, object]) -> int:
    target = event.get("target")
    require(type(target) is int and 0 <= target <= 3, "enumerator_target_invalid")
    assert type(target) is int
    return target


def _is_kyushu(event: dict[str, object]) -> bool:
    reason = event.get("reason")
    if type(reason) is not str:
        return False
    return reason.replace("_", "").replace("-", "").lower() in _KYUSHU_REASONS


def enumerate_decisions(events: tuple[dict[str, object], ...]) -> Enumeration:
    """検証済みevent列から、decision keyと期待される適用済みprefixを数える。"""
    rounds = 0
    tsumo_count = 0
    in_round = False
    pending: tuple[str, int] | None = None
    trigger: tuple[str, int] | None = None
    batch_start: int | None = None
    discards = [0, 0, 0, 0]
    accepted = [False, False, False, False]
    decisions: list[EnumeratedDecision] = []

    def record(index: int, actor: int, kind: str, action: str, prefix: int) -> None:
        require(in_round, "enumerator_action_outside_round")
        decisions.append(
            EnumeratedDecision(
                round_ordinal=rounds - 1,
                record_index=index,
                actor=actor,
                kind=kind,
                action=action,
                applied_prefix_length=prefix,
                observer_prior_discards=discards[actor],
                observer_riichi_accepted=accepted[actor],
            )
        )

    for index, event in enumerate(events):
        kind = event["type"]
        # 同じtriggerへの連続するhora / noneは適用が遅延するため、batch内の
        # decisionとその直後のdecisionはbatch先頭の位置をprefixとして共有する。
        if kind in _DEFERRED_TYPES and batch_start is None:
            batch_start = index
        prefix = index if batch_start is None else batch_start
        actor = _actor(event)

        if kind == "start_kyoku":
            require(pending is None and not in_round, "enumerator_round_out_of_order")
            rounds += 1
            in_round = True
            trigger = None
            discards = [0, 0, 0, 0]
            accepted = [False, False, False, False]
        elif kind == "end_kyoku":
            require(pending is None and in_round, "enumerator_round_out_of_order")
            in_round = False
            trigger = None
        elif kind in _LIFECYCLE_TYPES:
            require(pending is None and not in_round, "enumerator_round_out_of_order")
        elif kind == "tsumo":
            require(in_round and actor is not None, "enumerator_tsumo_invalid")
            require(pending is None, "enumerator_pending_unresolved")
            assert actor is not None
            tsumo_count += 1
            pending = (TURN, actor)
            trigger = None
        elif kind in _INTERLEAVABLE_TYPES:
            require(in_round, "enumerator_action_outside_round")
            if kind == "reach_accepted":
                require(actor is not None, "enumerator_action_without_actor")
                assert actor is not None
                accepted[actor] = True
        elif kind == "ryukyoku":
            require(in_round, "enumerator_action_outside_round")
            kyushu = _is_kyushu(event)
            if pending is None:
                require(not kyushu, "enumerator_kyushu_without_turn")
            else:
                pending_kind, pending_actor = pending
                require(
                    actor is None or actor == pending_actor,
                    "enumerator_pending_actor_mismatch",
                )
                require(pending_kind == TURN, "enumerator_ryukyoku_with_non_turn")
                require(kyushu, "enumerator_ryukyoku_reason_not_kyushu")
                record(index, pending_actor, TURN, "ryukyoku", prefix)
                pending = None
        elif kind in _ACTION_TYPES:
            require(actor is not None, "enumerator_action_without_actor")
            assert actor is not None
            if pending is not None:
                pending_kind, pending_actor = pending
                require(actor == pending_actor, "enumerator_pending_actor_mismatch")
                require(
                    kind in _PENDING_ACTIONS[pending_kind],
                    "enumerator_action_not_allowed_for_pending",
                )
                if kind == "hora":
                    require(_target(event) == actor, "enumerator_hora_target_mismatch")
                decision_kind = pending_kind
            elif kind in _RESPONSE_TYPES:
                require(trigger is not None, "enumerator_response_without_trigger")
                assert trigger is not None
                trigger_kind, trigger_actor = trigger
                require(actor != trigger_actor, "enumerator_response_by_trigger_actor")
                if kind in _CALL_TYPES:
                    require(trigger_kind == "dahai", "enumerator_call_without_discard")
                if kind in _CALL_TYPES or kind == "hora":
                    require(
                        _target(event) == trigger_actor,
                        "enumerator_response_target_mismatch",
                    )
                decision_kind = CALL_RESPONSE
            else:
                raise Hb0Stop("enumerator_action_without_context")
            record(index, actor, decision_kind, kind, prefix)
            pending = None
            if kind in _TRIGGER_TYPES:
                trigger = (kind, actor)
            elif kind in _CALL_TYPES:
                trigger = None
            if kind == "dahai":
                discards[actor] += 1
            elif kind == "reach":
                pending = (RIICHI_DISCARD, actor)
            elif kind in ("chi", "pon"):
                pending = (POST_CALL_DISCARD, actor)
        else:
            raise Hb0Stop("enumerator_unknown_event_type")

        if kind not in _DEFERRED_TYPES:
            batch_start = None

    require(pending is None and not in_round, "enumerator_pending_unresolved")
    return Enumeration(
        rounds=rounds, tsumo_count=tsumo_count, decisions=tuple(decisions)
    )


__all__ = [
    "CALL_RESPONSE",
    "POST_CALL_DISCARD",
    "RIICHI_DISCARD",
    "TURN",
    "EnumeratedDecision",
    "Enumeration",
    "enumerate_decisions",
]
