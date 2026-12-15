"""#645 development-only plan, engine AABB run and readback."""

import argparse
import re
import subprocess
import sys
from collections import Counter
from math import ceil, isfinite
from pathlib import Path
from statistics import mean, stdev

from lisjong.belief.canonical_axes import tile_type_index
from lisjong.policy_contract.action import ChiAction, DiscardAction

from lisjong_arena import seed_registry
from lisjong_arena._artifact_io import (
    canonical_json_text,
    expect_int,
    expect_list,
    expect_object,
    parse_json_text,
    read_json_document,
    staged_artifact_directory,
    write_new_artifact_file,
)
from lisjong_arena._execution_safety import (
    _git_output,
    require_clean_arena_head,
    require_merged_arena_revision,
    require_new_artifact_destinations,
)
from lisjong_arena.overall_champion_aabb.lock import document_identity

from .call_value_shadow_worker import (
    CANCELLATIONS,
    CANCELLED_PRIORITY_CALL,
    ESTABLISHED,
    decode_action,
)
from .executor import HanchanTask, run_tasks
from .kyoku_record import ExpectedHanchan, SeatAssignment, verify_schedule
from .lock import require_allocated_seeds
from .protocol import (
    POPULATION_PREFIX,
    PROTOCOL_DIGEST,
    RULES_DIGEST,
    placement_schedule,
    require_hex,
    require_seeds,
)
from .record_store import (
    KyokuRecordStream,
    RecordBindings,
    read_kyoku_records,
    require_bindings,
)
from .rr_402_worker import (
    CALL_TYPES,
    ENGINE_REVISION,
    LISJONG_REVISION,
    PARENT_REVISION,
    POLICY_IDENTITIES,
    WHEEL_SHA256,
    environment_document,
    play_402,
)
from .secondary_metrics import summarize_secondary_metrics
from .statistics import block_totals

OWNER = "lisbun/lisjong-arena#645"
POPULATION = f"{POPULATION_PREFIX}rr-402-645"
SPLIT = "DEVELOPMENT-CONFIRM"
REHEARSAL = (591000, 591001)
MEASUREMENT_K = 24
TIMEOUT = 600
TOTAL_SECONDS = 14_400
MEASUREMENT_SECONDS = 12_400
RECOVERY_SECONDS = 100
SCHEMA = "arena-rr-402-hanchan-development-plan-v2"
ARENA_REMOTE = "https://github.com/lisbun/lisjong-arena.git"
AUTHORITY_REF = "refs/heads/seed-registry"
MAIN_REF = "refs/heads/main"
PLAN_FIXED = {
    "schema": SCHEMA,
    "owner": OWNER,
    "kind": "DEVELOPMENT",
    "policies": {
        role: POLICY_IDENTITIES[key] for role, key in (("A", "402"), ("B", "rr"))
    },
    "lisjong_revision": LISJONG_REVISION,
    "parent_rr_revision": PARENT_REVISION,
    "engine_revision": ENGINE_REVISION,
    "protocol_digest": PROTOCOL_DIGEST,
    "rules_digest": RULES_DIGEST,
    "timeout_seconds": TIMEOUT,
    "workers": 1,
}
_PLAN_KEYS = set(PLAN_FIXED) | {
    "allocation",
    "approval",
    "arena_revision",
    "authority_commit",
    "environment",
    "mode",
    "output",
    "seeds",
    "wheel",
    "schedule_digest",
    "digest",
}
_RUN_KEYS = {"raw", "observations.json", "summary.json"}
_MODULE = "lisjong_arena.heuristic_candidate_engine_aabb.rr_402_development"
_APPROVAL = re.compile(
    r"https://github\.com/lisbun/lisjong-arena/issues/645#issuecomment-[0-9]+"
)


def parse_plan(document: object) -> dict:
    plan = expect_object(document, _PLAN_KEYS, "#645 plan")
    if any(plan[k] != v for k, v in PLAN_FIXED.items()):
        raise ValueError("#645 plan identity changed")
    mode, seeds = plan["mode"], plan["seeds"]
    if mode == "rehearsal":
        if (
            seeds != list(REHEARSAL)
            or plan["allocation"] is not None
            or plan["authority_commit"] is not None
        ):
            raise ValueError("#645 rehearsal must use only the two known #591 seeds")
    elif mode == "measurement":
        ordered = require_seeds(seeds)
        if (
            len(ordered) != MEASUREMENT_K
            or ordered != tuple(sorted(ordered))
            or set(ordered).intersection(REHEARSAL)
        ):
            raise ValueError("#645 measurement needs 24 fresh development blocks")
        require_hex(plan["authority_commit"], 40, "authority commit")
        seed_registry.validate_binding_shape(plan["allocation"], seeds=ordered)
    else:
        raise ValueError("unknown #645 plan mode")
    if not isinstance(plan["approval"], str) or not _APPROVAL.fullmatch(
        plan["approval"]
    ):
        raise ValueError("#645 plan needs the user's recorded approval URL")
    require_hex(plan["arena_revision"], 40, "Arena revision")
    output = Path(plan["output"])
    if not output.is_absolute() or output.suffix != ".pending":
        raise ValueError("#645 run requires an absolute .pending output path")
    environment = plan["environment"]
    provenance = environment["provenance"]
    if (
        provenance["execution_environment"] != "lisjong-engine"
        or provenance["lisjong_arena_revision"] != plan["arena_revision"]
        or provenance["lisjong_revision"] != LISJONG_REVISION
        or provenance["lisjong_engine_revision"] != ENGINE_REVISION
        or environment["wheel"]["sha256"] != WHEEL_SHA256
        or environment["backend"] != "rust"
        or environment["native_api"] != 3
        or environment["scoring_api"] != 1
        or not Path(plan["wheel"]).is_absolute()
        or Path(plan["wheel"]).name != environment["wheel"]["name"]
    ):
        raise ValueError("#645 plan environment provenance mismatch")
    if plan["schedule_digest"] != document_identity(
        {"hanchans": placement_schedule(seeds)}
    ):
        raise ValueError("#645 schedule differs from the plan")
    if (
        document_identity({k: v for k, v in plan.items() if k != "digest"})
        != plan["digest"]
    ):
        raise ValueError("#645 plan digest mismatch")
    return plan


def assemble_plan(
    *,
    mode,
    seeds,
    binding,
    approval,
    arena_revision,
    environment,
    wheel,
    output,
    authority_commit=None,
):
    payload = {
        **PLAN_FIXED,
        "policies": dict(PLAN_FIXED["policies"]),
        "mode": mode,
        "seeds": list(seeds),
        "allocation": binding,
        "authority_commit": authority_commit,
        "approval": approval,
        "arena_revision": arena_revision,
        "environment": environment,
        "wheel": str(wheel),
        "output": str(output),
        "schedule_digest": document_identity({"hanchans": placement_schedule(seeds)}),
    }
    return parse_plan({**payload, "digest": document_identity(payload)})


def _load_plan(path: Path, expected_digest: str) -> dict:
    plan = parse_plan(read_json_document(path))
    if plan["digest"] != expected_digest:
        raise ValueError("#645 plan differs from the approved target digest")
    return plan


def _check_allocation(plan: dict, ledger_path: Path | None) -> None:
    if plan["mode"] == "measurement":
        if ledger_path is None:
            raise ValueError("#645 requires the approved registry authority snapshot")
        binding = plan["allocation"]
        ledger = seed_registry.load_ledger(ledger_path)
        require_allocated_seeds(
            ledger,
            binding,
            tuple(plan["seeds"]),
            owner_issue=OWNER,
            population=POPULATION,
            split=SPLIT,
        )
        record = seed_registry.find_allocation(ledger, binding["allocation_identity"])
        if record["state"] != "RESERVED":
            raise ValueError("#645 measurement requires a RESERVED allocation")
        if record["arena_revision"] != plan["arena_revision"]:
            raise ValueError("#645 allocation Arena revision differs from the plan")
        if seed_registry.ledger_revision(ledger) != binding["ledger_revision"]:
            raise ValueError("#645 ledger differs from the plan's authority snapshot")
        refs = {
            name: revision
            for revision, name in (
                line.split()
                for line in _git_output(
                    "ls-remote", "--exit-code", ARENA_REMOTE, MAIN_REF, AUTHORITY_REF
                ).splitlines()
            )
        }
        if refs.get(AUTHORITY_REF) != plan["authority_commit"]:
            raise ValueError("#645 authority snapshot is no longer the live tip")
        main = require_hex(refs.get(MAIN_REF), 40, "live main revision")
        require_merged_arena_revision(plan["arena_revision"], branch=main)
        canonical = parse_json_text(
            _git_output(
                "show", f"{plan['authority_commit']}:src/lisjong_arena/seed-ledger.json"
            )
        )
        if seed_registry.ledger_revision(canonical) != binding["ledger_revision"]:
            raise ValueError("#645 local snapshot differs from the authority commit")
    elif ledger_path is not None:
        raise ValueError("#645 rehearsal does not use a seed ledger")


def _bindings(plan):
    return RecordBindings(plan["digest"], document_identity(plan["environment"]))


def _read_observations(plan, records, directory):
    document = expect_object(
        read_json_document(directory / "observations.json"),
        {"schema", "plan_digest", "raw_manifest", "hanchans"},
        "#645 observations",
    )
    if (
        document["schema"] != "arena-rr-402-hanchan-observations-v1"
        or document["plan_digest"] != plan["digest"]
        or document["raw_manifest"] != records.manifest_sha256
    ):
        raise ValueError("#645 observations do not bind the plan and raw records")
    return document


def _counts(values, label):
    values = expect_list(values, label)
    if len(values) != 4 or any(expect_int(x, label) < 0 for x in values):
        raise ValueError(f"invalid 4-seat counts: {label}")
    return values


def _analysis(values, label):
    if (
        expect_int(values["unseen"], label) < 2
        or expect_int(values["minimum_ron"], label) <= 0
    ):
        raise ValueError("#645 invalid AI analysis payload")


def _tile_key(tile):
    return tile_type_index(tile.tile_type), tile.is_red


def _matches_call(fact, call):
    return (
        fact["from_seat"] == int(call.target)
        and fact["meld_type"] == ("chi" if isinstance(call, ChiAction) else "pon")
        and (fact["called_tile"]["tile_type"], fact["called_tile"]["is_red"])
        == _tile_key(call.called_tile)
        and Counter((tile["tile_type"], tile["is_red"]) for tile in fact["tiles"])
        == Counter(_tile_key(tile) for tile in (*call.consumed_tiles, call.called_tile))
    )


def _observed_call(proposal, facts, hanchan, round_index, last_decision, decisions):
    proposal = expect_object(
        proposal,
        {
            "actor",
            "source_order",
            "decision",
            "call",
            "planned_discard",
            "proposal_analysis",
            "resolution",
            "post",
        },
        "#402 proposal",
    )
    actor = expect_int(proposal["actor"], "actor")
    if not 0 <= actor < 4 or hanchan["seats"][actor]["role"] != "A":
        raise ValueError("#402 proposal belongs to a non-candidate seat")
    order = expect_int(proposal["source_order"], "source order")
    ordinal = expect_int(proposal["decision"], "decision ordinal")
    key = (actor, round_index, order)
    if order < 0 or not last_decision[actor] < ordinal <= decisions[actor]:
        raise ValueError("#402 proposal identity is invalid or repeated")
    last_decision[actor] = ordinal
    call = decode_action(proposal["call"])
    planned = decode_action(proposal["planned_discard"])
    if (
        not isinstance(call, CALL_TYPES)
        or not isinstance(planned, DiscardAction)
        or call.actor != actor
        or planned.actor != actor
        or planned.tsumogiri
    ):
        raise ValueError("#402 proposal has invalid actions")
    _analysis(
        expect_object(
            proposal["proposal_analysis"],
            {"unseen", "minimum_ron"},
            "proposal analysis",
        ),
        "proposal analysis",
    )
    called = [
        f
        for f in facts
        if f["type"] == "meld_called" and f["called_discard_order"] == order
    ]
    own_meld = len(called) == 1 and called[0]["seat"] == actor
    status, post = proposal["resolution"], proposal["post"]
    if status == ESTABLISHED:
        if not own_meld or not _matches_call(called[0]["meld"], call):
            raise ValueError("#402 applied call differs from the public called meld")
        post = expect_object(
            post, {"discard", "discard_order", "unseen", "minimum_ron"}, "post-call"
        )
        applied = decode_action(post["discard"])
        if (
            not isinstance(applied, DiscardAction)
            or applied.actor != actor
            or applied.tsumogiri
            or expect_int(post["discard_order"], "applied order") != order + 1
        ):
            raise ValueError("#402 applied discard identity differs from the proposal")
        _analysis(post, "post-call analysis")
    elif (
        status not in CANCELLATIONS
        or post is not None
        or own_meld
        or (status == CANCELLED_PRIORITY_CALL and len(called) != 1)
        or (status != CANCELLED_PRIORITY_CALL and called)
    ):
        raise ValueError("#402 cancellation conflicts with the public record")
    return key, status, "chi" if isinstance(call, ChiAction) else "pon"


def _mechanism(observations, records):
    rows = expect_list(observations["hanchans"], "#645 observation rows")
    totals = Counter()
    blocks = set()
    for row, hanchan, events in zip(
        rows, records.hanchans, records.event_facts, strict=True
    ):
        row = expect_object(
            row,
            {
                "seed",
                "placement",
                "windows",
                "parent_passes",
                "decisions",
                "rounds",
                "wall_seconds",
                "peak_rss_kib",
            },
            "#645 observation row",
        )
        if (row["seed"], row["placement"]) != (hanchan["seed"], hanchan["placement"]):
            raise ValueError(
                "#645 observation row does not match the ordered raw schedule"
            )
        windows = _counts(row["windows"], "response windows")
        passes = _counts(row["parent_passes"], "RR passes")
        decisions = _counts(row["decisions"], "decisions")
        for seat, assignment in enumerate(hanchan["seats"]):
            if assignment["role"] == "A":
                if (
                    not 0
                    <= passes[seat]
                    <= windows[seat]
                    <= decisions[seat]
                    == hanchan["policy_call_counts"][seat]
                ):
                    raise ValueError(
                        "#645 candidate decision counts conflict with objective counts"
                    )
            elif windows[seat] or passes[seat] or decisions[seat]:
                raise ValueError("#645 incumbent must not carry candidate observations")
        last_decision = [0] * 4
        seat_kyokus = set()
        applied_seat_kyokus = set()
        keys = set()
        by_seat = Counter()
        if (
            type(row["wall_seconds"]) is not float
            or row["wall_seconds"] < 0
            or (
                row["peak_rss_kib"] is not None
                and expect_int(row["peak_rss_kib"], "peak RSS") <= 0
            )
        ):
            raise ValueError("#645 invalid observation timing or peak RSS")
        rounds = expect_list(row["rounds"], "#645 observation rounds")
        for index, (proposals, kyoku) in enumerate(
            zip(rounds, events["kyokus"], strict=True)
        ):
            for proposal in expect_list(proposals, "round proposals"):
                key, status, kind = _observed_call(
                    proposal, kyoku["facts"], hanchan, index, last_decision, decisions
                )
                seat, _, _ = key
                if key in keys:
                    raise ValueError("#645 repeated proposal for the same seat/discard")
                keys.add(key)
                by_seat[seat] += 1
                seat_kyokus.add((seat, index))
                totals[status] += 1
                totals[kind] += 1
                if status == ESTABLISHED:
                    blocks.add(row["seed"])
                    applied_seat_kyokus.add((seat, index))
                    totals["planned_discard_changed"] += (
                        proposal["planned_discard"] != proposal["post"]["discard"]
                    )
        if any(by_seat[seat] > passes[seat] for seat in range(4)):
            raise ValueError("#645 proposal count exceeds RR passes")
        totals["proposed"] += len(keys)
        totals["response_windows"] += sum(windows)
        totals["rr_passes"] += sum(passes)
        totals["candidate_decisions"] += sum(decisions)
        totals["candidate_seat_hanchans"] += 2
        totals["candidate_seat_kyokus"] += 2 * len(events["kyokus"])
        totals["proposal_seat_kyokus"] += len(seat_kyokus)
        totals["applied_seat_kyokus"] += len(applied_seat_kyokus)
        totals["proposal_seat_hanchans"] += len(by_seat)
        totals["applied_seat_hanchans"] += len(
            {seat for seat, _ in applied_seat_kyokus}
        )
    return {
        **{key: totals[key] for key in (*CANCELLATIONS, ESTABLISHED, "chi", "pon")},
        **totals,
        "worker_confirmed_yaku_tenpai_after_applied_discard": totals[ESTABLISHED],
        "applied_blocks": sorted(blocks),
    }


def _summary(plan, records, observations):
    require_bindings(records, _bindings(plan))
    if (
        records.producer_revision != plan["arena_revision"]
        or not records.event_fact_status.valid
    ):
        raise ValueError(
            "#645 raw has an invalid revision or incomplete event evidence"
        )
    verify_schedule(
        records.hanchans,
        [
            ExpectedHanchan(
                item["seed"],
                item["placement"],
                tuple(
                    SeatAssignment(role, PLAN_FIXED["policies"][role])
                    for role in item["roles"]
                ),
            )
            for item in placement_schedule(plan["seeds"])
        ],
    )
    mechanism = _mechanism(observations, records)
    measurement = plan["mode"] == "measurement"
    result = {
        "schema": "arena-rr-402-hanchan-development-summary-v2",
        "plan_digest": plan["digest"],
        "observations_digest": document_identity(observations),
        "hanchans": len(records.hanchans),
        "mechanism": mechanism,
    }
    if measurement:
        blocks = block_totals(records.hanchans)
        values = [block["difference_internal"] / 120 for block in blocks]
        result.update(
            blocks=blocks,
            mean_pt=mean(values),
            sample_sd_pt=stdev(values),
            secondary_metrics=summarize_secondary_metrics(records),
            follow_up=(
                "REVIEW-COST"
                if len(mechanism["applied_blocks"]) >= 5
                else "HOLD-STANDALONE"
            ),
        )
    else:
        task_wall = Counter()
        for row in observations["hanchans"]:
            task_wall[row["seed"]] += row["wall_seconds"]
        result["block_task_wall_seconds"] = [task_wall[seed] for seed in plan["seeds"]]
    return result


def run(
    plan: dict,
    output: Path,
    ledger_path: Path | None,
    *,
    verify_stage,
    execute=run_tasks,
) -> str:
    plan = parse_plan(plan)
    if output.resolve() != Path(plan["output"]):
        raise ValueError("#645 run output path differs from the plan")
    require_new_artifact_destinations({"output": output}, required_names=("output",))
    if require_clean_arena_head() != plan["arena_revision"]:
        raise ValueError("#645 requires the approved clean Arena checkout")
    if environment_document(Path(plan["wheel"])) != plan["environment"]:
        raise ValueError("#645 live environment differs from the plan")
    _check_allocation(plan, ledger_path)
    # A failed attempt stays closed, even if the worker or verifier was killed.
    write_new_artifact_file(
        output.with_name(f".{output.name}.attempt.json"),
        canonical_json_text({"plan_digest": plan["digest"]}),
    )
    # Read only. An authority mismatch while starting the run stops the run.
    tasks = [
        HanchanTask(
            row["seed"],
            row["placement"],
            {"selection": "402"},
            {"selection": "rr"},
            plan["wheel"],
        )
        for row in placement_schedule(plan["seeds"])
    ]
    rows = []
    with staged_artifact_directory(output) as staging:
        stream = KyokuRecordStream(
            staging / "raw",
            producer_revision=plan["arena_revision"],
            event_facts_required=True,
            bindings=_bindings(plan),
        )

        def accept(item):
            stream.append(stream.project(item.capture))
            rows.append(
                {
                    **item.policy_analysis,
                    "wall_seconds": item.wall_seconds,
                    "peak_rss_kib": item.peak_rss_kib,
                }
            )

        try:
            execute(
                tasks,
                key_fields=("placement",),
                timeout_seconds=TIMEOUT,
                expected_environment=plan["environment"],
                play=play_402,
                on_executed=accept,
                retain_results=False,
                on_hanchan=lambda done, total: print(
                    f"hanchan {done}/{total}", flush=True
                ),
            )
            records = stream.finish()
        finally:
            stream.close()
        observations = {
            "schema": "arena-rr-402-hanchan-observations-v1",
            "plan_digest": plan["digest"],
            "raw_manifest": records.manifest_sha256,
            "hanchans": rows,
        }
        write_new_artifact_file(
            staging / "observations.json", canonical_json_text(observations)
        )
        readback = _read_observations(plan, records, staging)
        summary = _summary(plan, records, readback)
        write_new_artifact_file(staging / "summary.json", canonical_json_text(summary))
        receipt = document_identity(summary)
        if verify_stage(staging, receipt) != receipt:
            raise ValueError("#645 independent verifier did not return the run receipt")
    return receipt


def verify(plan: dict, output: Path, expected_summary_digest: str) -> str:
    plan = parse_plan(plan)
    if {entry.name for entry in output.iterdir()} != _RUN_KEYS:
        raise ValueError("#645 output has missing or extra files")
    records = read_kyoku_records(output / "raw", event_facts_required=True)
    rederived = _summary(plan, records, _read_observations(plan, records, output))
    if read_json_document(output / "summary.json") != rederived:
        raise ValueError("#645 summary differs from readback")
    actual_digest = document_identity(rederived)
    if actual_digest != expected_summary_digest:
        raise ValueError(
            "#645 summary differs from the separately recorded run receipt"
        )
    return actual_digest


def _verify_separately(
    plan_path: Path, digest: str, staging: Path, receipt: str
) -> str:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            _MODULE,
            "verify",
            "--plan",
            str(plan_path),
            "--digest",
            digest,
            "--output",
            str(staging),
            "--summary-digest",
            receipt,
        ],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
    ).stdout.strip()


def measurement_budget(
    block_wall, *, rehearsal_wall, rehearsal_cpu, spent_wall, spent_cpu
):
    """Check total remaining time using the verified rehearsal and metered overhead."""
    if (
        len(block_wall) != len(REHEARSAL)
        or any(
            not isfinite(s) or s < 0
            for s in (*block_wall, rehearsal_wall, rehearsal_cpu, spent_wall, spent_cpu)
        )
        or rehearsal_wall < sum(block_wall)
        or not 0 < rehearsal_cpu <= spent_cpu
        or not 0 < rehearsal_wall <= spent_wall
        or not all(block_wall)
    ):
        raise ValueError("#645 missing or inconsistent timing and accounting evidence")
    overhead = rehearsal_wall - sum(block_wall)
    overhead_allowance = max(
        120, ceil(1.25 * MEASUREMENT_K / len(REHEARSAL) * overhead)
    )
    forecast = ceil(1.25 * MEASUREMENT_K * max(block_wall)) + overhead_allowance
    available = min(
        MEASUREMENT_SECONDS,
        TOTAL_SECONDS - RECOVERY_SECONDS - spent_wall,
        TOTAL_SECONDS - RECOVERY_SECONDS - spent_cpu,
    )
    return {
        "status": "WITHIN-BUDGET" if forecast <= available else "NOT-STARTED-BUDGET",
        "forecast_seconds": forecast,
        "available_seconds": available,
        "overhead_allowance_seconds": overhead_allowance,
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("plan")
    build.add_argument("--mode", choices=("rehearsal", "measurement"), required=True)
    build.add_argument("--wheel", type=Path, required=True)
    build.add_argument("--approval", required=True)
    build.add_argument("--output", type=Path, required=True)
    build.add_argument("--run-output", type=Path, required=True)
    build.add_argument("--ledger", type=Path)
    build.add_argument("--allocation")
    build.add_argument("--authority-commit")
    for name in ("run", "verify", "budget"):
        action = commands.add_parser(name)
        action.add_argument("--plan", type=Path, required=True)
        action.add_argument("--digest", required=True)
        action.add_argument("--output", type=Path, required=True)
        if name == "run":
            action.add_argument("--ledger", type=Path)
        else:
            action.add_argument("--summary-digest", required=True)
        if name == "budget":
            for source in ("rehearsal", "spent"):
                for resource in ("wall", "cpu"):
                    action.add_argument(
                        f"--{source}-{resource}", type=float, required=True
                    )
    args = parser.parse_args(argv)
    if args.command == "plan":
        binding = None
        seeds = REHEARSAL
        if args.mode == "measurement":
            if (
                args.ledger is None
                or args.allocation is None
                or args.authority_commit is None
            ):
                parser.error(
                    "measurement requires --ledger, --allocation and --authority-commit"
                )
            ledger = seed_registry.load_ledger(args.ledger)
            binding = seed_registry.allocation_binding(ledger, args.allocation)
            record = seed_registry.find_allocation(ledger, args.allocation)
            seeds = seed_registry.seeds_from_membership(record["seed_membership"])
        elif any(
            value is not None
            for value in (args.ledger, args.allocation, args.authority_commit)
        ):
            parser.error("rehearsal has no allocation")
        wheel = args.wheel.resolve(strict=True)
        plan = assemble_plan(
            mode=args.mode,
            seeds=seeds,
            binding=binding,
            approval=args.approval,
            arena_revision=require_clean_arena_head(),
            environment=environment_document(wheel),
            wheel=wheel,
            output=args.run_output.resolve(),
            authority_commit=args.authority_commit,
        )
        _check_allocation(plan, args.ledger)
        write_new_artifact_file(args.output, canonical_json_text(plan))
        print(plan["digest"])
    else:
        plan = _load_plan(args.plan, args.digest)
        if args.command == "run":

            def check_stage(staging, receipt):
                return _verify_separately(args.plan, args.digest, staging, receipt)

            print(run(plan, args.output, args.ledger, verify_stage=check_stage))
        elif args.command == "verify":
            print(verify(plan, args.output, args.summary_digest))
        else:
            if plan["mode"] != "rehearsal":
                parser.error("budget requires the accepted rehearsal")
            if args.output.resolve() != Path(plan["output"]).with_suffix(""):
                parser.error(
                    "budget requires the accepted directory beside the pending run"
                )
            verify(plan, args.output, args.summary_digest)
            summary = read_json_document(args.output / "summary.json")
            if document_identity(summary) != args.summary_digest:
                raise ValueError("#645 rehearsal summary changed after verification")
            report = measurement_budget(
                summary["block_task_wall_seconds"],
                rehearsal_wall=args.rehearsal_wall,
                rehearsal_cpu=args.rehearsal_cpu,
                spent_wall=args.spent_wall,
                spent_cpu=args.spent_cpu,
            )
            print(canonical_json_text(report), end="")
            if report["status"] == "NOT-STARTED-BUDGET":
                raise SystemExit(1)


if __name__ == "__main__":
    main()
