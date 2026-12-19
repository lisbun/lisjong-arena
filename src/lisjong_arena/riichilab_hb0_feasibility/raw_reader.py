"""上限付きの原本reader（lisjong-arena#647 C-6(2)・B5・F3）。

1卓の処理は次の順で、どのpassのbyteも`ByteBudget`へ計上する（計上する論理pass。R3）。

```text
read      : 原本をread-onlyで「manifestのbytes＋1」まで読む              c
gate      : 同じimmutable bufferをzlibでstream展開（上限を展開前に設定）  c + d
parse     : 展開したtextをstrict JSONLとして1回だけ走査                    d
validate  : 既存の`validate_mjai_log`。内部で同じbufferを再展開し（c + d）、
            そのtextをもう一度strict parseする（d）                      c + 2d
合計                                                                      3c + 4d
```

展開を始める前に、展開後sizeの上限`d_max`を、残枠（read後の残り`R`）と圧縮比から
決める: `d_max = min((R - 2c) // 4, 200c, R - c - 1)`。成功時の残りpass（2c + 4d）と、
上限検出用の1 byteを含む失敗時のgate（c + d_max + 1）の両方が残枠に収まる。
gateは入力と出力を、失敗した場合も失敗までの分を計上する。zlibが例外で出力を
返さない呼び出しは、その要求上限を保守値として計上する。

`validate_mjai_log`は外側の上限を持たないため、gateで`d`を確定させ、残りのpassが
残枠に収まると分かってからだけ呼ぶ。既存のvalidator / parserは変更しない。
"""

import math
import zlib
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from lisjong_arena.riichilab_corpus.models import CorpusError
from lisjong_arena.riichilab_corpus.validation import (
    ValidationResult,
    validate_mjai_log,
)
from lisjong_arena.riichilab_hb0_feasibility.guards import (
    GAME_BYTE_CAP,
    ByteBudget,
    Hb0Stop,
    read_regular_file,
    require,
    strict_json_loads,
)
from lisjong_arena.riichilab_hb0_feasibility.manifest import PilotGame

COMPRESSION_RATIO_CAP = 200
_GZIP_ONLY_WBITS = 16 + zlib.MAX_WBITS
_DECOMPRESS_STEP = 64 * 1024
_SEATS = (0, 1, 2, 3)


@dataclass(frozen=True, slots=True)
class GameRecords:
    """検証済みの1卓。`events[i]`は原本JSONLのi行目（0始まり）に1対1で対応する。"""

    events: tuple[dict[str, object], ...]
    validation: ValidationResult
    compressed_bytes: int
    decompressed_bytes: int


def bounded_gunzip(
    payload: bytes, *, output_limit: int, budget: ByteBudget | None = None
) -> bytes:
    """単一memberのgzipを、出力`output_limit` byteまでに制限して展開する。

    上限は展開を始める前に`max_length`として与え（1回の要求は64 KiB以下）、
    `output_limit + 1` byte目が出た時点で止める。CRC・ISIZEはzlibが検査する。
    終端前の切断、2つ目のmember、終端後の余剰byteは拒否する。

    `budget`を渡すと、入力を最初に、出力を生じるたびに計上する。失敗しても、
    それまでの分は計上済みである。zlibが例外を出した呼び出しの出力は取れない
    ため、その要求上限を保守値（`charge_upper_bound`）として計上する。
    呼び出し側は`len(payload) + output_limit + 1`が残枠に収まるようにする。
    """
    require(type(output_limit) is int and output_limit > 0, "decompress_limit_invalid")
    if budget is not None:
        budget.charge(len(payload))
    decompressor = zlib.decompressobj(wbits=_GZIP_ONLY_WBITS)
    chunks = []
    produced = 0
    pending = payload
    while not decompressor.eof:
        before = len(pending)
        request = min(_DECOMPRESS_STEP, output_limit + 1 - produced)
        try:
            chunk = decompressor.decompress(pending, request)
        except zlib.error:
            if budget is not None:
                budget.charge_upper_bound(request)
            raise Hb0Stop("gzip_invalid") from None
        if budget is not None:
            budget.charge(len(chunk))
        pending = decompressor.unconsumed_tail
        produced += len(chunk)
        require(produced <= output_limit, "decompressed_size_over_limit")
        chunks.append(chunk)
        if not chunk and (not pending or len(pending) == before):
            break
    require(decompressor.eof, "gzip_truncated")
    require(
        not decompressor.unused_data and not decompressor.unconsumed_tail,
        "gzip_trailing_data_or_extra_member",
    )
    return b"".join(chunks)


def parse_strict_jsonl(decoded: bytes) -> tuple[dict[str, object], ...]:
    """LF区切りのstrict JSONL。1行が1 record（空行・曖昧な行区切りは拒否）。"""
    require(len(decoded) > 0, "raw_empty")
    try:
        text = decoded.decode("utf-8")
    except UnicodeDecodeError:
        raise Hb0Stop("raw_not_utf8") from None
    records = text.split("\n")
    if text.endswith("\n"):
        records.pop()
    require(all(record.strip() for record in records) and records, "raw_empty_record")
    # 既存parserの`str.splitlines()`と同じ行数であることを要求し、record番号の
    # 1対1対応を保つ（U+2028等の別の行区切りを含むrecordを拒否する）。
    require(len(records) == len(text.splitlines()), "raw_record_separator_ambiguous")
    events = []
    for record in records:
        value = strict_json_loads(record, invalid_reason="raw_not_json")
        require(type(value) is dict, "raw_record_not_object")
        assert isinstance(value, dict)
        kind = value.get("type")
        require(type(kind) is str and kind, "raw_record_without_type")
        events.append(value)
    return tuple(events)


def read_game(source_dir: Path, game: PilotGame, budget: ByteBudget) -> GameRecords:
    """1卓を読み、hash照合・上限付き展開・strict parse・既存validatorを通す。

    `budget.begin_game()`の後に呼ぶ。失敗はすべて`Hb0Stop`である。
    """
    require(budget.game_open, "budget_game_not_open")
    payload = read_regular_file(
        source_dir,
        game.raw_parts,
        declared_size=game.raw_bytes,
        cap=GAME_BYTE_CAP,
        budget=budget,
    )
    require(sha256(payload).hexdigest() == game.raw_sha256, "raw_digest_mismatch")
    compressed = len(payload)

    # 残りのpassは 2c + 4d。展開を始める前に、dの上限を残枠と圧縮比から決める。
    # 失敗時のgate（c + d_max + 1）も残枠に収める。
    remaining = budget.remaining()
    by_ratio = COMPRESSION_RATIO_CAP * compressed
    output_limit = min(
        (remaining - 2 * compressed) // 4, by_ratio, remaining - compressed - 1
    )
    require(output_limit > 0, budget.binding_limit_reason())
    try:
        decoded = bounded_gunzip(payload, output_limit=output_limit, budget=budget)
    except Hb0Stop as stop:
        if stop.reason == "decompressed_size_over_limit":
            if output_limit == by_ratio:
                raise Hb0Stop("compression_ratio_exceeded") from None
            raise Hb0Stop(budget.binding_limit_reason()) from None
        raise
    ratio = len(decoded) / compressed
    require(
        math.isfinite(ratio) and ratio <= COMPRESSION_RATIO_CAP,
        "compression_ratio_exceeded",
    )

    budget.charge(len(decoded))
    events = parse_strict_jsonl(decoded)

    # 既存validator: 再展開（c + d）と、そのtextのstrict parse（d）。
    budget.charge(compressed + 2 * len(decoded))
    try:
        validation = validate_mjai_log(payload, seats=_SEATS)
    except CorpusError:
        raise Hb0Stop("raw_validation_failed") from None
    require(validation.event_count == len(events), "raw_validation_event_count")
    return GameRecords(
        events=events,
        validation=validation,
        compressed_bytes=compressed,
        decompressed_bytes=len(decoded),
    )


__all__ = [
    "COMPRESSION_RATIO_CAP",
    "GameRecords",
    "bounded_gunzip",
    "parse_strict_jsonl",
    "read_game",
]
