"""Worker stages for the #625 points pilot, using the separate #623 science checkout."""

import hashlib
import json
import math
import random
import statistics
import time
from collections import Counter
from dataclasses import asdict
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from pilot_625_guard import GAME_SECONDS, boot, digest, put, require

ARENA = "45db57cb23f7f0418a2c3aad535680115480cdbf"
PROTOCOL = "arena-rr-champion-engine-aabb-draw-correction-points-v1"
DOMAIN = "lisjong-engine-project-standard-v1-hanchan-v1"
SIZES = {"TRAIN": 20, "EVAL": 40}


def plan_fields(lock):
    from calibration_623_stages import ENGINE, LISJONG, rr_points_participants

    return dict(
        participants=rr_points_participants(),
        minimum_blocks=20,
        revisions=dict(arena=ARENA, engine=ENGINE, lisjong=LISJONG),
        train_seeds=lock["TRAIN"]["seeds"],
        evaluation_seeds=lock["EVAL"]["seeds"],
        protocol_id=PROTOCOL,
    )


def check_allocations(lock):
    from lisjong_arena import seed_registry as registry

    path = Path(lock["ledger"])
    require(digest(path) == lock["ledger_sha256"], "live ledger snapshot digest")
    ledger = registry.load_ledger(path)
    used = set(lock["excluded_seeds"]) | {472005, 472006} | set(range(591000, 591500))
    for role, count in SIZES.items():
        spec = lock[role]
        seeds = spec["seeds"]
        require(
            len(seeds) == count
            and seeds == sorted(set(seeds))
            and not used.intersection(seeds),
            "wrong, overlapping or excluded split",
        )
        binding = spec["binding"]
        row = registry.require_allocation_binding(
            ledger,
            binding,
            seeds=seeds,
            owner_issue="lisbun/lisjong-arena#625",
            protocol=PROTOCOL,
            seed_domain=DOMAIN,
            population="pilot-625-" + role.lower(),
            split=role,
        )
        require(
            row["state"] == "RESERVED" and row["arena_revision"] == ARENA,
            "not a fresh reservation on the pinned Arena",
        )
        for other in ledger["allocations"]:
            if other["allocation_identity"] != row["allocation_identity"]:
                require(
                    not set(seeds).intersection(
                        registry.seeds_from_membership(other["seed_membership"])
                    ),
                    "cross-domain collision",
                )
        used.update(seeds)


def load_plan(lock):
    from lisjong_arena.draw_correction.plan import read_plan

    p = read_plan(Path(lock["plan"]), protocol_id=PROTOCOL)
    expected = plan_fields(lock)
    require(
        p.sha256 == lock["plan_sha256"]
        and p.minimum_blocks == 20
        and dict(p.revisions) == expected["revisions"]
        and dict(p.participants) == expected["participants"]
        and all(list(p.seeds(r)) == lock[r]["seeds"] for r in SIZES),
        "plan/authority/participants differ",
    )
    return p


def produce(lock, plan, role, env_sha):
    from calibration_623_stages import (
        _line,
        digest_of,
        executor,
        plain,
        seat_assignments,
        sources,
    )
    from lisjong_engine.seat import Seat

    from lisjong_arena.draw_correction import paired_run
    from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
        RecordBindings,
        write_kyoku_records,
    )

    raw = Path(lock["raw"])
    clock = Path(lock["evidence"]) / "game-clock"
    play = paired_run.capture_live_draw_hanchan
    block = []
    manifests = {}
    witnesses = []
    schedule = iter((s, p) for s in plan.seeds(role) for p in range(6))

    def observed(policies, *, seed, placement, on_selector_call, rules):
        require((seed, placement) == next(schedule), "unexpected capture order")
        selectors, decisions, rounds = Counter(), Counter(), []

        def selected(seat):
            selectors[seat] += 1
            on_selector_call(seat)

        actions = hashlib.sha256()

        def record(seat, action):
            actions.update(_line([plain(seat), plain(action)]))

        wrapped = {
            s: executor._CountingPolicy(policy, decisions, s, record)
            for s, policy in policies.items()
        }
        match, captured = play(
            wrapped,
            seed=seed,
            placement=placement,
            on_selector_call=selected,
            rules=rules,
            on_round_evidence_complete=rounds.append,
        )
        require(selectors == decisions, "selector/decision mismatch")
        block.append(
            paired_run.HanchanCapture(
                match,
                seed,
                placement,
                seat_assignments(plan, placement),
                tuple(selectors[s] for s in Seat),
                tuple(decisions[s] for s in Seat),
                tuple(rounds),
            )
        )
        cap = block[-1]
        witnesses.append(
            digest_of(
                (
                    seed,
                    placement,
                    match,
                    actions.hexdigest(),
                    cap.selector_call_counts,
                    cap.policy_call_counts,
                )
            )
        )
        if placement == 5:
            saved = write_kyoku_records(
                raw / f"common-{seed}",
                block,
                producer_revision=ARENA,
                bindings=RecordBindings(plan.sha256, env_sha),
                event_facts_required=True,
            )
            manifests[str(seed)] = saved.manifest_sha256
            block.clear()
        return match, captured

    run_one = paired_run._run_hanchan

    def timed_hanchan(*args, **kwargs):
        started = boot()
        put(clock, started, replace=True)
        result = run_one(*args, **kwargs)
        require(boot() - started < GAME_SECONDS, "hanchan deadline")
        put(clock, None, replace=True)
        return result

    with (
        patch.object(paired_run, "capture_live_draw_hanchan", observed),
        patch.object(paired_run, "_run_hanchan", timed_hanchan),
    ):
        receipt = paired_run.produce_paired_split(
            raw / role,
            plan,
            role,
            participants=sources(),
            access="private offline #625",
            retention="remove after independent verification, within seven days of stop",
        )
    require(next(schedule, None) is None and not block, "incomplete split")
    return {
        "paired": json.loads(json.dumps(asdict(receipt))),
        "common": manifests,
        "witness": witnesses,
    }


def verify_split(lock, plan, role, receipt, env_sha):
    from calibration_623_stages import (
        ExpectedHanchan,
        seat_assignments,
        verify_schedule,
    )

    from lisjong_arena.draw_correction.paired_run import verify_paired_split
    from lisjong_arena.heuristic_candidate_engine_aabb.record_store import (
        RecordBindings,
        read_kyoku_records,
        require_bindings,
    )
    from lisjong_arena.heuristic_candidate_engine_aabb.secondary_metrics import (
        summarize_secondary_metrics,
    )

    raw = Path(lock["raw"])
    split = raw / role
    observed = verify_paired_split(split, plan)
    require(
        json.loads(json.dumps(asdict(observed))) == receipt["paired"]
        and observed.role == role
        and observed.hanchans == 6 * SIZES[role],
        "received paired split mismatch",
    )
    differences, secondary = [], []
    extra_cpu = 0.0
    with (split / "results.jsonl").open(encoding="utf8") as stream:
        for seed in plan.seeds(role):
            records = read_kyoku_records(
                raw / f"common-{seed}", event_facts_required=True
            )
            require_bindings(records, RecordBindings(plan.sha256, env_sha))
            verify_schedule(
                records.hanchans,
                [ExpectedHanchan(seed, p, seat_assignments(plan, p)) for p in range(6)],
            )
            require(
                records.event_fact_status.valid
                and records.manifest_sha256 == receipt["common"][str(seed)],
                "common receipt",
            )
            totals = Counter()
            for row in records.hanchans:
                require(row == json.loads(next(stream)), "common/paired row mismatch")
                for seat, score in zip(row["seats"], row["final_score"], strict=True):
                    totals[seat["role"]] += score["final_points"]
            require(totals["A"] + totals["B"] == 0, "points sum")
            differences.append(str(Fraction(totals["A"] - totals["B"], 120)))
            diag_start = time.process_time()
            metrics = summarize_secondary_metrics(records)["kyoku_metrics"]
            secondary.append(
                {
                    name: metrics[kind][name]["per_seed"][0]
                    for kind, name in (
                        ("paired", "win_rate"),
                        ("paired", "deal_in_rate"),
                        ("conditional", "win_hand_points_per_win"),
                        ("conditional", "deal_in_hand_points_per_deal_in"),
                    )
                }
            )
            extra_cpu += time.process_time() - diag_start
        require(stream.readline() == "", "trailing paired results")
    return {"raw_d": differences, "secondary": secondary, "secondary_cpu": extra_cpu}


def diagnostics(blocks, kappa):
    ds = [b.d for b in blocks]
    xs = [b.x for b in blocks]
    delta = [-kappa * x for x in xs]
    adjusted = [d + c for d, c in zip(ds, delta, strict=True)]
    # One integer scale avoids Fraction addition inside the bootstrap.
    k = len(ds)
    scale = math.lcm(*(x.denominator for x in delta))
    scaled = [int(x * scale) for x in delta]
    rng = random.Random(13401)
    means = sorted(
        sum(scaled[rng.randrange(k)] for _ in range(k)) for _ in range(10000)
    )
    return {
        "mean_difference": str(statistics.mean(delta)),
        "mean_difference_ci": [str(Fraction(means[i], scale * k)) for i in (249, 9749)],
        "var_d": str(statistics.variance(ds)),
        "var_adjusted": str(statistics.variance(adjusted)),
        "sd_d": statistics.stdev(ds),
        "sd_adjusted": statistics.stdev(adjusted),
        "x_mean_min_max": list(map(str, (statistics.mean(xs), min(xs), max(xs)))),
    }


def secondary_by_role(rows):
    result = {}
    for name in rows[0]:
        result[name] = {}
        for role in ("A", "B"):
            entries = [row[name][role] for row in rows]
            numerator = sum(entry["numerator"] for entry in entries)
            denominator = sum(entry["denominator"] for entry in entries)
            if "rate" in entries[0]:
                value = statistics.mean(entry["rate"] for entry in entries)
            else:
                value = numerator / denominator if denominator else None
            result[name][role] = dict(
                numerator=numerator, denominator=denominator, value=value
            )
    return result


def economic_signal(summary, diag, comparable):
    interval = summary["bootstrap"]
    if (
        not comparable
        or not Fraction(diag["var_adjusted"])
        or interval["lower"] is None
        or interval["upper"] is None
    ):
        return "INCONCLUSIVE"
    if interval["upper"] < 201 / 574:
        return "GO"
    if interval["lower"] > 303 / 574:
        return "NO-GO"
    return "INCONCLUSIVE"


def stage(name, lock, receipts):
    from calibration_623_stages import runtime

    from lisjong_arena.draw_correction.analysis import analyze_correction
    from lisjong_arena.draw_correction.join import join_paired
    from lisjong_arena.draw_correction.kappa import (
        estimate_kappa,
        freeze_kappa,
        read_frozen_kappa,
    )
    from lisjong_arena.draw_correction.paired_run import read_paired_split

    plan = load_plan(lock)
    _, env = runtime(ARENA, Path(lock["wheel"]))
    from calibration_623_stages import digest_of

    env_sha = digest_of(env)
    check_allocations(lock)
    if name == "identity":
        return {"environment": env_sha}
    require(receipts["identity"]["environment"] == env_sha, "runtime changed")
    raw = Path(lock["raw"])
    kwargs = dict(plan_path=Path(lock["plan"]), protocol_id=PROTOCOL)
    frozen_path = raw / "frozen.json"
    if name in ("TRAIN", "EVAL"):
        if name == "EVAL":
            gate = receipts["refit"]
            require(
                Fraction(gate["kappa"]) > 0
                and gate["sha"] == digest(frozen_path)
                and receipts["freeze"]["sha"] == gate["sha"]
                and not (raw / "EVAL").exists(),
                "EVAL not released",
            )
        start = time.process_time()
        result = produce(lock, plan, name, env_sha)
        return {**result, "cpu": time.process_time() - start}
    if name in ("check-TRAIN", "check-EVAL"):
        role = name.split("-")[1]
        start = time.process_time()
        checked = verify_split(lock, plan, role, receipts[role], env_sha)
        return {**checked, "cpu": time.process_time() - start}
    train_digest = receipts["TRAIN"]["paired"]["manifest_sha256"]
    if name == "freeze":
        frozen = freeze_kappa(frozen_path, train_path=raw / "TRAIN", **kwargs)
        require(
            frozen.train_paired_manifest_sha256 == train_digest,
            "freeze used another TRAIN",
        )
        return {"sha": frozen.sha256, "train_manifest": train_digest}
    frozen = read_frozen_kappa(
        frozen_path, plan, expected_sha256=receipts["freeze"]["sha"]
    )
    require(
        frozen.train_paired_manifest_sha256 == train_digest, "unexpected frozen TRAIN"
    )
    if name == "refit":
        joined = join_paired(read_paired_split(raw / "TRAIN", plan))
        fit = estimate_kappa(plan, joined)
        require(
            joined.paired_manifest_sha256 == train_digest
            and fit == frozen.estimate
            and [str(b.d) for b in joined.blocks] == receipts["check-TRAIN"]["raw_d"],
            "independent TRAIN refit mismatch",
        )
        return {
            "sha": frozen.sha256,
            "kappa": str(fit.kappa),
            "branch": fit.branch,
            "status": fit.status,
            "covariance": str(fit.covariance),
            "variance": str(fit.variance),
        }
    require(name in ("analyze", "verify"), "unknown stage")
    summary = analyze_correction(
        frozen_path=frozen_path,
        frozen_sha256=receipts["freeze"]["sha"],
        evaluation_path=raw / "EVAL",
        bootstrap_resamples=10000,
        bootstrap_seed=13401,
        **kwargs,
    )
    expected = receipts["EVAL"]["paired"]["manifest_sha256"]
    require(summary["evaluation_paired_manifest_sha256"] == expected, "unexpected EVAL")
    joined = join_paired(read_paired_split(raw / "EVAL", plan))
    require(
        joined.paired_manifest_sha256 == expected
        and [str(b.d) for b in joined.blocks] == receipts["check-EVAL"]["raw_d"],
        "EVAL raw D mismatch",
    )
    diag = diagnostics(joined.blocks, frozen.estimate.kappa)
    gross = sum(
        receipts[key]["cpu"] for key in ("TRAIN", "EVAL", "check-TRAIN", "check-EVAL")
    )
    extra = sum(receipts[key]["secondary_cpu"] for key in ("check-TRAIN", "check-EVAL"))
    cost = (gross - extra) / (3600 * 60)
    comparable = 0.0721 * 0.75 * 0.988 <= cost <= 0.0721 * 1.25 * 1.042
    return {
        "summary": summary,
        "diagnostics": diag,
        "observed_capture_h_per_block": cost,
        "secondary_by_role": secondary_by_role(receipts["check-EVAL"]["secondary"]),
        "economic_signal_before_cost_reconciliation": economic_signal(
            summary, diag, comparable
        ),
    }
