"""#615: paired block noise of five KPIs from the stored lisjong#249 main comparison.

Retrospective DEVELOPMENT analysis.  Reads ONE stored file (the output of the fixed
``compare_249.py``), never plays or replays a game, and uses only the standard library.

Unit: one seed block.  For comparison ``a`` in (classical, wait) the block holds the
four pairs (candidate hanchan with focal seat k, control seat k) for k = 0..3.  The
single control hanchan of the seed is shared by the four pairs and by both comparisons,
so the 100 blocks of the two comparisons are not 200 independent samples.

KPIs per block (candidate minus control; rates are in percentage points)
  D                 sum_k (cand.units[k] - ctrl.units[k]) / 4 / 1000
  mean_rank         sum_k (cand.rank[k] - ctrl.rank[k]) / 4          (lower is better)
  win_rate          ratio of sums: WIN / seat-rounds, per side, then A - B
  deal_in_rate      ratio of sums: DEAL_IN / seat-rounds
  tenpai_at_draw    ratio of sums: DRAW_TENPAI / (DRAW_TENPAI + DRAW_NOTEN)

Everything is fail closed: any digest, coverage, schema, enum, finiteness or identity
violation stops the run without output.  The output is descriptive, not a strength claim.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import sys
import time
from pathlib import Path
from statistics import NormalDist

RETURN_POINTS = 30_000
BONUS = (50, 10, -10, -30)
SEAT_COUNT = 4
COMPARISONS = ("classical", "wait")
CONTROL = "control"
OUTCOMES = frozenset(
    {
        "WIN",
        "DEAL_IN",
        "TSUMO_BY_OTHER",
        "OTHER_RON",
        "DRAW_TENPAI",
        "DRAW_NOTEN",
        "ABORTIVE_DRAW",
    }
)
RECORD_KEYS = frozenset(
    {"seed", "phase", "arm", "focal", "elapsed_seconds", "final", "rounds", "seats"}
)
KPIS = ("D", "mean_rank", "win_rate", "deal_in_rate", "tenpai_at_draw")
SCALE = {
    "D": 1.0,
    "mean_rank": 1.0,
    "win_rate": 100.0,
    "deal_in_rate": 100.0,
    "tenpai_at_draw": 100.0,
}
UNIT = {
    "D": "pt",
    "mean_rank": "rank",
    "win_rate": "pt",
    "deal_in_rate": "pt",
    "tenpai_at_draw": "pt",
}
EFFECT_GRID = {
    "D": (0.5, 1.0, 2.0, 3.0),
    "mean_rank": (0.01, 0.02, 0.05),
    "win_rate": (0.1, 0.25, 0.5, 1.0),
    "deal_in_rate": (0.1, 0.25, 0.5, 1.0),
    "tenpai_at_draw": (0.1, 0.25, 0.5, 1.0),
}
BOOTSTRAP_REPS = 10_000
BOOTSTRAP_MIN_EFFECTIVE = 1_000
BOOTSTRAP_RNG_SEED = {"classical": 20261206, "wait": 20261207}
MAX_INPUT_BYTES = 64 * 1024 * 1024
WALL_LIMIT_SECONDS = 3600.0
HANCHAN_PER_BLOCK_ONE = 5
HANCHAN_PER_BLOCK_BOTH = 9
ASSUMED_CPU_SECONDS_PER_HANCHAN = (
    75.0  # #591 engine-AABB figure; other protocol, CPU seconds
)


class Stop(Exception):
    """A fail-closed stop: no output is written."""


# --------------------------------------------------------------------------- input


def _reject_constant(name):
    raise Stop(f"non-finite JSON constant {name}")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load_records(path: Path, expected_sha256: str):
    size = path.stat().st_size
    if size > MAX_INPUT_BYTES:
        raise Stop(f"input is {size} bytes, over the {MAX_INPUT_BYTES} byte limit")
    data = path.read_bytes()
    if len(data) != size or len(data) > MAX_INPUT_BYTES:
        raise Stop(f"input read {len(data)} bytes, expected {size}")
    digest = hashlib.sha256(data).hexdigest()
    if digest != expected_sha256.lower():
        raise Stop(f"SHA-256 mismatch: {digest} != {expected_sha256.lower()}")
    records = []
    for number, line in enumerate(data.decode("utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(json.loads(line, parse_constant=_reject_constant))
        except json.JSONDecodeError as error:
            raise Stop(f"line {number}: invalid JSON ({error})") from error
    return digest, size, records


def _validate_round(row, where):
    if not isinstance(row, dict) or set(row) != {"round", "outcomes", "deltas"}:
        raise Stop(f"{where}: round keys")
    if not isinstance(row["round"], str):
        raise Stop(f"{where}: round key type")
    outcomes, deltas = row["outcomes"], row["deltas"]
    if not isinstance(outcomes, list) or len(outcomes) != SEAT_COUNT:
        raise Stop(f"{where}: outcomes shape")
    if not isinstance(deltas, list) or len(deltas) != SEAT_COUNT:
        raise Stop(f"{where}: deltas shape")
    if not all(isinstance(name, str) and name in OUTCOMES for name in outcomes):
        raise Stop(f"{where}: unknown outcome")
    if not all(_is_int(value) for value in deltas):
        raise Stop(f"{where}: delta type")
    draws = [name for name in outcomes if name.startswith("DRAW_")]
    abortive = outcomes.count("ABORTIVE_DRAW")
    if draws:
        if len(draws) != SEAT_COUNT:
            raise Stop(f"{where}: exhaustive draw mixed with other outcomes")
    elif abortive:
        if abortive != SEAT_COUNT:
            raise Stop(f"{where}: abortive draw is not for all seats")
    else:
        wins = outcomes.count("WIN")
        if "DEAL_IN" in outcomes:
            # ron: 1..3 winners, exactly one dealer-in seat, the others OTHER_RON
            if (
                outcomes.count("DEAL_IN") != 1
                or not 1 <= wins <= SEAT_COUNT - 1
                or outcomes.count("OTHER_RON") != SEAT_COUNT - 1 - wins
                or "TSUMO_BY_OTHER" in outcomes
            ):
                raise Stop(f"{where}: inconsistent ron round")
        else:
            # tsumo: one winner and three TSUMO_BY_OTHER
            if wins != 1 or outcomes.count("TSUMO_BY_OTHER") != SEAT_COUNT - 1:
                raise Stop(f"{where}: inconsistent tsumo round")


def _validate_record(record, where):
    if not isinstance(record, dict) or set(record) != RECORD_KEYS:
        raise Stop(f"{where}: record keys")
    if not _is_int(record["seed"]):
        raise Stop(f"{where}: seed type")
    if record["phase"] != "main":
        raise Stop(f"{where}: phase")
    arm, focal = record["arm"], record["focal"]
    if arm == CONTROL:
        if focal is not None:
            raise Stop(f"{where}: control focal must be null")
    elif arm in COMPARISONS:
        if not _is_int(focal) or not 0 <= focal < SEAT_COUNT:
            raise Stop(f"{where}: focal seat")
    else:
        raise Stop(f"{where}: unknown arm {arm!r}")
    elapsed = record["elapsed_seconds"]
    if isinstance(elapsed, bool) or not isinstance(elapsed, int | float):
        raise Stop(f"{where}: elapsed type")
    if not math.isfinite(elapsed):
        raise Stop(f"{where}: non-finite elapsed")
    final = record["final"]
    if not isinstance(final, list) or len(final) != SEAT_COUNT:
        raise Stop(f"{where}: final shape")
    for seat in final:
        if not isinstance(seat, dict) or set(seat) != {"points", "rank", "units"}:
            raise Stop(f"{where}: final keys")
        if not all(_is_int(seat[name]) for name in seat):
            raise Stop(f"{where}: final type")
        if not 1 <= seat["rank"] <= SEAT_COUNT:
            raise Stop(f"{where}: rank range")
        expected = seat["points"] - RETURN_POINTS + BONUS[seat["rank"] - 1] * 1000
        if seat["units"] != expected:
            raise Stop(f"{where}: units differ from points - 30000 + uma/oka")
    if sorted(seat["rank"] for seat in final) != [1, 2, 3, 4]:
        raise Stop(f"{where}: ranks are not a permutation of 1..4")
    rounds = record["rounds"]
    if not isinstance(rounds, list) or not rounds:
        raise Stop(f"{where}: rounds")
    for row in rounds:
        _validate_round(row, where)
    if len({row["round"] for row in rounds}) != len(rounds):
        raise Stop(f"{where}: duplicate round key")
    seats = record["seats"]
    wanted = {str(k) for k in range(SEAT_COUNT)} if arm == CONTROL else {str(focal)}
    if not isinstance(seats, dict) or set(seats) != wanted:
        raise Stop(f"{where}: seats keys")


def index_records(records, first_seed: int, seeds: int):
    by_key = {}
    for number, record in enumerate(records, start=1):
        _validate_record(record, f"record {number}")
        key = (record["seed"], record["arm"], record["focal"])
        if key in by_key:
            raise Stop(f"duplicate hanchan {key}")
        by_key[key] = record
    block_seeds = list(range(first_seed, first_seed + seeds))
    expected = {(seed, CONTROL, None) for seed in block_seeds} | {
        (seed, arm, seat)
        for seed in block_seeds
        for arm in COMPARISONS
        for seat in range(SEAT_COUNT)
    }
    if set(by_key) != expected:
        raise Stop(
            "incomplete or unexpected hanchan set: "
            f"missing {len(expected - set(by_key))}, unexpected {len(set(by_key) - expected)}"
        )
    return by_key, block_seeds


# --------------------------------------------------------------------------- blocks


def _counts(record, seat):
    """Per-seat outcome counts and the number of seat-rounds of one hanchan."""
    tally = dict.fromkeys(OUTCOMES, 0)
    for row in record["rounds"]:
        tally[row["outcomes"][seat]] += 1
    return tally, len(record["rounds"])


def block_values(by_key, seed, arm):
    """The five paired differences of one block, or None per KPI where undefined.

    Returns ``(values, reasons)``; ``reasons`` names which side had a zero
    denominator for the tenpai rate.
    """
    control = by_key[(seed, CONTROL, None)]
    d_sum = 0.0
    rank_sum = 0.0
    side = {"A": dict.fromkeys(OUTCOMES, 0), "B": dict.fromkeys(OUTCOMES, 0)}
    rounds = {"A": 0, "B": 0}
    for seat in range(SEAT_COUNT):
        candidate = by_key[(seed, arm, seat)]
        d_sum += candidate["final"][seat]["units"] - control["final"][seat]["units"]
        rank_sum += candidate["final"][seat]["rank"] - control["final"][seat]["rank"]
        for name, record in (("A", candidate), ("B", control)):
            tally, seat_rounds = _counts(record, seat)
            rounds[name] += seat_rounds
            for outcome, count in tally.items():
                side[name][outcome] += count

    def rate(name, numerator):
        return side[name][numerator] / rounds[name]

    values = {
        "D": d_sum / SEAT_COUNT / 1000.0,
        "mean_rank": rank_sum / SEAT_COUNT,
        "win_rate": (rate("A", "WIN") - rate("B", "WIN")) * SCALE["win_rate"],
        "deal_in_rate": (rate("A", "DEAL_IN") - rate("B", "DEAL_IN"))
        * SCALE["deal_in_rate"],
    }
    draw_den = {
        name: side[name]["DRAW_TENPAI"] + side[name]["DRAW_NOTEN"] for name in side
    }
    zero_sides = [name for name in ("A", "B") if draw_den[name] == 0]
    if zero_sides:
        values["tenpai_at_draw"] = None
    else:
        values["tenpai_at_draw"] = (
            side["A"]["DRAW_TENPAI"] / draw_den["A"]
            - side["B"]["DRAW_TENPAI"] / draw_den["B"]
        ) * SCALE["tenpai_at_draw"]
    return values, zero_sides


# ---------------------------------------------------------------------- statistics


def _gamma_p(shape: float, x: float) -> float:
    """Regularised lower incomplete gamma P(shape, x)."""
    if x <= 0.0:
        return 0.0
    log_prefix = shape * math.log(x) - x - math.lgamma(shape)
    if x < shape + 1.0:
        term = total = 1.0 / shape
        n = shape
        for _ in range(10_000):
            n += 1.0
            term *= x / n
            total += term
            if abs(term) < abs(total) * 1e-16:
                break
        return total * math.exp(log_prefix)
    tiny = 1e-300
    b = x + 1.0 - shape
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 10_000):
        an = -i * (i - shape)
        b += 2.0
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-16:
            break
    return 1.0 - math.exp(log_prefix) * h


def chi2_quantile(probability: float, degrees: int) -> float:
    """Quantile of the chi-square distribution by bisection on the exact cdf."""
    shape = degrees / 2.0
    low, high = 0.0, max(1.0, float(degrees))
    while _gamma_p(shape, high / 2.0) < probability:
        high *= 2.0
    for _ in range(200):
        mid = (low + high) / 2.0
        if _gamma_p(shape, mid / 2.0) < probability:
            low = mid
        else:
            high = mid
    return (low + high) / 2.0


def _mean_sd(values):
    count = len(values)
    if all(value == values[0] for value in values):
        return values[0], (None if count < 2 else 0.0)
    mean = math.fsum(values) / count
    if count < 2:
        return mean, None
    return mean, math.sqrt(math.fsum((v - mean) ** 2 for v in values) / (count - 1))


def _percentile(sorted_values, fraction):
    index = fraction * (len(sorted_values) - 1)
    low = math.floor(index)
    high = math.ceil(index)
    return sorted_values[low] + (sorted_values[high] - sorted_values[low]) * (
        index - low
    )


def _pearson(xs, ys):
    count = len(xs)
    if count < 3:
        return None
    mx = math.fsum(xs) / count
    my = math.fsum(ys) / count
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    syy = math.fsum((y - my) ** 2 for y in ys)
    if sxx == 0.0 or syy == 0.0:
        return None
    sxy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return sxy / math.sqrt(sxx * syy)


def _bootstrap_interval(draws):
    if len(draws) < BOOTSTRAP_MIN_EFFECTIVE:
        return None
    ordered = sorted(draws)
    return [_percentile(ordered, 0.025), _percentile(ordered, 0.975)]


def required_blocks(sd, delta):
    """Blocks for a two-sided 5% test with 80% power under a normal approximation."""
    if sd is None or not math.isfinite(sd) or sd <= 0.0 or delta <= 0.0:
        return None
    z = NormalDist().inv_cdf(0.975) + NormalDist().inv_cdf(0.8)
    return math.ceil((z * sd / delta) ** 2)


def summarize_kpi(kpi, per_block, total_blocks, deadline, rng):
    """per_block: list of (block index, value or None), in block order."""
    valid = [(index, value) for index, value in per_block if value is not None]
    values = [value for _, value in valid]
    summary = {
        "unit": UNIT[kpi],
        "blocks_total": total_blocks,
        "blocks_valid": len(values),
        "blocks_excluded": total_blocks - len(values),
    }
    if len(values) < 2:
        summary["status"] = "NOT-ESTABLISHED: fewer than 2 valid blocks"
        summary["mean"] = values[0] if values else None
        return summary
    mean, sd = _mean_sd(values)
    summary["mean"] = mean
    summary["sd"] = sd
    if sd == 0.0:
        summary["status"] = "NOT-ESTABLISHED: zero SD"
        summary["sd_interval_95"] = None
        summary["required_blocks"] = {}
        summary["mean_interval_95_bootstrap"] = None
    else:
        degrees = len(values) - 1
        low = chi2_quantile(0.975, degrees)
        high = chi2_quantile(0.025, degrees)
        summary["status"] = "ESTABLISHED"
        summary["sd_interval_95"] = [
            sd * math.sqrt(degrees / low),
            sd * math.sqrt(degrees / high),
        ]
        summary["required_blocks"] = {
            str(delta): required_blocks(sd, delta) for delta in EFFECT_GRID[kpi]
        }
        draws = []
        for _ in range(BOOTSTRAP_REPS):
            _check_deadline(deadline)
            sample = [values[rng.randrange(len(values))] for _ in values]
            draws.append(math.fsum(sample) / len(sample))
        summary["mean_interval_95_bootstrap"] = _bootstrap_interval(draws)
        summary["bootstrap_effective_reps"] = len(draws)
    return summary


def correlation_with_d(per_kpi, d_values, deadline, rng):
    """Pearson of each KPI difference with D over the blocks where both are defined."""
    out = {}
    for kpi in KPIS:
        if kpi == "D":
            continue
        pairs = [
            (kpi_value, d_value)
            for (_, kpi_value), d_value in zip(per_kpi[kpi], d_values, strict=True)
            if kpi_value is not None
        ]
        xs = [pair[0] for pair in pairs]
        ys = [pair[1] for pair in pairs]
        estimate = _pearson(xs, ys)
        entry = {
            "blocks": len(pairs),
            "pearson": estimate,
            "note": "exploratory; mechanically related to D where the KPI feeds the score",
        }
        if estimate is None:
            entry["interval_95_bootstrap"] = None
            entry["status"] = "NOT-ESTABLISHED: undefined correlation"
        else:
            draws = []
            for _ in range(BOOTSTRAP_REPS):
                _check_deadline(deadline)
                indices = [rng.randrange(len(pairs)) for _ in pairs]
                draw = _pearson([xs[i] for i in indices], [ys[i] for i in indices])
                if draw is not None:
                    draws.append(draw)
            entry["bootstrap_effective_reps"] = len(draws)
            entry["interval_95_bootstrap"] = _bootstrap_interval(draws)
            entry["status"] = (
                "ESTABLISHED"
                if entry["interval_95_bootstrap"] is not None
                else "NOT-ESTABLISHED: too few effective bootstrap reps"
            )
        out[kpi] = entry
    return out


def _check_deadline(deadline):
    if time.monotonic() > deadline:
        raise Stop("wall-clock limit exceeded")


# ---------------------------------------------------------------------------- driver


def analyze(by_key, block_seeds, deadline):
    result = {}
    for arm in COMPARISONS:
        rng = random.Random(BOOTSTRAP_RNG_SEED[arm])
        rows = [block_values(by_key, seed, arm) for seed in block_seeds]
        per_kpi = {
            kpi: [(index, values[kpi]) for index, (values, _) in enumerate(rows)]
            for kpi in KPIS
        }
        zero_a = sum("A" in zeros for _, zeros in rows)
        zero_b = sum("B" in zeros for _, zeros in rows)
        kpis = {
            kpi: summarize_kpi(kpi, per_kpi[kpi], len(block_seeds), deadline, rng)
            for kpi in KPIS
        }
        kpis["tenpai_at_draw"]["zero_denominator_blocks"] = {
            "candidate_side": zero_a,
            "control_side": zero_b,
            "either": sum(bool(zeros) for _, zeros in rows),
        }
        d_values = [values["D"] for values, _ in rows]
        result[arm] = {
            "kpis": kpis,
            "correlation_with_D": correlation_with_d(per_kpi, d_values, deadline, rng),
        }
    return result


def cost_table(per_arm):
    """Required blocks and hanchan counts per comparison, and for both together.

    Each comparison is reported on its own; the two-comparison figure needs both.  The
    hanchan counts assume every generated block is valid.  ``valid_fraction`` (valid
    blocks / blocks of this source) gives a separate total-block estimate for KPIs that
    drop blocks with a zero denominator; the grid and formula are not changed by it.
    """
    table = {}
    for kpi in KPIS:
        table[kpi] = {}
        for delta in EFFECT_GRID[kpi]:
            key = str(delta)
            arms = {}
            for arm in COMPARISONS:
                summary = per_arm[arm]["kpis"][kpi]
                needed = summary.get("required_blocks", {}).get(key)
                if needed is None:
                    arms[arm] = {
                        "required_valid_blocks": None,
                        "note": "NOT-ESTABLISHED: " + summary["status"],
                    }
                    continue
                fraction = summary["blocks_valid"] / summary["blocks_total"]
                total = math.ceil(needed / fraction)
                arms[arm] = {
                    "required_valid_blocks": needed,
                    "hanchan_if_all_valid": needed * HANCHAN_PER_BLOCK_ONE,
                    "assumed_cpu_hours_if_all_valid": needed
                    * HANCHAN_PER_BLOCK_ONE
                    * ASSUMED_CPU_SECONDS_PER_HANCHAN
                    / 3600.0,
                    "valid_fraction": fraction,
                    "estimated_total_blocks_at_valid_fraction": total,
                    "estimated_hanchan_at_valid_fraction": total
                    * HANCHAN_PER_BLOCK_ONE,
                }
            entry = {"comparisons": arms}
            if all(arm["required_valid_blocks"] is not None for arm in arms.values()):
                both = max(arm["required_valid_blocks"] for arm in arms.values())
                total = max(
                    arm["estimated_total_blocks_at_valid_fraction"]
                    for arm in arms.values()
                )
                entry["both_comparisons"] = {
                    "required_valid_blocks": both,
                    "hanchan_if_all_valid": both * HANCHAN_PER_BLOCK_BOTH,
                    "assumed_cpu_hours_if_all_valid": both
                    * HANCHAN_PER_BLOCK_BOTH
                    * ASSUMED_CPU_SECONDS_PER_HANCHAN
                    / 3600.0,
                    "estimated_total_blocks_at_valid_fraction": total,
                    "estimated_hanchan_at_valid_fraction": total
                    * HANCHAN_PER_BLOCK_BOTH,
                }
            else:
                entry["both_comparisons"] = {
                    "note": "NOT-ESTABLISHED: at least one comparison has no required block count"
                }
            table[kpi][key] = entry
    return table


def _script_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def publish(output: Path, text: str, deadline: float):
    """Write-once publish: a private temp file, then a no-overwrite hard link.

    Only a temp file this call created (the exclusive open succeeded) is ever removed;
    an existing temp file or ``output`` is never touched.  Failures before the link leave
    no ``output``.  If the temp file cannot be removed after the link, ``output`` exists
    and a ``Stop`` is raised: the run then exits non-zero and the output must not be used.
    """
    temporary = output.with_name(f"{output.name}.partial-{os.getpid()}")
    try:
        handle = temporary.open("x", encoding="utf-8", newline="\n")
    except FileExistsError as error:
        raise Stop(
            f"temporary file already exists, left untouched: {temporary}"
        ) from error
    except (OSError, UnicodeError) as error:
        raise Stop(f"cannot create the temporary file ({error})") from error
    owned = True  # the exclusive open succeeded: this file is ours
    try:
        try:
            with handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            _check_deadline(deadline)
            os.link(temporary, output)
        except FileExistsError as error:
            raise Stop(f"output already exists: {output}") from error
        except (OSError, UnicodeError) as error:
            raise Stop(f"cannot write the output ({error})") from error
    finally:
        if owned:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                raise Stop(
                    f"output published but the temporary file {temporary} could not be "
                    f"removed ({error}); do not adopt this run"
                ) from error


def run(
    input_path, expected_sha256, first_seed, seeds, output_path, expected_script_sha256
):
    started = time.monotonic()
    deadline = started + WALL_LIMIT_SECONDS
    script_sha256 = _script_sha256()
    if script_sha256 != expected_script_sha256.lower():
        raise Stop(f"script SHA-256 mismatch: {script_sha256}")
    output = Path(output_path)
    if output.exists():
        raise Stop(f"output already exists: {output}")
    digest, size, records = load_records(Path(input_path), expected_sha256)
    _check_deadline(deadline)
    by_key, block_seeds = index_records(records, first_seed, seeds)
    _check_deadline(deadline)
    per_arm = analyze(by_key, block_seeds, deadline)
    _check_deadline(deadline)
    summary = {
        "source": {
            "path_name": Path(input_path).name,
            "sha256": digest,
            "bytes": size,
            "records": len(records),
            "seeds": [block_seeds[0], block_seeds[-1]],
            "blocks_per_comparison": len(block_seeds),
        },
        "script": {"sha256": script_sha256},
        "protocol": {
            "issue": "lisbun/lisjong-arena#615",
            "units": UNIT,
            "effect_grid": {kpi: list(EFFECT_GRID[kpi]) for kpi in KPIS},
            "hanchan_per_block_one_comparison": HANCHAN_PER_BLOCK_ONE,
            "hanchan_per_block_both_comparisons": HANCHAN_PER_BLOCK_BOTH,
            "assumed_cpu_seconds_per_hanchan": ASSUMED_CPU_SECONDS_PER_HANCHAN,
            "assumed_cpu_seconds_note": "#591 engine-AABB figure, a different protocol; "
            "CPU seconds, not wall seconds",
            "bootstrap": {
                "reps": BOOTSTRAP_REPS,
                "min_effective": BOOTSTRAP_MIN_EFFECTIVE,
                "rng_seed": BOOTSTRAP_RNG_SEED,
            },
            "blocks_of_the_two_comparisons_share_the_control": True,
            "interpretation": (
                "Descriptive only. The chi-square SD interval assumes normally distributed "
                "block differences and is conditional on the valid blocks; required block "
                "counts are for assumed true effects (two-sided 5%, power 80%, normal "
                "approximation), not observed effects; bootstrap intervals and correlations "
                "are exploratory. Two comparisons share one control per seed."
            ),
        },
        "comparisons": per_arm,
        "cost": cost_table(per_arm),
        "wall_seconds": time.monotonic() - started,
    }
    try:
        text = json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    except ValueError as error:
        raise Stop(f"non-finite value in the summary ({error})") from error
    _check_deadline(deadline)
    publish(output, text, deadline)
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--input", required=True)
    parser.add_argument("--expected-sha256", required=True)
    parser.add_argument("--expected-script-sha256", required=True)
    parser.add_argument("--first-seed", type=int, required=True)
    parser.add_argument("--seeds", type=int, required=True)
    parser.add_argument("--output", required=True)
    arguments = parser.parse_args(argv)
    try:
        run(
            arguments.input,
            arguments.expected_sha256,
            arguments.first_seed,
            arguments.seeds,
            arguments.output,
            arguments.expected_script_sha256,
        )
    except (Stop, OSError, UnicodeError) as stop:
        print(f"STOP: {stop}", file=sys.stderr)
        return 2
    print(f"wrote {arguments.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
