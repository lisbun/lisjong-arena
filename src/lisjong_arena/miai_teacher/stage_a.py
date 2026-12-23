"""段階Aの実行・保存・検査（計画は ``stage_a_plan``、判定は ``stage_a_verdict``）。

```text
<保存先>/              実行の開始時に新しく作る。使えるのは1回だけ
  plan.json            実行前に固定した計画
  started.json         実行ID（毎回新しい乱数）と計画のdigest
  blocks/00 ...        ブロックごとの保存物（``block`` と同じ形）
  outcome/             結果か停止の、どちらか一方だけ
    summary.json         blocks/ だけから計算し直せる値。matchでは判定を含む
    timing.json          時間・メモリ・保存量（計算し直せない測定値）
    receipt.json         ブロックごとの受領記録と、上の2つのSHA-256
    stopped.json         途中で止まった時の理由（上の3つは無い）
```

- 親は対局しない。ブロックごとに新しいprocessを1つ使い、計画の並列数まで同時に動かす。
- どれか1つでも止まれば、ほかのブロックにも止まるよう伝え、botを片付けるのを待ってから、全体を
  止める。成功したブロックだけの結果は作らない。
- 親からの合図と時間切れは、ブロックのprocessが1判断ごとに確かめる。応じないprocessは強制終了し、
  残ったserviceも止める。
"""

import multiprocessing
import os
import secrets
import shutil
import signal
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from multiprocessing.connection import wait
from pathlib import Path

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import (
    canonical_json_text,
    parse_json_text,
    sha256_bytes,
    staged_artifact_directory,
    write_new_artifact_file,
)
from lisjong_arena.heuristic_candidate_engine_aabb.executor import current_peak_rss_kib
from lisjong_arena.heuristic_candidate_engine_aabb.lock import (
    _live_head,
    require_allocated_seeds,
)
from lisjong_arena.heuristic_candidate_engine_aabb.statistics import block_totals
from lisjong_arena.learning_candidate_engine_aabb.limits import (
    EventBudget,
    probe_os_limits,
    require_os_limits,
)
from lisjong_arena.overall_champion_aabb.lock import document_identity

from .block import (
    OUTCOME_DIRNAME,
    RECEIPT_FILENAME,
    STARTED_FILENAME,
    STOPPED_FILENAME,
    BlockArtifactError,
    measure_environment,
    read_block,
    run_planned_block,
    settle_stop,
    stop_reasons,
    summarize_metrics,
    summarize_teacher,
)
from .errors import TeacherStop
from .sandbox import remove_units, teacher_units
from .stage_a_plan import (
    MATCH,
    MEASUREMENT,
    MEASUREMENT_SEEDS,
    POPULATION,
    SPLIT,
    STAGE_PROTOCOL,
    STOP_SECONDS,
    STORAGE_BYTES,
    StagePlan,
    estimate,
    fast_enough,
)
from .stage_a_verdict import judge

START_SCHEMA = "arena-miai-teacher-stage-a-start-v1"
SUMMARY_SCHEMA = "arena-miai-teacher-stage-a-summary-v1"
TIMING_SCHEMA = "arena-miai-teacher-stage-a-timing-v1"
RECEIPT_SCHEMA = "arena-miai-teacher-stage-a-receipt-v1"
STOP_SCHEMA = "arena-miai-teacher-stage-a-stop-v1"

PLAN_FILENAME = "plan.json"
BLOCKS_DIRNAME = "blocks"
SUMMARY_FILENAME = "summary.json"
TIMING_FILENAME = "timing.json"
_POLL_SECONDS = 1.0
_KILL_SECONDS = 10.0

_TIMING_FIELDS = frozenset(
    {
        "blocks_milliseconds",
        "bytes",
        "collect_milliseconds",
        "peak_rss_kib",
        "schema",
        "wall_milliseconds",
    }
)


@dataclass(frozen=True, slots=True)
class VerifiedStage:
    """保存物を、計画と受領記録に照合した結果。"""

    plan_digest: str
    run_id: str
    receipt_sha256: str
    """保存物とは別の場所（Issueなど）に残し、読む時に渡す。"""
    summary: Mapping
    timing: Mapping


# ---------------------------------------------------------------------------
# 開始条件
# ---------------------------------------------------------------------------


def require_live(plan: StagePlan, ledger: object, wheel_path: str) -> None:
    """コード・実行環境・seedの予約が、計画と同じこと。実行の前と後に確かめる。"""
    if _live_head() != plan.arena_revision:
        raise TeacherStop("environment_mismatch", "another Arena revision")
    if measure_environment(wheel_path) != plan.environment:
        raise TeacherStop("environment_mismatch", "the plan has another one")
    if plan.run_kind != MATCH:
        return
    require_allocated_seeds(
        ledger,
        dict(plan.allocation),
        plan.seeds,
        owner_issue=plan.owner_issue,
        population=POPULATION,
        split=SPLIT,
        protocol=STAGE_PROTOCOL,
    )
    identity = plan.allocation["allocation_identity"]
    state = seed_registry.find_allocation(ledger, identity)["state"]
    if state != seed_registry.RESERVED:
        raise TeacherStop("used_seeds", f"the allocation is {state}")


def require_ready(plan: StagePlan, destination: Path) -> None:
    """OSの上限が効き、前の実行のbotが残っておらず、保存先に空きがあること。"""
    require_os_limits(
        {
            "peak_rss_kib": plan.arena_bytes // 1024,
            "wall_seconds": plan.wall_seconds,
        },
        probe_os_limits(),
    )
    if units := teacher_units():
        raise TeacherStop("leftover_bots", f"still there: {units}")
    if plan.run_kind == MATCH:
        needed = estimate(plan.evidence, plan.workers)["bytes"] * 6 // 5
        if shutil.disk_usage(destination).free < needed:
            raise TeacherStop("storage_limit", "not enough free space")


# ---------------------------------------------------------------------------
# ブロックのprocess
# ---------------------------------------------------------------------------


def _stop_check(cancelled, budget: EventBudget) -> Callable[[], None]:
    """1判断ごとに呼ぶ。ほかのブロックの停止、親の終了、時間切れで止める。"""
    parent = multiprocessing.parent_process()

    def check() -> None:
        if cancelled.is_set():
            raise TeacherStop("cancelled", "another block or the parent stopped")
        if parent is not None and not parent.is_alive():
            raise TeacherStop("cancelled", "the parent process is gone")
        if budget.remaining() <= 0:
            raise TeacherStop("time_limit", "the time of the plan is over")

    return check


def _block_process(
    answer, cancelled, started, plan, index, destination, wheel_path, play
):
    """1ブロックを実行し、受領記録か、止まった理由だけを親へ返す。

    自分のprocess groupを作る。端末からの中断は親だけに届き、親の合図で順に片付けられる。
    """
    os.setpgid(0, 0)
    begun = time.monotonic()
    check = _stop_check(cancelled, EventBudget(plan.play_seconds, started=started))
    try:
        block = play(
            destination, plan.block_spec(index), wheel_path=wheel_path, check=check
        )
    except BaseException as error:
        # やり取りを含む詳しい理由は、ブロックの保存先のstopped.jsonにある
        stops = [(item["reason"], item["detail"][:500]) for item in stop_reasons(error)]
        answer.send(("stopped", stops[:5]))
    else:
        milliseconds = round((time.monotonic() - begun) * 1_000)
        answer.send(
            ("done", (block.receipt_sha256, milliseconds, current_peak_rss_kib()))
        )


@dataclass(frozen=True, slots=True)
class _Running:
    index: int
    process: multiprocessing.Process
    answer: object


def _answer(item: _Running) -> tuple:
    """終わったブロックのprocessの答え。結果でなければ止める。"""
    item.process.join()
    where = {"block": item.index}
    try:
        kind, value = item.answer.recv() if item.answer.poll() else ("silent", None)
    except EOFError, OSError:
        kind, value = "silent", None
    if kind == "done" and item.process.exitcode == 0:
        return value
    if kind == "stopped":
        reason, detail = value[0]
        raise TeacherStop(reason, detail, stops=value, **where)
    raise TeacherStop(
        "block_process_died", f"exit code {item.process.exitcode}", **where
    )


def _play_blocks(
    root: Path,
    plan: StagePlan,
    budget: EventBudget,
    started: tuple[float, float],
    wheel_path: str,
) -> list[tuple]:
    """すべてのブロックを、計画の並列数まで同時に実行する。1つでも止まれば全体を止める。"""
    context = multiprocessing.get_context("spawn")
    cancelled = context.Event()
    waiting = deque(range(len(plan.seeds)))
    running: dict[int, _Running] = {}
    owners: list[int] = []
    finished: dict[int, tuple] = {}
    try:
        while waiting or running:
            if budget.remaining() <= 0:
                raise TeacherStop("time_limit", "the time of the plan is over")
            while waiting and len(running) < plan.workers:
                index = waiting.popleft()
                receive, send = context.Pipe(duplex=False)
                process = context.Process(
                    target=_block_process,
                    args=(send, cancelled, started, plan, index)
                    + (root / block_name(index), wheel_path, run_planned_block),
                )
                process.start()
                send.close()
                owners.append(process.pid)
                running[process.sentinel] = _Running(index, process, receive)
            for sentinel in wait(list(running), timeout=_POLL_SECONDS):
                item = running.pop(sentinel)
                finished[item.index] = _answer(item)
            if plan.spent_bytes + stored_bytes(root) > STORAGE_BYTES:
                raise TeacherStop("storage_limit", "the storage limit is exceeded")
    finally:
        cancelled.set()
        _recover(list(running.values()), owners)
    return [finished[index] for index in range(len(plan.seeds))]


def _recover(running: Sequence[_Running], owners: Sequence[int]) -> None:
    """ブロックのprocessとbotを、1つも残さない。確かめられなければ止める。"""
    deadline = time.monotonic() + STOP_SECONDS
    problems = []
    for item in running:
        item.process.join(max(0.0, deadline - time.monotonic()))
    for item in running:
        if not item.process.is_alive():
            continue
        # まだ生きているので、番号はほかのprocessに使い回されていない
        try:
            os.killpg(item.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            item.process.kill()
        item.process.join(_KILL_SECONDS)
        if item.process.is_alive():
            problems.append(f"the process of block {item.index} is still alive")
    for owner in owners:
        try:
            remove_units(owner, _KILL_SECONDS)
        except TeacherStop as stop:
            problems.append(stop.detail)
    if problems:
        raise TeacherStop("recovery_unconfirmed", "; ".join(problems))


# ---------------------------------------------------------------------------
# 実行と公開
# ---------------------------------------------------------------------------


def block_name(index: int) -> str:
    return f"{index:02d}"


def stored_bytes(root: Path) -> int:
    """通常のファイルの大きさの合計。書いている途中で名前が変わるものは数えない。"""
    total = 0
    for directory, _, names in os.walk(root):
        for name in names:
            try:
                total += os.lstat(os.path.join(directory, name)).st_size
            except FileNotFoundError:
                pass
    return total


def run_stage(
    destination: str | Path,
    plan: StagePlan,
    *,
    wheel_path: str,
    ledger: object = None,
) -> VerifiedStage:
    """計画どおりに実行し、すべての検査に通った時だけ結果を公開する。

    ``ledger`` は ``seed-registry`` branchから読んだ台帳（matchだけが使う）。
    """
    started = (time.monotonic(), time.time())
    budget = EventBudget(plan.play_seconds, started=started)
    destination = Path(destination)
    destination.mkdir()
    run_id = secrets.token_hex(16)
    try:
        write_new_artifact_file(
            destination / PLAN_FILENAME, canonical_json_text(plan.to_document())
        )
        write_new_artifact_file(
            destination / STARTED_FILENAME, _started_text(plan, run_id)
        )
        require_ready(plan, destination)
        require_live(plan, ledger, wheel_path)
        root = destination / BLOCKS_DIRNAME
        root.mkdir()
        answers = _play_blocks(root, plan, budget, started, wheel_path)
        require_live(plan, ledger, wheel_path)
        return _publish(destination, plan, run_id, answers, budget)
    except BaseException as error:
        document = {
            "plan_digest": plan.digest,
            "run_id": run_id,
            "schema": STOP_SCHEMA,
            "stops": stop_reasons(error),
        }
        try:
            settle_stop(destination, document)
        except OSError:
            # 先に決まった結果や停止は上書きしない。どちらでも、成功は返さない
            if not (destination / OUTCOME_DIRNAME).exists():
                raise
        raise


def _started_text(plan: StagePlan, run_id: str) -> str:
    return canonical_json_text(
        {"plan_digest": plan.digest, "run_id": run_id, "schema": START_SCHEMA}
    )


def _publish(
    destination: Path,
    plan: StagePlan,
    run_id: str,
    answers: Sequence[tuple],
    budget: EventBudget,
) -> VerifiedStage:
    """ブロックを保存先から読み直して集計し、結果を1回だけ確定する。"""
    root = destination / BLOCKS_DIRNAME
    receipts = [receipt for receipt, _, _ in answers]
    begun = time.monotonic()
    summary = _collect(root, plan, run_id, receipts)
    collected = time.monotonic()
    timing = {
        "blocks_milliseconds": [milliseconds for _, milliseconds, _ in answers],
        "bytes": stored_bytes(destination),
        "collect_milliseconds": round((collected - begun) * 1_000),
        "peak_rss_kib": {
            "blocks": max(peak for _, _, peak in answers),
            "parent": current_peak_rss_kib(),
        },
        "schema": TIMING_SCHEMA,
        "wall_milliseconds": round(budget.elapsed() * 1_000),
    }
    texts = {
        SUMMARY_FILENAME: canonical_json_text(summary),
        TIMING_FILENAME: canonical_json_text(timing),
    }
    receipt_text = canonical_json_text(
        {
            "blocks": receipts,
            "plan_digest": plan.digest,
            "run_id": run_id,
            "schema": RECEIPT_SCHEMA,
            "summary_sha256": _sha256(texts[SUMMARY_FILENAME]),
            "timing_sha256": _sha256(texts[TIMING_FILENAME]),
        }
    )
    with staged_artifact_directory(destination / OUTCOME_DIRNAME) as staging:
        for name, text in {**texts, RECEIPT_FILENAME: receipt_text}.items():
            write_new_artifact_file(staging / name, text)
        if budget.remaining() <= 0:
            raise TeacherStop("time_limit", "the time of the plan is over")
    return VerifiedStage(plan.digest, run_id, _sha256(receipt_text), summary, timing)


def _sha256(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


# ---------------------------------------------------------------------------
# 集計（保存したブロックだけを使う）
# ---------------------------------------------------------------------------


def _light(row: Mapping) -> dict[str, object]:
    """やり取りの全文を、digestに置き換える（40ブロック分を同時に持たないため）。"""
    light = {name: value for name, value in row.items() if name != "transcript"}
    return {**light, "transcript_sha256": document_identity(row["transcript"])}


def _collect(
    root: Path, plan: StagePlan, run_id: str, receipts: Sequence[str]
) -> dict[str, object]:
    """計画したブロックが過不足なくあり、それぞれ検査に通ることを確かめて集計する。"""
    expected = [block_name(index) for index in range(len(plan.seeds))]
    if sorted(item.name for item in root.iterdir()) != expected:
        raise BlockArtifactError("missing or unexpected blocks")
    if len(receipts) != len(expected):
        raise BlockArtifactError("the receipt does not cover every block")
    records, seats = [], []
    for index, (name, receipt) in enumerate(zip(expected, receipts, strict=True)):
        block = read_block(root / name, plan.block_spec(index), receipt_sha256=receipt)
        records.append(block.records)
        seats.append([_light(row) for row in block.teacher_seats])
    teacher = summarize_teacher([row for rows in seats for row in rows])
    summary = {
        "fast_enough": fast_enough(
            teacher["cpu_microseconds"], teacher["decisions"], plan.workers
        ),
        "plan_digest": plan.digest,
        "run_id": run_id,
        "run_kind": plan.run_kind,
        "schema": SUMMARY_SCHEMA,
        "teacher": teacher,
    }
    if plan.run_kind == MEASUREMENT:
        _require_same_games(records, seats)
        return summary
    totals = [block_totals(item.hanchans)[0] for item in records]
    return {
        **summary,
        "blocks": totals,
        "metrics": summarize_metrics(records),
        "verdict": judge([item["difference_internal"] for item in totals]),
    }


def _require_same_games(records: Sequence, seats: Sequence) -> None:
    """同じseedを別のprocessで2回実行した対局が、行・返答まで同じこと。"""
    half = len(MEASUREMENT_SEEDS) // 2
    for index in range(half):
        first, second = (
            (
                records[i].hanchans,
                records[i].event_facts,
                [(row["decision_lines"], row["transcript_sha256"]) for row in seats[i]],
            )
            for i in (index, index + half)
        )
        if first != second:
            raise TeacherStop(
                "nondeterministic_reply",
                f"two runs of seed {MEASUREMENT_SEEDS[index]} are different",
            )


# ---------------------------------------------------------------------------
# 読込と、計測から計画へ渡す値
# ---------------------------------------------------------------------------


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise BlockArtifactError(message)


def read_stage(
    path: str | Path, plan: StagePlan, *, receipt_sha256: str
) -> VerifiedStage:
    """公開済みの保存物を、callerが別に持つ計画と受領記録に照合し、集計をやり直す。"""
    root = Path(path)
    _require(
        {item.name for item in root.iterdir()}
        == {PLAN_FILENAME, STARTED_FILENAME, BLOCKS_DIRNAME, OUTCOME_DIRNAME},
        "unexpected artifact files",
    )
    saved_plan = (root / PLAN_FILENAME).read_text(encoding="utf-8")
    _require(
        saved_plan == canonical_json_text(plan.to_document()), "the plan is different"
    )
    outcome = root / OUTCOME_DIRNAME
    names = {item.name for item in outcome.iterdir()}
    _require(STOPPED_FILENAME not in names, "the run has stopped")
    _require(
        names == {SUMMARY_FILENAME, TIMING_FILENAME, RECEIPT_FILENAME},
        "unexpected artifact files",
    )
    data = {name: (outcome / name).read_bytes() for name in names}
    _require(
        sha256_bytes(data[RECEIPT_FILENAME]) == receipt_sha256,
        "the receipt is different",
    )
    receipt = parse_json_text(data[RECEIPT_FILENAME].decode("utf-8"))
    _require(
        (receipt["schema"], receipt["plan_digest"]) == (RECEIPT_SCHEMA, plan.digest)
        and sha256_bytes(data[SUMMARY_FILENAME]) == receipt["summary_sha256"]
        and sha256_bytes(data[TIMING_FILENAME]) == receipt["timing_sha256"],
        "the outcome differs from its receipt",
    )
    run_id = receipt["run_id"]
    started = (root / STARTED_FILENAME).read_text(encoding="utf-8")
    _require(started == _started_text(plan, run_id), "another run started here")
    timing = parse_json_text(data[TIMING_FILENAME].decode("utf-8"))
    _require(
        type(timing) is dict
        and set(timing) == _TIMING_FIELDS
        and timing["schema"] == TIMING_SCHEMA
        and len(timing["blocks_milliseconds"]) == len(plan.seeds),
        "invalid timing",
    )
    summary = _collect(root / BLOCKS_DIRNAME, plan, run_id, receipt["blocks"])
    _require(
        data[SUMMARY_FILENAME] == canonical_json_text(summary).encode("utf-8"),
        "the summary differs from the blocks",
    )
    return VerifiedStage(plan.digest, run_id, receipt_sha256, summary, timing)


def measurement_evidence(plan: StagePlan, stage: VerifiedStage) -> dict[str, object]:
    """検査済みの計測から、対局の計画に束ねる値を取り出す。"""
    if plan.run_kind != MEASUREMENT or stage.plan_digest != plan.digest:
        raise ValueError("the evidence comes from the measurement of this plan")
    return {
        "bytes": stage.timing["bytes"],
        "collect_milliseconds": stage.timing["collect_milliseconds"],
        "condition_digest": plan.condition_digest,
        "cpu_microseconds": stage.summary["teacher"]["cpu_microseconds"],
        "decisions": stage.summary["teacher"]["decisions"],
        "longest_block_milliseconds": max(stage.timing["blocks_milliseconds"]),
        "plan_digest": plan.digest,
        "receipt_sha256": stage.receipt_sha256,
        "wall_milliseconds": stage.timing["wall_milliseconds"],
    }


__all__ = [
    "VerifiedStage",
    "block_name",
    "measurement_evidence",
    "read_stage",
    "require_live",
    "require_ready",
    "run_stage",
    "stored_bytes",
]
