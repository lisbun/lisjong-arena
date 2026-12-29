"""段階Cの、自作のPolicy 2席 対 Stable 2席の1半荘と、その保存・検査・集計（#654）。

```text
StableGameSpec（実行前に固定） --digest--> 記録
StableGames.play -> 標準ルールの1半荘 = 1つの記録（bytes）
                     |- 局単位record（#439）
                     |- choices：席ごとの、立直と鳴きの選択の件数（診断）
                     `- run：実行ID（やり直しの時に比べない）
read_stable_hanchan -> 検査して読む
summarize -> 予定した全半荘がそろった時だけ、ブロックごとの差と診断
```

- roleは **A＝自作席、B＝Stable**。配置表・点差・局単位recordの検査は、engine版AABBのものをそのまま使う。
- ``choices`` は、engineが手を適用した後の通知から、両方のroleを同じ計算で数える。判定には使わない。
- 切れる牌の残らないチーをどちらかの席が選べば、次の打牌がなく、半荘を止める。
- 区間・t分布・Kなどの判定、ファイルの確定、台帳と計画の確認は、呼ぶ側が持つ。
"""

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from lisjong.policy_contract import (
    AnkanAction,
    ChiAction,
    DaiminkanAction,
    KakanAction,
    KyuushuKyuuhaiAction,
    PassAction,
    Policy,
    PonAction,
    RiichiAction,
    RonAction,
    TsumoAction,
)
from lisjong_engine.action_projection import ActionProjectionError
from lisjong_engine.driver import run_hanchan
from lisjong_engine.match_state import MatchState
from lisjong_engine.round_progress import MeldCalledProgress
from lisjong_engine.selector_decision import SelectorDecision, SelectorDecisionCommit

from lisjong_arena._artifact_io import parse_json_text
from lisjong_arena.heuristic_candidate_engine_aabb.errors import EngineAabbRecordError
from lisjong_arena.heuristic_candidate_engine_aabb.event_facts import (
    validate_event_fact_row,
)
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    AABB_LAYOUT,
    ROLE_CANDIDATE,
    ROLE_INCUMBENT,
    ROLES,
    ExpectedHanchan,
    SeatAssignment,
    canonical_line,
    placement_roles,
    validate_hanchan_row,
    verify_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    ENGINE_REVISION,
    EXPECTED_RULES,
    locked_rules,
    parse_participant,
    resolve_factory,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    EVENT_FACTS_VALID,
    EventFactStatus,
    HanchanCapture,
    RecordBindings,
    VerifiedKyokuRecords,
    build_records,
)
from lisjong_arena.heuristic_candidate_engine_aabb.secondary_metrics import (
    summarize_seat_groups,
)
from lisjong_arena.heuristic_candidate_engine_aabb.statistics import block_totals
from lisjong_arena.lisjong_engine.decision import build_decision
from lisjong_arena.lisjong_engine.policy_selector import PolicySeatSelector
from lisjong_arena.overall_champion_aabb.lock import document_identity

from . import block
from .block import PLACEMENTS
from .calls import can_continue
from .conditions import (
    NewPolicies,
    parse_fixed,
    read_document,
    require_conditions,
    require_run_id,
    same_value,
)
from .errors import TeacherStop
from .mjai_stream import SEAT_INDEX, SEATS

PROTOCOL_ID = "arena-miai-teacher-stable-hanchan-v1"
SPEC_SCHEMA = "arena-miai-teacher-stable-game-spec-v1"
SCHEMA = "arena-miai-teacher-stable-game-v1"
METRICS_SCHEMA = "arena-miai-teacher-stable-metrics-v1"
RULES = {"digest": document_identity(EXPECTED_RULES), "values": EXPECTED_RULES}
LAYOUT = replace(
    AABB_LAYOUT,
    protocol_id=PROTOCOL_ID,
    kyoku_record_schema="arena-miai-teacher-stable-kyoku-record-v1",
    event_fact_schema="arena-miai-teacher-stable-event-fact-v1",
    manifest_schema="arena-miai-teacher-stable-record-manifest-v1",
)
_FIELDS = frozenset(
    {
        *("choices", "event_facts", "hanchan", "placement", "run", "schema"),
        *("seed", "spec_digest"),
    }
)


def _wrong(detail: str) -> TeacherStop:
    return TeacherStop("record_mismatch", detail)


# -- 実行前に固定する値 --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StableGameSpec:
    """同じseedの6半荘の条件。文字列の項目は、どれも ``canonical_line`` の形。"""

    seed: int
    own: str
    """自作席の ``identity`` と ``configuration``（モデルのSHA-256など）。"""
    stable: str
    """相手のPolicyの、``Participant`` の文書。"""
    arena_revision: str
    environment: str
    plan_digest: str
    """seedと割付を固定した計画のdigest。"""

    def __post_init__(self) -> None:
        stable = parse_participant(parse_fixed(self.stable, "stable"), "stable")
        provenance = require_conditions(self, ENGINE_REVISION, stable.policy_identity)
        if provenance["lisjong_revision"] != stable.lisjong_revision:
            raise ValueError("the environment has another lisjong revision")

    @property
    def digest(self) -> str:
        return document_identity(
            {
                "arena_revision": self.arena_revision,
                "environment": parse_json_text(self.environment),
                "participants": {
                    ROLE_CANDIDATE: parse_json_text(self.own),
                    ROLE_INCUMBENT: parse_json_text(self.stable),
                },
                "plan_digest": self.plan_digest,
                "protocol": PROTOCOL_ID,
                "rules": RULES,
                "schema": SPEC_SCHEMA,
                "seed": self.seed,
            }
        )

    def expected(self, placement: int) -> ExpectedHanchan:
        names = {
            ROLE_CANDIDATE: parse_json_text(self.own)["identity"],
            ROLE_INCUMBENT: parse_json_text(self.stable)["policy_identity"],
        }
        return ExpectedHanchan(
            self.seed,
            placement,
            tuple(SeatAssignment(r, names[r]) for r in placement_roles(placement)),
        )


# -- 選択の件数（診断） --------------------------------------------------------

CHOICES = (
    "decisions",
    "riichi",
    "riichi_offered",  # 立直が合法で、和了が合法でない判断
    "riichi_declared",
    "riichi_offered_to_nn",  # 上のうち、九種九牌と槓も合法でない判断
    "riichi_declared_by_nn",
    "calls_offered",  # チーかポンが合法で、ロンと大明槓が合法でない応答
    "calls_continuable",  # 上のうち、鳴いた後に切れる牌があるもの
    "calls_passed",  # ここから3つの分母は calls_continuable
    "calls_chi",
    "calls_pon",
    "chi_chosen",  # 他家の優先で成立しなかったものも含む、すべてのチー
    "pon_chosen",
    "chi_formed",
    "pon_formed",
)
_KANS = {AnkanAction, KakanAction, DaiminkanAction}


def count_choice(asked: SelectorDecision, callers: set) -> Counter[str]:
    """1つの判断。``callers`` は、同じ手番で鳴きが成立した席。"""
    found = build_decision(asked.observation, asked.legal_actions)
    legal = found.context.legal_actions
    kinds = {type(action) for action in legal}
    chosen = next(x for x in legal if found.mapping.resolve(x) == asked.selected_action)
    kind = type(chosen)
    count = Counter(decisions=1, riichi=kind is RiichiAction)
    if RiichiAction in kinds and TsumoAction not in kinds:
        count["riichi_offered"] = 1
        count["riichi_declared"] = kind is RiichiAction
        if not kinds & {KyuushuKyuuhaiAction, *_KANS}:
            count["riichi_offered_to_nn"] = 1
            count["riichi_declared_by_nn"] = kind is RiichiAction
    calls = [x for x in legal if type(x) in (ChiAction, PonAction)]
    if calls and not kinds & {RonAction, DaiminkanAction}:
        count["calls_offered"] = 1
        if any(can_continue(found.context, x) for x in calls):
            count["calls_continuable"] = 1
            count["calls_passed"] = kind is PassAction
            count["calls_chi"] = kind is ChiAction
            count["calls_pon"] = kind is PonAction
    for name, call in (("chi", ChiAction), ("pon", PonAction)):
        if kind is call:
            count[f"{name}_chosen"] = 1
            count[f"{name}_formed"] = asked.seat in callers
    return count


def _require_choices(choices: object, hanchan: Mapping, events: Mapping) -> None:
    """件数どうしと、局単位recordの公開の事実とのつじつま。"""
    if type(choices) is not list or len(choices) != len(SEATS):
        raise _wrong("the choices are not those of four seats")
    facts = Counter()
    for kyoku in events["kyokus"]:
        for fact in kyoku["facts"]:
            name = fact["type"]
            if name == "meld_called":
                name = fact["meld"]["meld_type"]
            facts[name, fact["seat"]] += 1
    for seat, row in enumerate(choices):
        if type(row) is not dict or set(row) != set(CHOICES):
            raise _wrong(f"seat {seat}: unknown choices")
        if any(type(value) is not int or value < 0 for value in row.values()):
            raise _wrong(f"seat {seat}: a choice is not a count")
        if not (
            row["decisions"] == hanchan["selector_call_counts"][seat]
            and row["riichi"] == facts["riichi_declared", seat]
            and row["chi_formed"] == facts["chi", seat]
            and row["pon_formed"] == facts["pon", seat]
            and _possible(row)
        ):
            raise _wrong(f"seat {seat}: the choices contradict the record")


def _possible(row: Mapping[str, int]) -> bool:
    """この件数になる判断の並びがあるか。どの機会も、別々の判断として ``decisions`` に収まること。"""
    offered, declared = row["riichi_offered"], row["riichi_declared"]
    offered_to_nn, by_nn = row["riichi_offered_to_nn"], row["riichi_declared_by_nn"]
    chi, pon = row["calls_chi"], row["calls_pon"]
    continuable = row["calls_continuable"]
    # 切れる牌の残らないチーを選んでも、他家の優先で成立しなければ対局は続く
    lost = min(
        row["calls_offered"] - continuable,
        row["chi_chosen"] - max(chi, row["chi_formed"]),
    )
    # calls_offered の外（ロンか大明槓も合法だった応答）で選んだ鳴きの、最も少ない数
    outside = (row["chi_chosen"] - chi) + (row["pon_chosen"] - pon) - lost
    return (
        by_nn <= offered_to_nn
        and by_nn <= declared <= row["riichi"]
        and declared - by_nn <= offered - offered_to_nn  # NNの条件の外の立直
        and continuable <= row["calls_offered"]
        and continuable == row["calls_passed"] + chi + pon
        and chi <= row["chi_chosen"] >= row["chi_formed"]
        and pon <= row["pon_chosen"] >= row["pon_formed"]
        and offered
        + (row["riichi"] - declared)  # 和了も合法だった立直
        + row["calls_offered"]
        + outside
        <= row["decisions"]
    )


# -- 対局 ----------------------------------------------------------------------


class StableGames:
    """``spec`` の半荘を実行する。環境がspecと違えば作れない。"""

    def __init__(
        self,
        spec: StableGameSpec,
        policy: Callable[[int], Policy],
        *,
        wheel_path: str,
        check: Callable[[], None] = lambda: None,
    ) -> None:
        if canonical_line(block.measure_environment(wheel_path)) != spec.environment:
            raise TeacherStop("environment_mismatch", "the spec has another one")
        self._spec, self._check = spec, check
        self._own = NewPolicies(policy, spec.own)
        self._stable = parse_participant(parse_json_text(spec.stable), "stable")
        self._factory = resolve_factory(self._stable)

    def play(self, placement: int, run_id: str) -> bytes:
        """1半荘を実行し、読む時と同じ検査に通った記録を返す。"""
        spec = self._spec
        require_run_id(run_id)
        self._own.start()
        calls = [0, 0, 0, 0]
        choices = [Counter(dict.fromkeys(CHOICES, 0)) for _ in SEATS]
        evidence: list = []
        callers: set = set()

        def seat_of(index: int, role: str):
            if role == ROLE_CANDIDATE:
                policy = self._own.new(index)
            else:
                policy = self._factory(**self._stable.behavior_configuration)
            select = PolicySeatSelector(SEATS[index], policy)

            def call(observation, options):
                self._check()
                calls[index] += 1
                with block.at_seat(placement, index):
                    return select(observation, options)

            return call

        def deliver(items: tuple) -> None:
            callers.clear()
            callers.update(x.seat for x in items if isinstance(x, MeldCalledProgress))

        def committed(commit: SelectorDecisionCommit) -> None:
            for asked in commit.decisions:
                choices[SEAT_INDEX[asked.seat]].update(count_choice(asked, callers))
            callers.clear()

        with block.at_seat(placement, None):
            seats = {
                SEATS[index]: seat_of(index, role)
                for index, role in enumerate(placement_roles(placement))
            }
            try:
                match = run_hanchan(
                    MatchState(seed=spec.seed, rules=locked_rules()),
                    seats,
                    on_delivery=deliver,
                    on_round_evidence_complete=evidence.append,
                    on_selector_decision_commit=committed,
                )
            except ActionProjectionError as error:  # 切れる牌の残らないチーの後など
                raise TeacherStop("no_legal_action", str(error)) from error
            self._own.require_unchanged()
        hanchans, events, _ = build_records(
            [
                HanchanCapture(
                    match=match,
                    seed=spec.seed,
                    placement=placement,
                    seats=spec.expected(placement).seats,
                    selector_call_counts=tuple(row["decisions"] for row in choices),
                    policy_call_counts=tuple(calls),
                    round_evidence=tuple(evidence),
                )
            ],
            event_facts_required=True,
            layout=LAYOUT,
        )
        data = canonical_line(
            {
                "choices": [{k: int(row[k]) for k in CHOICES} for row in choices],
                "event_facts": events[0],
                "hanchan": hanchans[0],
                "placement": placement,
                "run": {"run_id": run_id},
                "schema": SCHEMA,
                "seed": spec.seed,
                "spec_digest": spec.digest,
            }
        ).encode("utf-8")
        read_stable_hanchan(data, spec, placement, run_id)
        return data


# -- 読込と検査 ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class VerifiedStableHanchan:
    """検査に通った1半荘。強さの判定ではない。"""

    hanchan: dict
    event_facts: dict
    choices: tuple[dict, ...]


def _document(data: bytes) -> dict:
    return read_document(data, SCHEMA, _FIELDS, frozenset({"run_id"}))


def comparable(data: bytes) -> bytes:
    """やり直した時に同じになるはずの部分。実行IDだけを除く。"""
    document = _document(data)
    del document["run"]
    return canonical_line(document).encode("utf-8")


def read_stable_hanchan(
    data: bytes, spec: StableGameSpec, placement: int, run_id: str
) -> VerifiedStableHanchan:
    """``spec``・``placement``・``run_id`` は、記録の外で決めた値を渡す。"""
    if type(placement) is not int or placement not in PLACEMENTS:
        raise ValueError("the placement must be in 0..5")
    try:
        document = _document(data)
        names = ("spec_digest", "seed", "placement")
        if not same_value(
            [document[k] for k in names], [spec.digest, spec.seed, placement]
        ):
            raise _wrong("the record belongs to another spec or hanchan")
        if document["run"]["run_id"] != run_id:
            raise _wrong("the record is of another run")
        hanchan = validate_hanchan_row(document["hanchan"], LAYOUT)
        events = validate_event_fact_row(document["event_facts"], hanchan, LAYOUT)
        verify_schedule([hanchan], [spec.expected(placement)])
        _require_choices(document["choices"], hanchan, events)
    except (AttributeError, LookupError, TypeError, ValueError) as error:
        raise _wrong(f"{type(error).__name__}: {error}") from error
    except EngineAabbRecordError as error:
        raise _wrong(f"{type(error).__name__}: {error}") from error
    return VerifiedStableHanchan(hanchan, events, tuple(document["choices"]))


# -- 集計 ----------------------------------------------------------------------


def summarize(
    specs: Sequence[StableGameSpec],
    hanchans: Mapping[tuple[int, int], tuple[bytes, str]],
) -> dict[str, object]:
    """予定した全ブロックの点差（内部単位の整数）と診断。GO / NO-GOは判定しない。

    ``specs`` は計画で決めた順の、全ブロックの条件。``hanchans`` は ``(seed, 配置)`` ごとの
    ``(記録, 実行ID)``。1半荘でも欠けるか余れば、何も集計しない。
    """
    seeds = [spec.seed for spec in specs]
    keys = [(seed, placement) for seed in seeds for placement in PLACEMENTS]
    if not keys or len(set(seeds)) != len(seeds) or set(hanchans) != set(keys):
        raise _wrong("not exactly the planned hanchans")
    if len({replace(spec, seed=0) for spec in specs}) != 1:
        raise _wrong("the blocks have different conditions")
    found = [
        read_stable_hanchan(
            hanchans[spec.seed, p][0], spec, p, hanchans[spec.seed, p][1]
        )
        for spec in specs
        for p in PLACEMENTS
    ]
    rows = tuple(item.hanchan for item in found)
    choices = {role: Counter(dict.fromkeys(CHOICES, 0)) for role in ROLES}
    groups: dict[int, list] = {seed: [] for seed in seeds}
    for index, item in enumerate(found):
        for seat, assignment in enumerate(item.hanchan["seats"]):
            role = assignment["role"]
            choices[role].update(item.choices[seat])
            groups[item.hanchan["seed"]].append((index, seat, role))
    records = VerifiedKyokuRecords(
        hanchans=rows,
        event_facts=tuple(item.event_facts for item in found),
        event_fact_status=EventFactStatus(EVENT_FACTS_VALID),
        bindings=RecordBindings(),
        producer_revision=specs[0].arena_revision,
        manifest_sha256="",
    )
    return {
        "choices": {role: dict(choices[role]) for role in ROLES},
        "differences_internal": [
            item["difference_internal"] for item in block_totals(rows)
        ],
        "metrics": summarize_seat_groups(
            records, list(groups.items()), layout=LAYOUT, schema=METRICS_SCHEMA
        ),
        "seeds": seeds,
    }


__all__ = [
    "CHOICES",
    "LAYOUT",
    "PROTOCOL_ID",
    "StableGameSpec",
    "StableGames",
    "VerifiedStableHanchan",
    "comparable",
    "count_choice",
    "read_stable_hanchan",
    "summarize",
]
