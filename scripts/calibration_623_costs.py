"""Conditional cost projections from a *complete* #623 engineering workload."""

from statistics import mean

K0 = 574
PILOT_HOURS = 12


def max_blocks(baseline, variable, fixed):
    """Enumerate whole blocks to avoid rounding the joint boundary twice."""
    limits = {"save20": baseline * 0.8, "cap60": 60, "both": min(60, baseline * 0.8)}
    bounds = {}
    for name, limit in limits.items():
        blocks = max(
            (k for k in range(1, K0 + 1) if fixed + k * variable <= limit), default=0
        )
        bounds[name] = dict(
            maximum_blocks=blocks,
            minimum_reduction=None if blocks == 0 else 1 - blocks / K0,
            beyond_observed_40_blocks=blocks > 40,
        )
    return bounds


def project(stages):
    table = {tuple(row["stage"]): row for row in stages}

    def hours(op, n, arm=""):
        return table[(op, n, arm)]["cpu"] / 3600

    def phase(op, n, name, arm=""):
        return table[(op, n, arm)]["exclusive"][name]["cpu"] / 3600

    arms = {}
    for arm in ("normal", "capture"):
        costs = []
        for seed in (591000, 591001):
            total = hours("real", seed, arm) + hours("verify-real", seed, arm)
            if arm == "capture":
                total -= phase("real", seed, "shape_profile", arm)
            costs.append(total)
        arms[arm] = costs
    # Fit/freeze on 20 blocks. EVAL-40 full analyze and independent verify each
    # include read+join. Those parts are variable, the remaining cost is held
    # at the observed K=40 solely for this scenario. Report this separately.
    read_join = sum(
        phase(op, 240, name)
        for op in ("analyze", "verify")
        for name in ("read", "join_v1")
    )
    analysis_fixed = sum(hours(op, 240) for op in ("analyze", "verify")) - read_join
    scenarios = []
    for name, c0, c1, scale in (
        ("central", mean(arms["normal"]), mean(arms["capture"]), 1),
        ("favourable", 1.25 * max(arms["normal"]), 0.8 * min(arms["capture"]), 0.8),
        ("unfavourable", 0.8 * min(arms["normal"]), 1.25 * max(arms["capture"]), 1.25),
    ):
        train = 20 * c1 + scale * hours("freeze", 240)
        variable = c1 + scale * read_join / 40
        for m in (1, 3, 5):
            fixed = PILOT_HOURS / m + train + scale * analysis_fixed
            scenarios.append(
                dict(
                    sensitivity=name,
                    comparisons=m,
                    baseline_hours=K0 * c0,
                    training_hours=train,
                    initial_share_hours=PILOT_HOURS / m,
                    variable_hours_per_block=variable,
                    bootstrap_and_process_hours=scale * analysis_fixed,
                    bounds=max_blocks(K0 * c0, variable, fixed),
                )
            )
    return dict(
        kind="conditional extrapolation; future full comparison costs not established",
        measured_producer_and_verify_hours=arms,
        scenarios=scenarios,
        projected_pilot_after_calibration_hours=60 * mean(arms["capture"])
        + hours("freeze", 240)
        + sum(hours(op, 240) for op in ("analyze", "verify")),
        historical_normal_hours_per_block=0.125,
        pilot_hours_assumption=PILOT_HOURS,
        bootstrap_cost_fixed_at_40_blocks=True,
    )
