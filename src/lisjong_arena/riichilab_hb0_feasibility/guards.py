"""HB0のfail-closed guard: STOP理由、byte予算、path検査、上限付き読込、strict JSON。

lisjong-arena#647のF3（§6の原文）に従い、byte上限は1卓ごとに全passの実読・展開の
入出力・text走査を合算して2 MiB、run全体で512 MiB以下とする。上限に達する前に
止め、上限を超えたあとに数え直したり、条件を緩めたりしない（R3）。

- 実読は、各`os.read`の要求長を残枠以下に制限してから行う。EOF確認の1 byteも
  残枠に含める。したがって実際に読んだbyteは必ず計上できる。
- 失敗したpassも、失敗までに生じたbyteを計上する。正確な量が取れない場合
  （zlibが例外で出力を返さない場合）は、その呼び出しの要求上限を保守値として
  計上し、`upper_bound_charged`で区別する。

STOP理由は固定のreason codeだけを持ち、UUID・path・raw値を含めない。
"""

import json
import math
import os
import stat
from pathlib import Path

GAME_BYTE_CAP = 2 * 1024 * 1024
"""1卓あたりの全pass合算のbyte上限（§6）。"""

RUN_BYTE_CEILING = 512 * 1024 * 1024
"""run全体のbyte上限の天井（§6）。実行票はこれ以下の値だけを渡せる。"""

_READ_CHUNK = 64 * 1024
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_OPEN_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_CLOEXEC", 0)
)


class Hb0Stop(Exception):
    """run全体をSTOP / INVALIDにする条件。部分結果を採用しない。"""

    def __init__(self, reason: str) -> None:
        if type(reason) is not str or not reason:
            raise ValueError("a STOP reason must be a non-empty string")
        super().__init__(reason)
        self.reason = reason


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise Hb0Stop(reason)


class ByteBudget:
    """1卓ごと（全pass合算）とrun全体のbyte計上。

    計上の対象は、ファイルから実際に読んだbyte、展開の入力と出力、strict parserが
    走査するtext、既存validatorの内部で行われる再展開の入力と出力・text走査である。
    `charge()`は上限を超える量を計上せずにSTOPする。`charge_upper_bound()`は
    正確な量が取れないときの保守値で、`upper_bound_charged`にも足す。
    """

    def __init__(self, run_limit: int) -> None:
        if type(run_limit) is not int or not 0 < run_limit <= RUN_BYTE_CEILING:
            raise ValueError("run_limit must be a positive int within the ceiling")
        self.run_limit = run_limit
        self.run_used = 0
        self.max_game_used = 0
        self.upper_bound_charged = 0
        self._game_used: int | None = None

    @property
    def game_open(self) -> bool:
        return self._game_used is not None

    def begin_game(self) -> None:
        require(self._game_used is None, "budget_game_already_open")
        self._game_used = 0

    def end_game(self) -> None:
        require(self._game_used is not None, "budget_game_not_open")
        assert self._game_used is not None
        self.max_game_used = max(self.max_game_used, self._game_used)
        self._game_used = None

    @property
    def peak_game_used(self) -> int:
        """これまでの卓（STOP時は途中の卓を含む）の最大計上量。"""
        current = 0 if self._game_used is None else self._game_used
        return max(self.max_game_used, current)

    def remaining(self) -> int:
        run_left = self.run_limit - self.run_used
        if self._game_used is None:
            return run_left
        return min(run_left, GAME_BYTE_CAP - self._game_used)

    def binding_limit_reason(self) -> str:
        """いま残枠を決めている上限のSTOP理由。"""
        run_left = self.run_limit - self.run_used
        if self._game_used is not None and GAME_BYTE_CAP - self._game_used <= run_left:
            return "game_byte_cap_exceeded"
        return "run_byte_limit_exceeded"

    def charge(self, amount: int) -> None:
        if type(amount) is not int or amount < 0:
            raise ValueError("a byte charge must be a non-negative int")
        if self._game_used is not None and amount > GAME_BYTE_CAP - self._game_used:
            raise Hb0Stop("game_byte_cap_exceeded")
        if amount > self.run_limit - self.run_used:
            raise Hb0Stop("run_byte_limit_exceeded")
        self.run_used += amount
        if self._game_used is not None:
            self._game_used += amount

    def charge_upper_bound(self, amount: int) -> None:
        """実測できない消費を、上限値として計上する（区別して記録する）。"""
        self.charge(amount)
        self.upper_bound_charged += amount


def _is_link_or_reparse(status: os.stat_result) -> bool:
    attributes = getattr(status, "st_file_attributes", 0)
    return stat.S_ISLNK(status.st_mode) or bool(attributes & _REPARSE_POINT)


def _lstat(path: Path, missing_reason: str) -> os.stat_result:
    try:
        return os.lstat(path)
    except FileNotFoundError:
        raise Hb0Stop(missing_reason) from None
    except OSError:
        raise Hb0Stop("path_not_accessible") from None


def require_plain_directory(path: Path) -> None:
    """絶対pathで、祖先を含む全componentがlink / reparse pointでないdirectory。"""
    require(isinstance(path, Path) and path.is_absolute(), "path_not_absolute")
    require(".." not in path.parts, "path_not_normalized")
    status = None
    for component in (*reversed(path.parents), path):
        status = _lstat(component, "path_component_missing")
        require(not _is_link_or_reparse(status), "path_component_is_link")
    assert status is not None
    require(stat.S_ISDIR(status.st_mode), "path_not_directory")


def _contained_path(directory: Path, parts: tuple[str, ...]) -> Path:
    """`directory`の下のpath。各partは単一のnameで、途中componentもlinkでない。"""
    require(len(parts) > 0, "relative_path_empty")
    current = directory
    for position, part in enumerate(parts):
        require(
            type(part) is str
            and part not in ("", ".", "..")
            and "/" not in part
            and "\\" not in part
            and ":" not in part
            and "\x00" not in part,
            "relative_path_invalid",
        )
        current = current / part
        if position < len(parts) - 1:
            status = _lstat(current, "path_component_missing")
            require(not _is_link_or_reparse(status), "path_component_is_link")
            require(stat.S_ISDIR(status.st_mode), "path_not_directory")
    real_directory = os.path.realpath(directory)
    real_target = os.path.realpath(current)
    try:
        inside = os.path.commonpath([real_directory, real_target]) == real_directory
    except ValueError:
        inside = False
    require(inside, "path_outside_directory")
    return current


def stat_regular_file(directory: Path, parts: tuple[str, ...]) -> os.stat_result:
    """openせずに、containment・regular file・非linkを確かめる（preflight用）。"""
    target = _contained_path(directory, parts)
    status = _lstat(target, "file_missing")
    require(
        stat.S_ISREG(status.st_mode) and not _is_link_or_reparse(status),
        "file_not_regular",
    )
    return status


def read_regular_file(
    directory: Path,
    parts: tuple[str, ...],
    *,
    declared_size: int | None,
    cap: int,
    budget: ByteBudget,
) -> bytes:
    """上限付きでread-onlyに読む。読んだbyteはすべて`budget`へ計上する。

    `require_plain_directory(directory)`を済ませてから呼ぶ。読込上限は
    「size＋1」（sizeは宣言値。宣言がなければ`lstat`の値で、固定cap以下）で、
    EOF確認の1 byteを含めて残枠に収まらなければopenせずにSTOPする。各`os.read`の
    要求長も残枠以下に制限する。openの前後でregular file・同一identity（device・
    inode・size）を確かめ、TOCTOUでの差し替えを拒否する。fileが伸びても、
    読むのは「size＋1」までで、その分も計上したうえでsize不一致としてSTOPする。
    """
    target = _contained_path(directory, parts)
    before = _lstat(target, "file_missing")
    require(
        stat.S_ISREG(before.st_mode) and not _is_link_or_reparse(before),
        "file_not_regular",
    )
    if declared_size is None:
        require(before.st_size <= cap, "file_over_cap")
        expected = before.st_size
    else:
        require(
            type(declared_size) is int and 0 < declared_size <= cap,
            "declared_size_invalid",
        )
        require(before.st_size == declared_size, "file_size_mismatch")
        expected = declared_size
    limit = expected + 1
    require(limit <= budget.remaining(), "byte_budget_insufficient_for_read")

    try:
        descriptor = os.open(target, _OPEN_FLAGS)
    except OSError:
        raise Hb0Stop("file_open_failed") from None
    chunks = []
    total = 0
    try:
        after = os.fstat(descriptor)
        require(
            stat.S_ISREG(after.st_mode)
            and (after.st_dev, after.st_ino, after.st_size)
            == (before.st_dev, before.st_ino, before.st_size),
            "file_changed_during_open",
        )
        while total < limit:
            request = min(_READ_CHUNK, limit - total)
            require(request <= budget.remaining(), budget.binding_limit_reason())
            chunk = os.read(descriptor, request)
            if not chunk:
                break
            budget.charge(len(chunk))
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(descriptor)
    data = b"".join(chunks)
    if declared_size is None:
        require(len(data) == expected, "file_size_changed")
    else:
        require(len(data) == declared_size, "file_size_mismatch")
    return data


def _finite_float(text: str) -> float:
    value = float(text)
    require(math.isfinite(value), "non_finite_json_number")
    return value


def _reject_constant(_text: str) -> None:
    raise Hb0Stop("non_finite_json_number")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        require(key not in result, "duplicate_json_key")
        result[key] = value
    return result


def strict_json_loads(text: str, *, invalid_reason: str) -> object:
    """重複key・非有限値（NaN / Infinity、`1e999`のようなoverflowを含む）を拒否する。"""
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_finite_float,
        )
    except ValueError, RecursionError:
        raise Hb0Stop(invalid_reason) from None


__all__ = [
    "GAME_BYTE_CAP",
    "RUN_BYTE_CEILING",
    "ByteBudget",
    "Hb0Stop",
    "read_regular_file",
    "require",
    "require_plain_directory",
    "stat_regular_file",
    "strict_json_loads",
]
