"""Check a real teacher bot against synthetic positions, before any game (#654).

The positions come from ``tests/_miai_teacher_positions.py``: fixed ones, and
rounds played by random legal choices on made-up walls. No seed of the ledger, no
lisjong Policy, and no strength result is involved. For each seat of each position:

1. ``--analyze`` makes the bot list every legal action. The list must be the same
   as the legal actions of the engine, in both directions, and the bot must be
   silent on every other line. One chosen action would only show its own mapping.
   A riichi is listed once per discard; these are compared at every turn that
   allows a riichi, whether or not the synthetic player then declares it.
   The engine also asks a seat that can only pass; the bot lists nothing there.
2. The bot runs twice exactly as in a game. Both runs must give the same bytes,
   and the first action of the list.

The bot runs only in the sandbox of ``lisjong_arena.miai_teacher``. Start this
inside a scope, so that systemd stops the bots if this process dies::

    systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 \
      -p RuntimeMaxSec=1980 \
      python scripts/check_miai_teacher_connection.py --bot bot.json --output new.json

Exit code 0 means that everything agreed, within the time limit. The limit covers
the whole command, from building the positions to looking for bots that are left.
A failure stops the whole check; it is never retried, skipped or replaced.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from functools import partial
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPOSITORY / "tests"))

from _miai_teacher_positions import (  # noqa: E402
    REQUIRED,
    SeatScript,
    Step,
    covered,
    fixed_scripts,
    label,
    random_scripts,
)
from lisjong_engine.observation import ObservationDecisionKind  # noqa: E402

from lisjong_arena._artifact_io import (  # noqa: E402
    canonical_json_text,
    parse_json_text,
    write_new_artifact_file,
)
from lisjong_arena.heuristic_candidate_engine_aabb.lock import (  # noqa: E402
    _live_head,
)
from lisjong_arena.miai_teacher.__main__ import read_bot  # noqa: E402
from lisjong_arena.miai_teacher.errors import TeacherStop  # noqa: E402
from lisjong_arena.miai_teacher.mjai_replies import (  # noqa: E402
    NONE_REPLY,
    parse_reply,
    select_action,
)
from lisjong_arena.miai_teacher.rules import ENGINE_REVISION, RULES  # noqa: E402
from lisjong_arena.miai_teacher.sandbox import (  # noqa: E402
    ExternalBot,
    SandboxedBot,
    own_scope,
    teacher_units,
)
from lisjong_arena.miai_teacher.stage_a_plan import MAXIMUM_WORKERS  # noqa: E402
from lisjong_arena.overall_champion_aabb.lock import document_identity  # noqa: E402
from lisjong_arena.single_round_artifact import _vcs_revision  # noqa: E402

SCHEMA = "arena-miai-teacher-connection-check-v1"
LIMIT_SECONDS = 1_800
"""For the whole command. The scope allows 180 seconds more, only to clean up."""
ANALYZE = ("--analyze", "--top-k", "256")
"""256 is more than the actions that one seat can have, so nothing is cut off."""
SHOWN_LINES = 12
"""The lines before a failure that the report keeps. Only what that seat may see."""

_ANALYSIS_FIELDS = {"acted", "chosen_action", "frames_consumed", "reply", "top_k"}
_CANDIDATE_FIELDS = {"action_id", "label", "logit", "mjai", "prob"}


def _malformed(detail: str) -> TeacherStop:
    return TeacherStop("malformed_analysis", detail)


def parse_analysis(line: bytes) -> tuple[dict | None, list[dict]]:
    """The reply and the listed actions of one ``--analyze`` line."""
    try:
        value = parse_json_text(line.decode("utf-8"))
    except ValueError as error:
        raise _malformed(type(error).__name__) from None
    if type(value) is not dict or set(value) != _ANALYSIS_FIELDS:
        raise _malformed("unexpected fields")
    listed, reply = value["top_k"], value["reply"]
    if type(listed) is not list or any(
        type(item) is not dict or set(item) != _CANDIDATE_FIELDS for item in listed
    ):
        raise _malformed("unexpected fields in top_k")
    actions = [item["mjai"] for item in listed]
    if any(type(item) is not dict for item in actions):
        raise _malformed("an action without mjai")
    if value["acted"] is not (reply is not None) or (listed and reply is None):
        raise _malformed("acted, reply and top_k disagree")
    return reply, actions


def _is_riichi(action: dict) -> bool:
    return action.get("type") == "reach_dahai"


def _discard(action: dict) -> dict:
    """The discard that follows a riichi, as the bot sends it in a game."""
    return {**action, "type": "dahai"}


def require_same_actions(step: Step, seat: int, actions: Sequence[dict]) -> None:
    """The listed actions and the engine's are the same set, without repetition."""
    chosen = [
        select_action(
            parse_reply(json.dumps(action), seat), step.observation, step.options
        )
        for action in actions
    ]
    missing = [label(option) for option in step.options if option not in chosen]
    if missing or len(chosen) != len(step.options):
        raise TeacherStop(
            "action_mismatch",
            f"the bot does not list {missing}"
            if missing
            else "the bot lists an action twice",
        )


class Analysis:
    """The ``--analyze`` answers of one seat, compared line by line."""

    def __init__(self, seat: int) -> None:
        self._seat = seat
        self._riichi: list[dict] = []
        """The discards listed with a riichi at the last own turn."""
        self._declared: dict | None = None
        """The discard of the bot, if it chose the riichi itself."""

    def expected_reply(self, step: Step, answer: bytes) -> dict:
        """Compare one answer. Returns what the bot must reply in a game."""
        reply, actions = parse_analysis(answer)
        if not step.has_choice:
            if reply is not None:
                raise TeacherStop("unexpected_action", "the engine has no choice here")
            return NONE_REPLY
        if step.observation.decision_kind is ObservationDecisionKind.RIICHI_DISCARD:
            return self._riichi_discard(step, reply, actions)
        riichi = [action for action in actions if _is_riichi(action)]
        others = [action for action in actions if not _is_riichi(action)]
        if riichi:
            others.append({"type": "reach", "actor": self._seat})
        require_same_actions(step, self._seat, others)
        self._riichi = [_discard(action) for action in riichi]
        declaration = replace(step, options=step.declarations)
        require_same_actions(declaration, self._seat, self._riichi)
        first = actions[0]  # an own choice has at least one legal action
        self._declared = _discard(first) if _is_riichi(first) else None
        if _is_riichi(first):
            first = {"type": "reach", "actor": self._seat}
        if reply != first:
            raise TeacherStop("reply_mismatch", "not the first listed action")
        return reply

    def _riichi_discard(
        self, step: Step, reply: dict | None, actions: list[dict]
    ) -> dict:
        """The bot lists the discards before the riichi, and nothing after it.

        It answers here only if it chose the riichi itself. In a game that is
        always so; here the riichi may be the choice of the random player.
        """
        require_same_actions(step, self._seat, self._riichi)
        if actions or reply != self._declared:
            raise TeacherStop("reply_mismatch", "another discard after the riichi")
        return NONE_REPLY if reply is None else reply


class Check:
    """One run. Any failure, or the time limit, stops every seat.

    ``started`` is the start of the whole command, on the monotonic clock.
    """

    def __init__(
        self,
        bot: ExternalBot,
        scope: str | None,
        started: float,
        launch: Callable = SandboxedBot,
    ) -> None:
        self._bot = bot
        self._analyzer = replace(bot, argv=(*bot.argv, *ANALYZE))
        self._scope = scope
        self._launch = launch
        self._started = started
        self._stopped = threading.Event()

    def check(self) -> None:
        if self._stopped.is_set():
            raise TeacherStop("cancelled", "another seat stopped")
        require_time(self._started)

    def _start(self, bot: ExternalBot, seat: int):
        self.check()
        return self._launch(bot, seat, self._scope)

    def _exchange(self, running, index: int, line: str) -> bytes:
        """One line and its answer. The wait ends at the time limit at the latest."""
        self.check()
        limits = self._bot.limits
        seconds = limits.reply_seconds if index else limits.start_seconds
        limit = self._started + LIMIT_SECONDS
        deadline = min(time.monotonic() + seconds, limit)
        try:
            return running.exchange(line.encode("ascii"), deadline)
        finally:
            require_time(self._started)

    def seat(self, script: SeatScript) -> dict[str, int]:
        """Three runs of one seat: the list of actions, then a game twice."""
        lines: list[str] = []
        try:
            return self._seat(script, lines)
        except TeacherStop as error:
            self._stopped.set()
            place = {
                "lines": lines[-SHOWN_LINES:],
                "position": script.name,
                "seat": script.seat,
            }
            context = {**error.context, **place}
            raise TeacherStop(error.reason, error.detail, **context) from error
        except BaseException:
            self._stopped.set()
            raise

    def _replies(self, running, script: SeatScript, lines: list[str]):
        """Give every line to the bot, and yield the index and the answer."""
        lines.clear()
        for index, step in enumerate(script.steps):
            lines.append(step.line)
            answer = self._exchange(running, index, step.line)
            lines.append(answer.decode("utf-8", "replace"))
            yield index, answer
        running.finish()

    def _seat(self, script: SeatScript, lines: list[str]) -> dict[str, int]:
        expected, replies = [], []
        analysis = Analysis(script.seat)
        with self._start(self._analyzer, script.seat) as running:
            for index, answer in self._replies(running, script, lines):
                step = script.steps[index]
                expected.append(analysis.expected_reply(step, answer))
        with self._start(self._bot, script.seat) as running:
            for index, answer in self._replies(running, script, lines):
                if parse_reply(lines[-1], script.seat) != expected[index]:
                    raise TeacherStop("reply_mismatch", "another reply without a list")
                replies.append(answer)
                usage = running.usage()
                if index == 0:
                    startup = usage["cpu_microseconds"]
        with self._start(self._bot, script.seat) as running:
            for index, answer in self._replies(running, script, lines):
                if answer != replies[index]:
                    before = replies[index].decode("utf-8", "replace")
                    raise TeacherStop("nondeterministic_reply", f"before: {before}")
        return {
            "cpu_microseconds": usage["cpu_microseconds"] - startup,
            "memory_peak_bytes": usage["memory_peak_bytes"],
        }

    def run(self, scripts: Sequence[SeatScript]) -> list[dict[str, int]]:
        with ThreadPoolExecutor(MAXIMUM_WORKERS) as pool:
            jobs = [pool.submit(self.seat, script) for script in scripts]
            try:
                errors = [job.exception() for job in jobs]
            except BaseException:
                self._stopped.set()
                raise
        for error in errors:
            cancelled = isinstance(error, TeacherStop) and error.reason == "cancelled"
            if error is not None and not cancelled:
                raise error
        return [job.result() for job in jobs]


def require_time(started: float) -> None:
    if time.monotonic() - started >= LIMIT_SECONDS:
        raise TeacherStop("time_limit", f"more than {LIMIT_SECONDS} seconds")


def coverage(scripts: Sequence[SeatScript]) -> Counter[str]:
    """How often each situation of ``REQUIRED`` was compared."""
    found = Counter(
        name for script in scripts for step in script.choices for name in covered(step)
    )
    if missing := sorted(REQUIRED - set(found)):
        raise TeacherStop("missing_positions", ", ".join(missing))
    return found


def examine(
    bot: ExternalBot,
    scripts: Sequence[SeatScript],
    scope: str | None,
    *,
    arena_revision: str,
    started: float,
    launch: Callable = SandboxedBot,
) -> dict[str, object]:
    """The whole check, as one report. ``passed`` is true only if nothing stopped."""
    lines = [[item.name, item.seat, [x.line for x in item.steps]] for item in scripts]
    report = {
        "arena_revision": arena_revision,
        "bot": bot.to_document(),
        "choices": sum(len(script.choices) for script in scripts),
        "engine_revision": ENGINE_REVISION,
        "lines": sum(len(script.steps) for script in scripts),
        "passed": False,
        "positions_sha256": document_identity(lines),
        "rules_digest": RULES["digest"],
        "schema": SCHEMA,
        "stopped": [],
    }

    def compare() -> None:
        report["covered"] = dict(sorted(coverage(scripts).items()))
        usage = Check(bot, scope, started, launch).run(scripts)
        report["cpu_microseconds"] = sum(item["cpu_microseconds"] for item in usage)
        report["memory_peak_bytes"] = max(item["memory_peak_bytes"] for item in usage)

    def look_for_leftovers() -> None:
        if units := teacher_units():
            raise TeacherStop("leftover_units", ", ".join(units))

    for part in (compare, look_for_leftovers, partial(require_time, started)):
        try:
            part()
        except TeacherStop as error:
            stopped = {"detail": error.detail, "reason": error.reason, **error.context}
            report["stopped"].append(stopped)
    report["passed"] = not report["stopped"]
    report["seconds"] = math.ceil(time.monotonic() - started)
    return report


def main(argv: list[str] | None = None) -> int:
    started = time.monotonic()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bot", required=True)
    parser.add_argument("--output", required=True)
    arguments = parser.parse_args(argv)
    output = Path(arguments.output)
    if output.exists():
        raise SystemExit(f"already there: {output}")
    installed = _vcs_revision("lisjong-engine")
    if installed != ENGINE_REVISION:
        raise SystemExit(f"stage A needs lisjong-engine {ENGINE_REVISION}: {installed}")
    bot = read_bot(arguments.bot)
    arena_revision, scope = _live_head(), own_scope()
    if units := teacher_units():
        raise SystemExit(f"bots of another run are still there: {units}")
    scripts = [*fixed_scripts(), *random_scripts()]
    report = examine(
        bot, scripts, scope, arena_revision=arena_revision, started=started
    )
    write_new_artifact_file(output, canonical_json_text(report))
    shown = {name: value for name, value in report.items() if name != "bot"}
    print(json.dumps(shown, ensure_ascii=False, indent=2, sort_keys=True))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
