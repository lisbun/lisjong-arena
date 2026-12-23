"""対局しないで作る、教師2席・Policy 2席の合成した半荘。

中身は既存fixture（``_engine_aabb_record_fixtures``）の手計算済みscriptで、教師の席には、それに
合うやり取りを付ける。
"""

import dataclasses
import json
import time

from _engine_aabb_record_fixtures import SCRIPT_Y, capture
from _miai_teacher_fixtures import InProcessBot

from lisjong_arena.heuristic_candidate_engine_aabb.record_store import build_records
from lisjong_arena.miai_teacher import block
from lisjong_arena.miai_teacher.block import BlockSpec, PlayedHanchan
from lisjong_arena.miai_teacher.mjai_stream import WINDS

RUN = "0" * 32


def synthetic(
    spec: BlockSpec, placement: int, script=SCRIPT_Y, run_id: str = RUN
) -> PlayedHanchan:
    """合成した半荘と、それに合うやり取り。各局で1回だけツモ切りする。"""
    seats = spec.expected_hanchans()[placement].seats
    base = capture(spec.seed, placement, script)
    values = {
        field.name: getattr(base, field.name) for field in dataclasses.fields(base)
    }
    counts = list(values["policy_call_counts"])
    row = build_records([base], event_facts_required=True)[0][0]
    rows = []
    for index, assignment in enumerate(seats):
        if assignment.role != block.ROLE_TEACHER:
            continue
        bot = InProcessBot(None, index)
        lines = [{"type": "start_game"}]
        decisions = []
        for number, kyoku in enumerate(row["kyokus"]):
            if number:
                lines.append({"type": "end_kyoku"})
            hidden = [["?"] * 13 for _ in range(4)]
            hidden[index] = ["1m"] * 13
            lines.append(
                {
                    "type": "start_kyoku",
                    "bakaze": WINDS[kyoku["prevailing_wind"]],
                    "dora_marker": "1m",
                    "kyoku": kyoku["hand_number"],
                    "honba": kyoku["honba"],
                    "kyotaku": kyoku["riichi_sticks_before"],
                    "oya": kyoku["dealer_seat"],
                    "scores": kyoku["points_before"],
                    "tehais": hidden,
                }
            )
            decisions.append(len(lines))
            lines.append({"type": "tsumo", "actor": index, "pai": "9p"})
        lines += [{"type": "end_kyoku"}, {"type": "end_game"}]
        counts[index] = len(decisions)
        transcript = [
            [
                json.dumps(line),
                bot.exchange(json.dumps(line), time.monotonic() + 9).decode(),
            ]
            for line in lines
        ]
        rows.append(
            {
                "decision_lines": decisions,
                "placement": placement,
                "replayed": placement in spec.replay_placements,
                "run_id": run_id,
                "schema": block.TEACHER_SEAT_SCHEMA,
                "seat": index,
                "seed": spec.seed,
                "transcript": transcript,
                "usage": {
                    "cpu_microseconds": 5_000,
                    "memory_peak_bytes": 1_000 + index,
                    "slowest_reply_milliseconds": 7,
                    "startup_cpu_microseconds": 1_000,
                },
            }
        )
    values.update(
        seats=seats,
        policy_call_counts=tuple(counts),
        selector_call_counts=tuple(counts),
    )
    return block.seal_hanchan(run_id, spec.digest, type(base)(**values), rows)
