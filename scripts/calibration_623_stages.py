"""Fixed workloads for #623. The driver runs each stage in a fresh supervised process."""

import hashlib
import json
import platform
import signal
import time
from collections import Counter
from contextlib import contextmanager
from unittest.mock import patch

from calibration_623_fixture import BASE, synthetic_capture
from measure_live_draw_capture_cost_600 import (
    _line,
    digest_of,
    machine_document,
    participants,
    plain,
    tree_bytes,
)

from lisjong_arena.draw_correction import paired_run
from lisjong_arena.draw_correction.analysis import CI_ESTABLISHED, analyze_correction
from lisjong_arena.draw_correction.endpoints import (
    RR_POINTS_PROTOCOL_ID,
    rr_points_participants,
)
from lisjong_arena.draw_correction.join import join_paired
from lisjong_arena.draw_correction.kappa import freeze_kappa
from lisjong_arena.draw_correction.participants import (
    ParticipantSource,
    measure_environment,
)
from lisjong_arena.draw_correction.plan import EVAL, TRAIN, read_plan, write_plan
from lisjong_arena.draw_correction.projection import project_pre_draw
from lisjong_arena.heuristic_candidate_engine_aabb import executor
from lisjong_arena.heuristic_candidate_engine_aabb.kyoku_record import (
    ExpectedHanchan,
    SeatAssignment,
    placement_roles,
    verify_schedule,
)
from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
    RecordBindings,
    read_kyoku_records,
    require_bindings,
    write_kyoku_records,
)
from lisjong_arena.heuristic_candidate_engine_aabb.riichi_response_hanchan import (
    local_environment_document,
)
from lisjong_arena.policy_catalog import POLICY_CATALOG
from lisjong_arena.shanten_backend_verification.backend import (
    native_call_count,
    probe_r5_native,
)

SEEDS = (591000, 591001)
ENGINE = "91af75e3aa11520c3b0543719dc74bb4c517ee06"
LISJONG = "f4cb807b317517c4bbdbbc5c47837639163cc585"
WHEEL = "2924a3ec2c052a549b0a18aa65d3a9119bb8a9f60688a1f2a47a4c6449008d1c"
PROTOCOL = RR_POINTS_PROTOCOL_ID


def put(path, value):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True, allow_nan=False)
        stream.write("\n")


def file_digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Timings:
    """Charge nested operations exclusively (the production APIs call each other)."""

    def __init__(self):
        self.rows = {}
        self.stack = []

    @contextmanager
    def phase(self, name):
        start = (time.process_time(), time.monotonic())
        child = [0.0, 0.0]
        self.stack.append(child)
        try:
            yield
        finally:
            gross = (time.process_time() - start[0], time.monotonic() - start[1])
            self.stack.pop()
            current = self.rows.setdefault(name, dict(cpu=0.0, wall=0.0, calls=0))
            for i, key in enumerate(("cpu", "wall")):
                current[key] += gross[i] - child[i]
                if self.stack:
                    self.stack[-1][i] += gross[i]
            current["calls"] += 1


def runtime(head, wheel):
    import _lisjong_native as native

    rev = measure_environment()
    env = local_environment_document(str(wheel))
    if (
        rev != dict(arena=head, engine=ENGINE, lisjong=LISJONG)
        or env["provenance"]["lisjong_arena_revision"] != head
        or platform.python_implementation() != "CPython"
        or platform.python_version() != "3.14.7"
        or env["native"]["wheel_file"]
        != "lisjong_native-0.1.0-cp314-cp314-manylinux_2_28_x86_64.whl"
        or env["native"]["wheel_sha256"] != WHEEL
        or env["native"]["wheel_bytes"] != 301071
        or native.API_VERSION != 3
        or native.SCORING_API_VERSION != 1
    ):
        raise ValueError("runtime differs from #600 or reviewed Arena revision")
    env["r5_probe_native_calls"] = probe_r5_native()
    return rev, env


def plan_at(path, revisions, train, evaluation):
    return write_plan(
        path,
        participants=rr_points_participants(),
        revisions=revisions,
        minimum_blocks=2,
        train_seeds=list(train),
        evaluation_seeds=list(evaluation),
        protocol_id=PROTOCOL,
    )


def sources():
    return {
        role: ParticipantSource(POLICY_CATALOG[doc["policy_identity"]].factory)
        for role, doc in rr_points_participants().items()
    }


def produce(dest, plan, role, callback):
    # A script-local observation/fixture seam. All binding, writing and reads
    # still go through the points producer. Each stage owns its process.
    with patch.object(paired_run, "capture_live_draw_hanchan", callback):
        return paired_run.produce_paired_split(
            dest,
            plan,
            role,
            participants=sources(),
            access="local calibration #623",
            retention="delete within seven days",
        )


def seat_assignments(plan, placement):
    return tuple(
        SeatAssignment(
            role, plan.policy_identity("candidate" if role == "A" else "incumbent")
        )
        for role in placement_roles(placement)
    )


class Shape:
    def __init__(self):
        self.support = Counter()
        self.hand_sizes = Counter()
        self.hands = set()

    def add(self, pre_draw):
        probability, value = project_pre_draw(pre_draw)
        self.support[sum(n > 0 for n in probability.unseen_counts())] += 1
        hand = bytes(value.drawer_hand_counts)
        self.hand_sizes[sum(hand)] += 1
        self.hands.add(hand)

    def summary(self):
        return dict(
            support_categories=dict(self.support),
            concealed_tiles=dict(self.hand_sizes),
            distinct_drawer_hands=len(self.hands),
            rows=sum(self.hand_sizes.values()),
        )


def real_block(root, seed, arm, wheel, t, expected):
    from lisjong_engine.seat import Seat

    from lisjong_arena.lisjong_engine.live_draw_capture import capture_live_draw_hanchan

    if seed not in SEEDS or arm not in ("normal", "capture"):
        raise ValueError("unplanned real block")
    plan = read_plan(root / "real.json", protocol_id=PROTOCOL)
    if (
        plan.sha256 != expected["plan"]
        or file_digest(root / "environment.json") != expected["environment"]
        or tuple(plan.seeds(TRAIN)) != SEEDS[:1]
        or tuple(plan.seeds(EVAL)) != SEEDS[1:]
    ):
        raise ValueError("real calibration plan or environment differs from receipt")
    role = TRAIN if seed == SEEDS[0] else EVAL
    directory = root / f"{seed}-{arm}"
    directory.mkdir()
    captures, identities = [], []
    shape = Shape()
    candidate, incumbent = participants(LISJONG)

    def observed_game(placement, play):
        actions = hashlib.sha256()

        def record(seat, action):
            actions.update(_line([plain(seat), plain(action)]))

        signal.alarm(900)
        try:
            with t.phase("game"):
                cap, captured = play(record)
        finally:
            signal.alarm(0)
        with t.phase("witness"):
            if cap.selector_call_counts != cap.policy_call_counts:
                raise ValueError("selector / policy mismatch")
            identities.append(
                digest_of(
                    (
                        seed,
                        placement,
                        cap.match,
                        actions.hexdigest(),
                        cap.selector_call_counts,
                        cap.policy_call_counts,
                    )
                )
            )
            captures.append(cap)
        if captured is not None:
            with t.phase("shape_profile"):
                for row in captured.rows:
                    shape.add(row["pre_draw"])
        return cap.match, captured

    block_seed = seed

    def with_capture(policies, *, seed, placement, on_selector_call, rules):
        if seed != block_seed or placement != len(captures) or not 0 <= placement < 6:
            raise ValueError("unexpected game before capture")

        def play(record):
            selectors, actions, completions = Counter(), Counter(), []

            def selected(seat):
                selectors[seat] += 1
                on_selector_call(seat)

            wrapped = {
                s: executor._CountingPolicy(p, actions, s, record)
                for s, p in policies.items()
            }
            match, captured = capture_live_draw_hanchan(
                wrapped,
                seed=seed,
                placement=placement,
                rules=rules,
                on_selector_call=selected,
                on_round_evidence_complete=completions.append,
            )
            cap = paired_run.HanchanCapture(
                match,
                seed,
                placement,
                seat_assignments(plan, placement),
                tuple(selectors[s] for s in Seat),
                tuple(actions[s] for s in Seat),
                tuple(completions),
            )
            return cap, captured

        return observed_game(placement, play)

    receipt = None
    if arm == "capture":
        with t.phase("paired_store_and_checks"):
            receipt = produce(
                directory / "paired", plan, role, with_capture
            ).manifest_sha256
    else:
        for placement in range(6):
            task = executor.HanchanTask(
                seed, placement, candidate, incumbent, str(wheel)
            )

            def normal(record, task=task):
                return executor.play_task(task, on_action=record), None

            observed_game(placement, normal)
    with t.phase("common_store_and_checks"):
        records = write_kyoku_records(
            directory / "raw",
            captures,
            producer_revision=plan.revision("arena"),
            event_facts_required=True,
            bindings=RecordBindings(
                plan.sha256, file_digest(root / "environment.json")
            ),
        )
    return dict(
        witness=identities,
        common_digest=records.manifest_sha256,
        paired_digest=receipt,
        shape=shape.summary(),
        stored_bytes=tree_bytes(directory),
    )


def verify_real(root, seed, arm, receipt):
    plan = read_plan(root / "real.json", protocol_id=PROTOCOL)
    directory = root / f"{seed}-{arm}"
    records = read_kyoku_records(directory / "raw", event_facts_required=True)
    require_bindings(
        records, RecordBindings(plan.sha256, file_digest(root / "environment.json"))
    )
    verify_schedule(
        records.hanchans,
        [ExpectedHanchan(seed, p, seat_assignments(plan, p)) for p in range(6)],
    )
    if (
        records.manifest_sha256 != receipt["common_digest"]
        or not records.event_fact_status.valid
    ):
        raise ValueError("raw readback mismatch")
    if arm == "capture":
        paired = paired_run.read_paired_split(directory / "paired", plan)
        if (
            paired.manifest_sha256 != receipt["paired_digest"]
            or paired.rows != records.hanchans
            or paired.role != (TRAIN if seed == SEEDS[0] else EVAL)
        ):
            raise ValueError("paired/common readback mismatch")
    return {"verified": 6}


def compare_real(left, right):
    if (
        len(left["witness"]) != 6
        or left["witness"] != right["witness"]
        or left["common_digest"] != right["common_digest"]
    ):
        raise ValueError("normal and capture witnesses or objective records differ")
    return {"matched": 6}


def synth_setup(root, n, rev):
    directory = root / f"synth-{n}"
    directory.mkdir()
    training = 20 if n == 240 else 2
    plan_at(
        directory / "plan",
        rev,
        range(BASE, BASE + training),
        range(BASE + 100, BASE + 100 + n // 6),
    )
    return {
        "planned_hanchans": n,
        "synthetic_train_blocks": training,
        "plan": file_digest(directory / "plan"),
    }


def synth_stage(root, n, op, t, receipt=None):
    from lisjong_arena.draw_correction import analysis, kappa

    d = root / f"synth-{n}"
    plan = read_plan(d / "plan", protocol_id=PROTOCOL)
    if op.startswith("make-"):
        role = TRAIN if op == "make-train" else EVAL
        made = produce(d / role, plan, role, synthetic_capture)
        return dict(
            manifest=made.manifest_sha256,
            rows=made.capture_rows,
            stored_bytes=tree_bytes(d / role),
        )
    if op == "shape":
        split = paired_run.read_paired_split(d / EVAL, plan)
        shape = Shape()
        for row in split.capture.records:
            shape.add(row.pre_draw)
        return shape.summary()

    # Inspect production entry points without counting nested reads/joins twice.
    def timed(fn, label):
        def measured(*args, **kwargs):
            with t.phase(label):
                return fn(*args, **kwargs)

        return measured

    module = kappa if op == "freeze" else analysis
    with (
        patch.object(
            module, "read_paired_split", timed(paired_run.read_paired_split, "read")
        ),
        patch.object(module, "join_paired", timed(join_paired, "join_v1")),
    ):
        if op == "freeze":
            with t.phase("fit_freeze"):
                frozen = freeze_kappa(
                    d / "kappa",
                    plan_path=d / "plan",
                    train_path=d / TRAIN,
                    protocol_id=PROTOCOL,
                )
            if frozen.estimate.kappa <= 0:
                raise ValueError("degenerate synthetic TRAIN")
            return {
                "frozen": frozen.sha256,
                "manifest": frozen.train_paired_manifest_sha256,
            }
        if n == 6:
            split = module.read_paired_split(d / EVAL, plan)
            joined = module.join_paired(split)
            if len(joined.blocks) != 1:
                raise ValueError("expected one block")
            return {
                "joined": 1,
                "manifest": split.manifest_sha256,
                "contrast_digest": digest_of(joined.blocks),
            }
        # Small EVAL is a read/join/analysis timing. Only N=240 measures full CI.
        count = 10_000 if n == 240 else 1
        with t.phase("analyze"):
            result = analyze_correction(
                plan_path=d / "plan",
                evaluation_path=d / EVAL,
                frozen_path=d / "kappa",
                frozen_sha256=receipt["frozen"],
                bootstrap_resamples=count,
                bootstrap_seed=13401,
                protocol_id=PROTOCOL,
            )
        complete = result["bootstrap"]["status"] == CI_ESTABLISHED
        if n == 240 and not complete:
            raise ValueError("full bootstrap did not complete")
        if n == 240 and result["ratio"]["r_exact"] in (None, "0/1"):
            raise ValueError("degenerate adjusted synthetic EVAL")
        return {
            "summary_sha256": digest_of(result),
            "completed_resamples": count if complete else 0,
            "manifest": result["evaluation_paired_manifest_sha256"],
            "blocks": result["k"],
        }


def execute(root, stage, head, wheel, receipts):
    op, arg, arm = stage
    t = Timings()
    import _lisjong_native  # noqa: F401

    calls = native_call_count()
    if op == "environment":
        rev, env = runtime(head, wheel)
        put(root / "environment.json", env)
        plan = plan_at(root / "real.json", rev, [SEEDS[0]], [SEEDS[1]])
        result = {
            "environment": file_digest(root / "environment.json"),
            "machine": machine_document(),
            "provenance": env,
            "plan": plan.sha256,
        }
    elif op == "real":
        with t.phase("environment"):
            _, live = runtime(head, wheel)
            if live != json.loads((root / "environment.json").read_bytes()):
                raise ValueError("live worker environment differs")
        result = real_block(root, arg, arm, wheel, t, receipts["environment-0-"])
    elif op == "verify-real":
        result = verify_real(root, arg, arm, receipts[f"real-{arg}-{arm}"])
    elif op == "compare":
        result = compare_real(
            receipts[f"real-{arg}-normal"], receipts[f"real-{arg}-capture"]
        )
    elif op == "setup":
        result = synth_setup(
            root, arg, dict(arena=head, engine=ENGINE, lisjong=LISJONG)
        )
    else:
        if (
            file_digest(root / f"synth-{arg}" / "plan")
            != receipts[f"setup-{arg}-"]["plan"]
        ):
            raise ValueError("synthetic plan receipt mismatch")
        result = synth_stage(root, arg, op, t, receipts.get(f"freeze-{arg}-"))
        if (
            op == "freeze"
            and result["manifest"] != receipts[f"make-train-{arg}-"]["manifest"]
        ):
            raise ValueError("synthetic TRAIN receipt mismatch")
        if (
            op in ("analyze", "verify")
            and result["manifest"] != receipts[f"make-eval-{arg}-"]["manifest"]
        ):
            raise ValueError("synthetic input receipt mismatch")
        if op == "verify" and result != receipts[f"analyze-{arg}-"]:
            raise ValueError("independent synthetic analysis mismatch")
    return result, t.rows, native_call_count() - calls
