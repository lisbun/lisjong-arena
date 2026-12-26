"""段階A（教師を選ぶ）の実行前に固定する計画（lisbun/lisjong-project#155 T1 §4・§6・§7）。

```text
measurement  既知の開発用seed 2つを2回ずつ、4ブロック。1判断のCPU時間・メモリ・時間・保存量を測り、
             同じseedの2回が同じ対局になることを確かめる。点数や勝敗は集計しない
match        Seed Registryで予約した40 seed、40ブロック・240半荘。強さを判定する
```

- 計画を作れた時点で、開始条件を満たしている。満たさない計画は、作る時に ``ValueError`` になる。
- 上限と判定の規則はこのfileの定数で、callerは変えられない。並列数もcallerは選べず、メモリの
  上限から決まる。
- 上限はすべて「強制する上限」の合計で数える。1ブロックで同時に動く教師は2つなので、
  ``(並列数 + 1) × process_bytes + 2 × 並列数 × 教師のmemory_bytes`` が12 GiB以内になる最大の
  並列数（4まで）を使う。
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import canonical_json_text
from lisjong_arena.heuristic_candidate_engine_aabb.development import (
    DEVELOPMENT_SEEDS,
    catalog_participant,
)
from lisjong_arena.heuristic_candidate_engine_aabb.lock import _require_environment
from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    SEED_DOMAIN,
    Participant,
    require_seeds,
)
from lisjong_arena.overall_champion_aabb.lock import document_identity

from .block import PLACEMENTS, BlockSpec
from .rules import ENGINE_REVISION, RULES
from .sandbox import ExternalBot
from .stage_a_verdict import BLOCKS, MINIMUM_EFFECT, T_QUANTILE

PLAN_SCHEMA = "arena-miai-teacher-stage-a-plan-v2"
STAGE_PROTOCOL = "arena-miai-teacher-stage-a-v1"
"""Seed Registryのprotocol。"""
POPULATION = "miai-teacher-stage-a"
SPLIT = "DEVELOPMENT"
STABLE_POLICY = "placement-aware-speed-call"

MEASUREMENT = "measurement"
MATCH = "match"
MEASUREMENT_SEEDS = DEVELOPMENT_SEEDS * 2

STAGE_SECONDS = 8 * 3_600
"""段階A全体の上限。2つの教師と、計測を合わせて数える。"""
MEASUREMENT_SECONDS = 2 * 3_600
CLOSING_SECONDS = 300
"""対局を打ち切ってから、回収と記録を終えるまでに残しておく時間。"""
STOP_SECONDS = 180
"""止める合図から、各ブロックが自分のbotを片付けて終わるまで待つ時間。"""
MEMORY_BYTES = 12 * 1024**3
STORAGE_BYTES = 20 * 10**9
MAXIMUM_WORKERS = 4
REPLY_SECONDS = 30
CPU_MICROSECONDS_PER_DECISION = 500_000
"""4並列の時の、1判断あたりの平均CPU時間の上限。並列を減らす時は比例して短くする。"""
_MEBIBYTE = 1024**2
_NANOSECONDS = 10**9
_MARGIN = (6, 5)
"""見込みにかける1.2倍。丸めずに整数で比べる。"""

_OWNER = re.compile(r"lisbun/lisjong-arena#[1-9][0-9]*")
_EVIDENCE_IDENTITIES = frozenset({"condition_digest", "plan_digest", "receipt_sha256"})
_EVIDENCE_FIELDS = frozenset(
    {
        "bytes",
        "collect_nanoseconds",
        "condition_digest",
        "cpu_microseconds",
        "decisions",
        "longest_block_nanoseconds",
        "plan_digest",
        "receipt_sha256",
        "spent_bytes",
        "spent_seconds",
        "wall_nanoseconds",
    }
)


def workers_for(teacher_bytes: int, process_bytes: int) -> int:
    """上限の合計が12 GiBに収まる、最大の並列数。"""
    fitting = [
        workers
        for workers in range(1, MAXIMUM_WORKERS + 1)
        if (workers + 1) * process_bytes + 2 * workers * teacher_bytes <= MEMORY_BYTES
    ]
    if not fitting:
        raise ValueError("even one block does not fit in the memory limit")
    return max(fitting)


def fast_enough(cpu_microseconds: int, decisions: int, workers: int) -> bool:
    """1判断のCPU時間が、並列数に応じた上限以内か。"""
    allowed = CPU_MICROSECONDS_PER_DECISION * workers * decisions
    return decisions > 0 and MAXIMUM_WORKERS * cpu_microseconds <= allowed


def estimate(evidence: Mapping, workers: int) -> dict[str, int]:
    """計測から出す、40ブロックの見込み。最も遅いブロックが続くとして数える。

    読み直しと集計は、実行の中と、後の ``verify`` の2回分を足す。時間は測ったままの
    ナノ秒の整数で、丸めない。
    """
    scale = BLOCKS // len(MEASUREMENT_SEEDS)
    rounds = -(-BLOCKS // workers)
    return {
        "bytes": scale * evidence["bytes"],
        "nanoseconds": rounds * evidence["longest_block_nanoseconds"]
        + 2 * scale * evidence["collect_nanoseconds"],
    }


def start_problems(
    evidence: Mapping, *, workers: int, spent_seconds: int, spent_bytes: int
) -> list[str]:
    """40ブロックの対局を始めてはいけない理由。なければ空。"""
    times, over = _MARGIN
    expected = estimate(evidence, workers)
    problems = []
    if not fast_enough(evidence["cpu_microseconds"], evidence["decisions"], workers):
        problems.append("the teacher is too slow")
    if (
        over * _NANOSECONDS * spent_seconds + times * expected["nanoseconds"]
        > over * _NANOSECONDS * STAGE_SECONDS
    ):
        problems.append("the estimate does not fit in the time limit")
    if over * spent_bytes + times * expected["bytes"] > over * STORAGE_BYTES:
        problems.append("the estimate does not fit in the storage limit")
    return problems


@dataclass(frozen=True, slots=True)
class StagePlan:
    """1回の実行の条件。``digest`` を、すべてのブロックと保存物に束ねる。"""

    run_kind: str
    owner_issue: str
    teacher: ExternalBot
    environment: Mapping
    """``block.measure_environment`` が返した、実行するprocessの環境。"""
    process_bytes: int
    """Arenaの1 process（ブロックごとのprocessと親）に割り当てるメモリ。"""
    spent_seconds: int
    """この実行より前に、段階Aで使った時間（計測と、ほかの教師の分を含む）。"""
    spent_bytes: int
    """この実行より前に、T1で使った保存量。"""
    seeds: tuple[int, ...]
    allocation: Mapping | None = None
    evidence: Mapping | None = None
    """``match`` だけが持つ、計測の結果。開始条件はここから計算する。"""

    def __post_init__(self) -> None:
        if not _OWNER.fullmatch(self.owner_issue):
            raise ValueError("owner_issue must be an Issue of lisbun/lisjong-arena")
        _require_environment(self.environment["arena"], (self.policy,), ENGINE_REVISION)
        numbers = (self.process_bytes, self.spent_seconds, self.spent_bytes)
        if any(type(value) is not int or value < 0 for value in numbers):
            raise ValueError("limits and spent amounts must be integers from 0")
        if not self.process_bytes or self.process_bytes % _MEBIBYTE:
            raise ValueError("process_bytes must be whole mebibytes")
        limits = self.teacher.limits
        if limits.reply_seconds != REPLY_SECONDS:
            raise ValueError(f"the reply limit is {REPLY_SECONDS} seconds")
        closing = limits.start_seconds + limits.reply_seconds + 4 * limits.stop_seconds
        if closing > STOP_SECONDS:
            raise ValueError("a block could not stop in time with these limits")
        if self.play_seconds <= 0:
            raise ValueError("no time is left")
        if self.run_kind == MEASUREMENT:
            if self.seeds != MEASUREMENT_SEEDS:
                raise ValueError("a measurement uses the known development seeds")
            if self.allocation is not None or self.evidence is not None:
                raise ValueError("a measurement has no allocation and no evidence")
        elif self.run_kind == MATCH:
            self._require_match()
        else:
            raise ValueError("unknown run kind")

    def _require_match(self) -> None:
        if len(require_seeds(self.seeds)) != BLOCKS:
            raise ValueError(f"a match uses exactly {BLOCKS} seeds")
        binding = seed_registry.validate_binding_shape(
            self.allocation, seeds=self.seeds
        )
        if binding["seed_domain"] != SEED_DOMAIN:
            raise ValueError("the allocation belongs to another seed domain")
        evidence = self.evidence
        if type(evidence) is not dict or set(evidence) != _EVIDENCE_FIELDS:
            raise ValueError("a match needs the evidence of its measurement")
        amounts = [evidence[name] for name in _EVIDENCE_FIELDS - _EVIDENCE_IDENTITIES]
        if any(type(value) is not int or value < 0 for value in amounts):
            raise ValueError("the evidence must hold integers from 0")
        if evidence["condition_digest"] != self.condition_digest:
            raise ValueError("the measurement was made under other conditions")
        # 計測を始める前に使っていた分と、計測そのものの分
        before = evidence["spent_seconds"] * _NANOSECONDS
        if (
            _NANOSECONDS * self.spent_seconds < before + evidence["wall_nanoseconds"]
            or self.spent_bytes < evidence["spent_bytes"] + evidence["bytes"]
        ):
            raise ValueError("the spent amounts do not include the measurement")
        problems = start_problems(
            evidence,
            workers=self.workers,
            spent_seconds=self.spent_seconds,
            spent_bytes=self.spent_bytes,
        )
        if problems:
            raise ValueError(f"the match must not start: {'; '.join(problems)}")

    @property
    def policy(self) -> Participant:
        """対戦相手。実行環境に入っているlisjongの、現行Heuristic Stable。"""
        provenance = self.environment["arena"]["provenance"]
        return catalog_participant(STABLE_POLICY, provenance["lisjong_revision"])

    @property
    def arena_revision(self) -> str:
        return self.environment["arena"]["provenance"]["lisjong_arena_revision"]

    @property
    def workers(self) -> int:
        return workers_for(self.teacher.limits.memory_bytes, self.process_bytes)

    @property
    def arena_bytes(self) -> int:
        """Arenaのprocess全体（親とブロックごとのprocess）に、OSで強制する上限。"""
        return (self.workers + 1) * self.process_bytes

    @property
    def wall_seconds(self) -> int:
        """この実行に、OSで強制する時間の上限。"""
        left = STAGE_SECONDS - self.spent_seconds
        return min(left, MEASUREMENT_SECONDS) if self.run_kind == MEASUREMENT else left

    @property
    def play_seconds(self) -> int:
        """自分から止まる時間。OSに止められる前に、botの回収と記録を終える。"""
        return self.wall_seconds - CLOSING_SECONDS

    @property
    def condition_digest(self) -> str:
        """計測と対局で同じでなければならない条件。"""
        return document_identity(
            {
                "environment": dict(self.environment),
                "policy": self.policy.to_document(),
                "process_bytes": self.process_bytes,
                "teacher": self.teacher.to_document(),
            }
        )

    def to_document(self) -> dict[str, object]:
        return {
            "allocation": None if self.allocation is None else dict(self.allocation),
            "blocks": [
                {"replay_placements": _replays(index), "seed": seed}
                for index, seed in enumerate(self.seeds)
            ],
            "criteria": {
                "cpu_microseconds_per_decision": CPU_MICROSECONDS_PER_DECISION,
                "margin": list(_MARGIN),
                "maximum_workers": MAXIMUM_WORKERS,
                "memory_bytes": MEMORY_BYTES,
                "minimum_effect": MINIMUM_EFFECT,
                "stage_seconds": STAGE_SECONDS,
                "storage_bytes": STORAGE_BYTES,
                "t_quantile": T_QUANTILE,
            },
            "environment": dict(self.environment),
            "evidence": None if self.evidence is None else dict(self.evidence),
            "limits": {
                "arena_bytes": self.arena_bytes,
                "play_seconds": self.play_seconds,
                "process_bytes": self.process_bytes,
                "spent_bytes": self.spent_bytes,
                "spent_seconds": self.spent_seconds,
                "wall_seconds": self.wall_seconds,
                "workers": self.workers,
            },
            "owner_issue": self.owner_issue,
            "policy": self.policy.to_document(),
            "protocol": STAGE_PROTOCOL,
            "rules": RULES,
            "run_kind": self.run_kind,
            "schema": PLAN_SCHEMA,
            "teacher": self.teacher.to_document(),
        }

    @property
    def digest(self) -> str:
        return document_identity(self.to_document())

    def block_spec(self, index: int) -> BlockSpec:
        return BlockSpec(
            seed=self.seeds[index],
            teacher=self.teacher,
            policy=self.policy,
            arena_revision=self.arena_revision,
            environment=self.environment,
            replay_placements=tuple(_replays(index)),
            plan_digest=self.digest,
        )


def _replays(index: int) -> list[int]:
    """聞き直す配置。ブロックごとに1つずつ変え、全部の席の組を順に確かめる。"""
    return [index % len(PLACEMENTS)]


def plan_from_document(document: Mapping, teacher: ExternalBot) -> StagePlan:
    """保存した計画を読む。botの置き場所は計画に入れないので、``teacher`` を別に渡す。"""
    try:
        limits = document["limits"]
        plan = StagePlan(
            run_kind=document["run_kind"],
            owner_issue=document["owner_issue"],
            teacher=teacher,
            environment=document["environment"],
            process_bytes=limits["process_bytes"],
            spent_seconds=limits["spent_seconds"],
            spent_bytes=limits["spent_bytes"],
            seeds=tuple(block["seed"] for block in document["blocks"]),
            allocation=document["allocation"],
            evidence=document["evidence"],
        )
    except (KeyError, TypeError) as error:
        raise ValueError(f"the saved plan is broken: {error}") from error
    # 辞書の比較では true と 1 が同じになるので、保存する形で比べる
    if canonical_json_text(plan.to_document()) != canonical_json_text(dict(document)):
        raise ValueError("the saved plan differs from this bot or these rules")
    return plan


__all__ = [
    "MATCH",
    "MEASUREMENT",
    "MEASUREMENT_SEEDS",
    "POPULATION",
    "SPLIT",
    "STAGE_PROTOCOL",
    "STOP_SECONDS",
    "STORAGE_BYTES",
    "StagePlan",
    "estimate",
    "fast_enough",
    "plan_from_document",
    "start_problems",
    "workers_for",
]
