"""通常ツモcapture artifactの正例・負例（#605）。

実際の1半荘（`test_lisjong_engine_live_draw_capture`の固定seedの半荘）を、
placement・局ordinalを付け替えて複数の半荘・0行の局/半荘へ組み直し、
旧writer（`231319e`）でも書ける形のartifactを作る。負例は保存後のfileを
改ざんし、必要に応じて外側のbytes・SHA-256・行数を再計算して、内側の検査まで
届くようにする。

各caseの判定（受理か、どの例外か）は`231319e`の`read_live_draw_capture`で
記録した値を正本として`EXPECTED_VERDICTS`に固定する。新しいreader・stream
検査器が同じ検査器を共有しても、旧readerの判定から外れれば検出できる。
"""

from __future__ import annotations

import copy
import dataclasses
import json
from pathlib import Path

from lisjong_arena._artifact_io import canonical_json_text, sha256_bytes
from lisjong_arena.lisjong_engine.live_draw_capture import (
    CapturedHanchan,
    CapturedRound,
)
from lisjong_arena.lisjong_engine.live_draw_store import (
    MANIFEST_FILENAME,
    ROWS_FILENAME,
    write_live_draw_capture,
)

REVISION = "0" * 40
SEED = 1


def relabel(captured: CapturedHanchan, *, seed: int, placement: int) -> CapturedHanchan:
    rows = copy.deepcopy(list(captured.rows))
    for row in rows:
        row["identity"]["seed"] = seed
        row["identity"]["placement"] = placement
    return dataclasses.replace(
        captured, seed=seed, placement=placement, rows=tuple(rows)
    )


def zero_hanchan(*, seed: int, placement: int, rounds: int = 2) -> CapturedHanchan:
    return CapturedHanchan(
        seed=seed,
        placement=placement,
        rows=(),
        rounds=tuple(CapturedRound(ordinal, 0, 0) for ordinal in range(1, rounds + 1)),
    )


def insert_zero_round(captured: CapturedHanchan, position: int) -> CapturedHanchan:
    """`position`番目（0始まり）に0行の局を入れ、後ろの局ordinalを1つずらす。"""
    shifted = []
    for row in copy.deepcopy(list(captured.rows)):
        if row["identity"]["round_ordinal"] > position:
            row["identity"]["round_ordinal"] += 1
        shifted.append(row)
    rounds = list(captured.rounds)
    rounds.insert(position, CapturedRound(position + 1, 0, 0))
    rounds = [
        CapturedRound(ordinal, item.live_draw_count, item.rinshan_draw_count)
        for ordinal, item in enumerate(rounds, start=1)
    ]
    return dataclasses.replace(captured, rows=tuple(shifted), rounds=tuple(rounds))


def write(destination: Path, hanchans) -> Path:
    write_live_draw_capture(
        destination,
        hanchans,
        plan=[(item.seed, item.placement) for item in hanchans],
        arena_revision=REVISION,
        engine_revision=REVISION,
        rules="project-standard-v1",
        access="test fixture only",
        retention="deleted with the temporary directory",
    )
    return destination


def _manifest(destination: Path) -> dict:
    return json.loads((destination / MANIFEST_FILENAME).read_text(encoding="utf-8"))


def _write_manifest(destination: Path, manifest: dict) -> None:
    (destination / MANIFEST_FILENAME).write_text(
        canonical_json_text(manifest), encoding="utf-8"
    )


def reseal(destination: Path, data: bytes) -> None:
    """payloadを置き換え、manifestのbytes・SHA-256・行数を再計算する。"""
    (destination / ROWS_FILENAME).write_bytes(data)
    manifest = _manifest(destination)
    text = data.decode("utf-8", errors="surrogateescape")
    manifest["payload"].update(
        bytes=len(data), sha256=sha256_bytes(data), rows=len(text.splitlines())
    )
    _write_manifest(destination, manifest)


def _lines(destination: Path) -> list[bytes]:
    return (destination / ROWS_FILENAME).read_bytes().splitlines(keepends=True)


def _edit_lines(destination: Path, edit) -> None:
    lines = _lines(destination)
    edit(lines)
    reseal(destination, b"".join(lines))


def _edit_manifest(destination: Path, edit) -> None:
    manifest = _manifest(destination)
    edit(manifest)
    _write_manifest(destination, manifest)


def build_cases(captured: CapturedHanchan, root: Path) -> dict[str, Path]:
    """case名 → artifact directory。"""
    h = [relabel(captured, seed=SEED, placement=p) for p in range(3)]
    z = [zero_hanchan(seed=SEED, placement=p) for p in range(3)]
    count0 = captured.rounds[0].live_draw_count
    cases: dict[str, Path] = {}

    def base(name, hanchans):
        cases[name] = write(root / name, hanchans)
        return cases[name]

    # 正例（旧readerが受理する範囲）
    base("valid_two_hanchans", h[:2])
    base("valid_zero_hanchan_first", [z[0], h[1], h[2]])
    base("valid_zero_hanchan_middle", [h[0], z[1], h[2]])
    base("valid_zero_hanchan_last", [h[0], h[1], z[2]])
    rounds = len(captured.rounds)
    base("valid_zero_round_first", [insert_zero_round(h[0], 0)])
    base("valid_zero_round_middle", [insert_zero_round(h[0], rounds // 2)])
    base("valid_zero_round_last", [insert_zero_round(h[0], rounds)])
    base("valid_all_zero_payload", z[:2])

    # 負例: payloadの改ざん（外側のbytes・SHA-256・行数は再計算する）
    def payload_case(name, edit, hanchans=None):
        target = base(name, h[:2] if hanchans is None else hanchans)
        _edit_lines(target, edit)

    payload_case("bad_missing_row", lambda lines: lines.pop(3))
    payload_case("bad_extra_row_at_end", lambda lines: lines.append(lines[-1]))
    payload_case("bad_duplicate_row", lambda lines: lines.insert(3, lines[3]))

    def swap_boundary(lines):
        last = len(captured.rows) - 1
        lines[last], lines[last + 1] = lines[last + 1], lines[last]

    payload_case("bad_swap_across_hanchan_boundary", swap_boundary)
    payload_case("bad_swap_within_round", lambda lines: lines.insert(1, lines.pop(2)))

    def no_final_newline(lines):
        lines[-1] = lines[-1].rstrip(b"\n")

    payload_case("bad_missing_final_newline", no_final_newline)

    def truncate_mid_line(lines):
        cut = lines[5][: len(lines[5]) // 2]
        del lines[5:]
        lines.append(cut)

    payload_case("bad_truncated_mid_line", truncate_mid_line)

    def invalid_utf8(lines):
        lines[2] = lines[2][:10] + b"\xff" + lines[2][10:]

    payload_case("bad_invalid_utf8", invalid_utf8)

    def split_utf8(lines):
        lines[2] = lines[2][:-1] + b"\xe3\x81" + b"\n"

    payload_case("bad_truncated_utf8_sequence", split_utf8)

    def carriage_return(lines):
        lines[2] = lines[2][:-1] + b"\r\n"

    payload_case("bad_carriage_return", carriage_return)

    def line_separator(lines):
        lines[2] = lines[2][:20] + " ".encode() + lines[2][20:]

    payload_case("bad_unicode_line_separator", line_separator)

    def non_canonical(lines):
        row = json.loads(lines[2])
        lines[2] = (json.dumps(row, sort_keys=True) + "\n").encode()

    payload_case("bad_non_canonical_row", non_canonical)

    def rows_into_zero_hanchan(lines):
        lines.insert(len(captured.rows), lines[0])

    payload_case(
        "bad_row_in_zero_hanchan", rows_into_zero_hanchan, hanchans=[h[0], z[1]]
    )
    payload_case(
        "bad_rows_in_all_zero_payload",
        lambda lines: lines.append(b'{"x":1}\n'),
        hanchans=z[:2],
    )

    # 負例: manifestの改ざん
    def manifest_case(name, edit, hanchans=None):
        target = base(name, h[:2] if hanchans is None else hanchans)
        _edit_manifest(target, edit)

    def count_delta(delta, hanchan=0, round_index=0):
        def edit(manifest):
            entry = manifest["hanchans"][hanchan]["rounds"][round_index]
            entry["live_draw_count"] += delta

        return edit

    manifest_case("bad_declared_count_less", count_delta(-1))
    manifest_case("bad_declared_count_more", count_delta(+1))
    manifest_case("bad_declared_count_moved", _move_count(count0))
    manifest_case(
        "bad_zero_round_declared_with_rows", count_delta(-count0, round_index=0)
    )
    manifest_case(
        "bad_zero_hanchan_declared_rows",
        count_delta(+1, hanchan=1),
        hanchans=[h[0], z[1]],
    )

    def payload_rows(delta):
        def edit(manifest):
            manifest["payload"]["rows"] += delta

        return edit

    manifest_case("bad_payload_rows_declared_more", payload_rows(+1))
    manifest_case("bad_payload_rows_declared_less", payload_rows(-1))

    def round_ordinal(manifest):
        manifest["hanchans"][0]["rounds"][1]["round_ordinal"] = 3

    manifest_case("bad_round_ordinal_gap", round_ordinal)

    def duplicate_key(manifest):
        manifest["hanchans"][1]["placement"] = 0
        manifest["plan"][1][1] = 0

    manifest_case("bad_duplicate_hanchan_key", duplicate_key)

    # 負例: 外側の検査（再計算しない）
    target = base("bad_payload_digest", h[:2])
    data = bytearray((target / ROWS_FILENAME).read_bytes())
    data[10] = ord("X") if data[10] != ord("X") else ord("Y")
    (target / ROWS_FILENAME).write_bytes(bytes(data))

    target = base("bad_payload_bytes", h[:2])
    with (target / ROWS_FILENAME).open("ab") as stream:
        stream.write(b"\n")

    target = base("bad_extra_file", h[:2])
    (target / "extra.txt").write_text("x", encoding="utf-8")

    target = base("bad_missing_payload_file", h[:2])
    (target / ROWS_FILENAME).unlink()

    return cases


def _move_count(count0: int):
    """1局目の件数を1つ減らし2局目を1つ増やす（合計は同じ、境界がずれる）。"""

    def edit(manifest):
        rounds = manifest["hanchans"][0]["rounds"]
        rounds[0]["live_draw_count"] -= 1
        rounds[1]["live_draw_count"] += 1

    return edit


def verdict(read, source: Path) -> tuple[str, str]:
    try:
        read(source)
    except Exception as error:  # noqa: BLE001 - 判定の記録
        return type(error).__name__, str(error)
    return "accept", ""


# `231319e`の`read_live_draw_capture`で記録した判定（受理、または例外の型とmessage）。
EXPECTED_VERDICTS: dict[str, tuple[str, str]] = {
    "valid_two_hanchans": ("accept", ""),
    "valid_zero_hanchan_first": ("accept", ""),
    "valid_zero_hanchan_middle": ("accept", ""),
    "valid_zero_hanchan_last": ("accept", ""),
    "valid_zero_round_first": ("accept", ""),
    "valid_zero_round_middle": ("accept", ""),
    "valid_zero_round_last": ("accept", ""),
    "valid_all_zero_payload": ("accept", ""),
    "bad_missing_row": (
        "LiveDrawCaptureError",
        "row 3 identity is out of order or misplaced",
    ),
    "bad_extra_row_at_end": (
        "LiveDrawCaptureError",
        "payload has more rows than declared",
    ),
    "bad_duplicate_row": (
        "LiveDrawCaptureError",
        "row 4 identity is out of order or misplaced",
    ),
    "bad_swap_across_hanchan_boundary": (
        "LiveDrawCaptureError",
        "row 555 identity is out of order or misplaced",
    ),
    "bad_swap_within_round": (
        "LiveDrawCaptureError",
        "row 1 identity is out of order or misplaced",
    ),
    "bad_missing_final_newline": (
        "LiveDrawCaptureError",
        "payload must end with a newline",
    ),
    "bad_truncated_mid_line": (
        "LiveDrawCaptureError",
        "payload must end with a newline",
    ),
    "bad_invalid_utf8": ("LiveDrawCaptureError", "payload is not valid UTF-8"),
    "bad_truncated_utf8_sequence": (
        "LiveDrawCaptureError",
        "payload is not valid UTF-8",
    ),
    "bad_carriage_return": ("LiveDrawCaptureError", "row 2 is not canonical JSON"),
    "bad_unicode_line_separator": ("LiveDrawCaptureError", "row 2 is not valid JSON"),
    "bad_non_canonical_row": ("LiveDrawCaptureError", "row 2 is not canonical JSON"),
    "bad_row_in_zero_hanchan": (
        "LiveDrawCaptureError",
        "payload has more rows than declared",
    ),
    "bad_rows_in_all_zero_payload": ("LiveDrawCaptureError", "row fields are invalid"),
    "bad_declared_count_less": (
        "LiveDrawCaptureError",
        "row 69 identity is out of order or misplaced",
    ),
    "bad_declared_count_more": (
        "LiveDrawCaptureError",
        "row 70 identity is out of order or misplaced",
    ),
    "bad_declared_count_moved": (
        "LiveDrawCaptureError",
        "row 69 identity is out of order or misplaced",
    ),
    "bad_zero_round_declared_with_rows": (
        "LiveDrawCaptureError",
        "row 0 identity is out of order or misplaced",
    ),
    "bad_zero_hanchan_declared_rows": (
        "LiveDrawCaptureError",
        "payload has fewer rows than declared",
    ),
    "bad_payload_rows_declared_more": (
        "LiveDrawCaptureError",
        "payload row count differs from the manifest",
    ),
    "bad_payload_rows_declared_less": (
        "LiveDrawCaptureError",
        "payload row count differs from the manifest",
    ),
    "bad_round_ordinal_gap": (
        "LiveDrawCaptureError",
        "hanchans[0] round ordinals must be 1..n",
    ),
    "bad_duplicate_hanchan_key": (
        "LiveDrawCaptureError",
        "the hanchan plan must not repeat (seed, placement)",
    ),
    "bad_payload_digest": (
        "LiveDrawCaptureError",
        "payload digest differs from the manifest",
    ),
    "bad_payload_bytes": (
        "LiveDrawCaptureError",
        "payload byte count differs from the manifest",
    ),
    "bad_extra_file": ("LiveDrawCaptureError", "artifact file set is invalid"),
    "bad_missing_payload_file": (
        "LiveDrawCaptureError",
        "artifact file set is invalid",
    ),
}
