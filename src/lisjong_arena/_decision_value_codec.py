"""``PolicyInput`` / ``InternalAction``の値とJSON値の相互変換。

``lisjong_arena.durable_local_game_record``が所有するwire形式をそのまま切り出した
もので、形式・検証・error型は変えていない。依存はlisjongのPolicy契約と
``_artifact_io``だけであり、RiichiEnvをimportしない。RiichiEnvのnative moduleを
読み込めない環境のconsumer（lisjong-play #60）が、保存済みの記録を読めるようにする
ためである（lisjong-arena #663）。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from lisjong.policy_contract import (
    AnkanAction,
    ChiAction,
    DaiminkanAction,
    Discard,
    DiscardAction,
    InternalAction,
    KakanAction,
    KyuushuKyuuhaiAction,
    MeldKind,
    OwnHandState,
    PassAction,
    PlayerPublicState,
    PolicyInput,
    PonAction,
    PublicMeld,
    RiichiAction,
    RiichiState,
    RonAction,
    RoundState,
    Seat,
    Tile,
    TileCategory,
    TileType,
    TsumoAction,
    Wind,
)

from lisjong_arena._artifact_io import (
    ArtifactValidationError,
    expect_bool,
    expect_int,
    expect_list,
    expect_object,
    expect_str,
)

LOCAL_GAME_RECORD_SCHEMA_VERSION = 2
"""旧version 2の識別子。明示保存・互換読込と旧wire consumerのため維持する。"""
LOCAL_GAME_RECORD_SCHEMA_VERSION_WITH_RIICHI_DECLARATION = 3
"""各playerのリーチ宣言牌の位置（lisjong #301）を保存するschema version。

新規保存の既定（lisjong-arena #493）。入力の値の有無で形式を切り替えない。
"""
_DECLARATION_ORDER_KEY = "riichi_declaration_discard_order"


class DurableLocalGameRecordError(ArtifactValidationError):
    """durable local game recordを生成・検証・readbackできない場合。"""


def _construct(factory, context: str, **values):
    try:
        return factory(**values)
    except (TypeError, ValueError) as exc:
        raise DurableLocalGameRecordError(f"{context} is invalid: {exc}") from exc


def _parse_seat(value: object, context: str) -> Seat:
    raw = expect_int(value, context)
    try:
        return Seat(raw)
    except ValueError:
        raise DurableLocalGameRecordError(f"{context} is not a valid seat") from None


def _parse_enum(enum_type: type, value: object, context: str):
    raw = expect_str(value, context)
    try:
        return enum_type(raw)
    except ValueError:
        raise DurableLocalGameRecordError(
            f"{context} has an unsupported value: {raw!r}"
        ) from None


def _tile_to_value(tile: object, context: str) -> dict[str, object]:
    if not isinstance(tile, Tile):
        raise DurableLocalGameRecordError(f"{context} must be a Tile")
    return {
        "category": tile.tile_type.category.value,
        "is_red": tile.is_red,
        "rank": tile.tile_type.rank,
    }


_TILE_KEYS = {"category", "is_red", "rank"}


def _parse_tile(value: object, context: str) -> Tile:
    raw = expect_object(value, _TILE_KEYS, context)
    category = _parse_enum(TileCategory, raw["category"], f"{context}.category")
    return _construct(
        Tile,
        context,
        tile_type=_construct(
            TileType,
            f"{context}.tile_type",
            category=category,
            rank=expect_int(raw["rank"], f"{context}.rank"),
        ),
        is_red=expect_bool(raw["is_red"], f"{context}.is_red"),
    )


def _tiles_to_value(values: Sequence[Tile], context: str) -> list[dict[str, object]]:
    return [
        _tile_to_value(tile, f"{context}[{index}]") for index, tile in enumerate(values)
    ]


def _parse_tiles(value: object, context: str) -> tuple[Tile, ...]:
    return tuple(
        _parse_tile(item, f"{context}[{index}]")
        for index, item in enumerate(expect_list(value, context))
    )


_ACTION_TYPES: dict[type, str] = {
    DiscardAction: "discard",
    RiichiAction: "riichi",
    ChiAction: "chi",
    PonAction: "pon",
    DaiminkanAction: "daiminkan",
    AnkanAction: "ankan",
    KakanAction: "kakan",
    RonAction: "ron",
    TsumoAction: "tsumo",
    PassAction: "pass",
    KyuushuKyuuhaiAction: "kyuushu-kyuuhai",
}


def _action_to_value(action: object, context: str) -> dict[str, object]:
    kind = _ACTION_TYPES.get(type(action))
    if kind is None:
        raise DurableLocalGameRecordError(
            f"{context} has unsupported InternalAction type {type(action).__name__}"
        )
    value: dict[str, object] = {"actor": int(action.actor), "kind": kind}
    if isinstance(action, DiscardAction):
        value.update(
            tile=_tile_to_value(action.tile, f"{context}.tile"),
            tsumogiri=action.tsumogiri,
        )
    elif isinstance(action, (ChiAction, PonAction, DaiminkanAction)):
        value.update(
            target=int(action.target),
            called_tile=_tile_to_value(action.called_tile, f"{context}.called_tile"),
            consumed_tiles=_tiles_to_value(
                action.consumed_tiles, f"{context}.consumed_tiles"
            ),
        )
    elif isinstance(action, AnkanAction):
        value["tiles"] = _tiles_to_value(action.tiles, f"{context}.tiles")
    elif isinstance(action, KakanAction):
        value.update(
            added_tile=_tile_to_value(action.added_tile, f"{context}.added_tile"),
            from_seat=int(action.from_seat),
            called_tile=_tile_to_value(action.called_tile, f"{context}.called_tile"),
        )
    elif isinstance(action, RonAction):
        value.update(
            target=int(action.target),
            winning_tile=_tile_to_value(action.winning_tile, f"{context}.winning_tile"),
        )
    elif isinstance(action, TsumoAction):
        value["winning_tile"] = _tile_to_value(
            action.winning_tile, f"{context}.winning_tile"
        )
    return value


_ACTION_KEYS = {
    "discard": {"actor", "kind", "tile", "tsumogiri"},
    "riichi": {"actor", "kind"},
    "chi": {"actor", "kind", "target", "called_tile", "consumed_tiles"},
    "pon": {"actor", "kind", "target", "called_tile", "consumed_tiles"},
    "daiminkan": {"actor", "kind", "target", "called_tile", "consumed_tiles"},
    "ankan": {"actor", "kind", "tiles"},
    "kakan": {"actor", "kind", "added_tile", "from_seat", "called_tile"},
    "ron": {"actor", "kind", "target", "winning_tile"},
    "tsumo": {"actor", "kind", "winning_tile"},
    "pass": {"actor", "kind"},
    "kyuushu-kyuuhai": {"actor", "kind"},
}


def _parse_action(value: object, context: str) -> InternalAction:
    if type(value) is not dict:
        raise DurableLocalGameRecordError(f"{context} must be an object")
    kind = expect_str(value.get("kind"), f"{context}.kind")
    keys = _ACTION_KEYS.get(kind)
    if keys is None:
        raise DurableLocalGameRecordError(f"{context}.kind is unsupported: {kind!r}")
    raw = expect_object(value, keys, context)
    actor = _parse_seat(raw["actor"], f"{context}.actor")
    common = {"actor": actor}
    if kind == "discard":
        return _construct(
            DiscardAction,
            context,
            **common,
            tile=_parse_tile(raw["tile"], f"{context}.tile"),
            tsumogiri=expect_bool(raw["tsumogiri"], f"{context}.tsumogiri"),
        )
    if kind in ("chi", "pon", "daiminkan"):
        cls = {"chi": ChiAction, "pon": PonAction, "daiminkan": DaiminkanAction}[kind]
        return _construct(
            cls,
            context,
            **common,
            target=_parse_seat(raw["target"], f"{context}.target"),
            called_tile=_parse_tile(raw["called_tile"], f"{context}.called_tile"),
            consumed_tiles=_parse_tiles(
                raw["consumed_tiles"], f"{context}.consumed_tiles"
            ),
        )
    if kind == "ankan":
        return _construct(
            AnkanAction,
            context,
            **common,
            tiles=_parse_tiles(raw["tiles"], f"{context}.tiles"),
        )
    if kind == "kakan":
        return _construct(
            KakanAction,
            context,
            **common,
            added_tile=_parse_tile(raw["added_tile"], f"{context}.added_tile"),
            from_seat=_parse_seat(raw["from_seat"], f"{context}.from_seat"),
            called_tile=_parse_tile(raw["called_tile"], f"{context}.called_tile"),
        )
    if kind == "ron":
        return _construct(
            RonAction,
            context,
            **common,
            target=_parse_seat(raw["target"], f"{context}.target"),
            winning_tile=_parse_tile(raw["winning_tile"], f"{context}.winning_tile"),
        )
    if kind == "tsumo":
        return _construct(
            TsumoAction,
            context,
            **common,
            winning_tile=_parse_tile(raw["winning_tile"], f"{context}.winning_tile"),
        )
    cls = {
        "riichi": RiichiAction,
        "pass": PassAction,
        "kyuushu-kyuuhai": KyuushuKyuuhaiAction,
    }[kind]
    return _construct(cls, context, **common)


def _discard_to_value(discard: Discard, context: str) -> dict[str, object]:
    return {
        "called_by": None if discard.called_by is None else int(discard.called_by),
        "order": discard.order,
        "tile": _tile_to_value(discard.tile, f"{context}.tile"),
        "tsumogiri": discard.tsumogiri,
    }


_DISCARD_KEYS = {"called_by", "order", "tile", "tsumogiri"}


def _parse_discard(value: object, context: str) -> Discard:
    raw = expect_object(value, _DISCARD_KEYS, context)
    return _construct(
        Discard,
        context,
        tile=_parse_tile(raw["tile"], f"{context}.tile"),
        tsumogiri=expect_bool(raw["tsumogiri"], f"{context}.tsumogiri"),
        order=expect_int(raw["order"], f"{context}.order"),
        called_by=None
        if raw["called_by"] is None
        else _parse_seat(raw["called_by"], f"{context}.called_by"),
    )


def _meld_to_value(meld: PublicMeld, context: str) -> dict[str, object]:
    return {
        "called_tile": None
        if meld.called_tile is None
        else _tile_to_value(meld.called_tile, f"{context}.called_tile"),
        "from_seat": None if meld.from_seat is None else int(meld.from_seat),
        "kind": meld.kind.value,
        "tiles": _tiles_to_value(meld.tiles, f"{context}.tiles"),
    }


_MELD_KEYS = {"called_tile", "from_seat", "kind", "tiles"}


def _parse_meld(value: object, context: str) -> PublicMeld:
    raw = expect_object(value, _MELD_KEYS, context)
    return _construct(
        PublicMeld,
        context,
        kind=_parse_enum(MeldKind, raw["kind"], f"{context}.kind"),
        tiles=_parse_tiles(raw["tiles"], f"{context}.tiles"),
        from_seat=None
        if raw["from_seat"] is None
        else _parse_seat(raw["from_seat"], f"{context}.from_seat"),
        called_tile=None
        if raw["called_tile"] is None
        else _parse_tile(raw["called_tile"], f"{context}.called_tile"),
    )


def _policy_input_to_value(policy_input: PolicyInput) -> dict[str, object]:
    if not isinstance(policy_input, PolicyInput):
        raise DurableLocalGameRecordError("policy_input must be a PolicyInput")
    # この形式はリーチ宣言牌の位置（lisjong #301）を持たない。値を落として保存すると、
    # 読み戻した入力から導く確定安全牌が変わりうるので、値を持つ入力は拒否する
    # （lisjong-arena #493）。lisjongのpinがfield追加前でも動くようgetattrで読む。
    for seat, player in enumerate(policy_input.players):
        if getattr(player, "riichi_declaration_discard_order", None) is not None:
            raise DurableLocalGameRecordError(
                f"policy_input.players[{seat}].riichi_declaration_discard_order "
                "cannot be stored in this record schema"
            )
    round_state = policy_input.round
    return {
        "own_hand": {
            "concealed_tiles": _tiles_to_value(
                policy_input.own_hand.concealed_tiles,
                "policy_input.own_hand.concealed_tiles",
            ),
            "drawn_tile": None
            if policy_input.own_hand.drawn_tile is None
            else _tile_to_value(
                policy_input.own_hand.drawn_tile, "policy_input.own_hand.drawn_tile"
            ),
        },
        "players": [
            {
                "discards": [
                    _discard_to_value(
                        item, f"policy_input.players[{seat}].discards[{index}]"
                    )
                    for index, item in enumerate(player.discards)
                ],
                "melds": [
                    _meld_to_value(item, f"policy_input.players[{seat}].melds[{index}]")
                    for index, item in enumerate(player.melds)
                ],
                "riichi": player.riichi.value,
                "score": player.score,
            }
            for seat, player in enumerate(policy_input.players)
        ],
        "round": {
            "dealer_seat": int(round_state.dealer_seat),
            "dora_indicators": _tiles_to_value(
                round_state.dora_indicators, "policy_input.round.dora_indicators"
            ),
            "hand_number": round_state.hand_number,
            "honba": round_state.honba,
            "live_wall_tiles_remaining": round_state.live_wall_tiles_remaining,
            "riichi_sticks": round_state.riichi_sticks,
            "round_wind": round_state.round_wind.value,
        },
        "self_seat": int(policy_input.self_seat),
    }


def _policy_input_to_value_v3(policy_input: PolicyInput) -> dict[str, object]:
    """schema version 3の射影。v2の全fieldに加え、各playerに宣言牌の位置を必ず持つ。"""
    if not isinstance(policy_input, PolicyInput):
        raise DurableLocalGameRecordError("policy_input must be a PolicyInput")
    value = _policy_input_to_value(
        replace(
            policy_input,
            players=tuple(
                replace(player, riichi_declaration_discard_order=None)
                for player in policy_input.players
            ),
        )
    )
    for projected, player in zip(value["players"], policy_input.players, strict=True):
        projected[_DECLARATION_ORDER_KEY] = player.riichi_declaration_discard_order
    return value


_POLICY_INPUT_KEYS = {"own_hand", "players", "round", "self_seat"}
_OWN_HAND_KEYS = {"concealed_tiles", "drawn_tile"}
_PLAYER_KEYS = {"discards", "melds", "riichi", "score"}
_PLAYER_KEYS_V3 = _PLAYER_KEYS | {_DECLARATION_ORDER_KEY}
_ROUND_KEYS = {
    "dealer_seat",
    "dora_indicators",
    "hand_number",
    "honba",
    "live_wall_tiles_remaining",
    "riichi_sticks",
    "round_wind",
}


def _parse_policy_input(
    value: object,
    context: str,
    *,
    schema_version: int = LOCAL_GAME_RECORD_SCHEMA_VERSION,
) -> PolicyInput:
    """記録のschema versionに応じて厳密にparseする。

    version 2は宣言牌の位置のfieldを持たず、復元した値は`None`になる（互換読み込み）。
    version 3は全playerにfieldを必須とする。どちらも未知のfieldを拒否する。
    """
    if schema_version == LOCAL_GAME_RECORD_SCHEMA_VERSION:
        player_keys = _PLAYER_KEYS
    elif schema_version == LOCAL_GAME_RECORD_SCHEMA_VERSION_WITH_RIICHI_DECLARATION:
        player_keys = _PLAYER_KEYS_V3
    else:
        raise DurableLocalGameRecordError("unsupported record schema version")
    raw = expect_object(value, _POLICY_INPUT_KEYS, context)
    round_raw = expect_object(raw["round"], _ROUND_KEYS, f"{context}.round")
    own_raw = expect_object(raw["own_hand"], _OWN_HAND_KEYS, f"{context}.own_hand")
    players_raw = expect_list(raw["players"], f"{context}.players")
    players = []
    for index, item in enumerate(players_raw):
        player_context = f"{context}.players[{index}]"
        player = expect_object(item, player_keys, player_context)
        declaration_order = player.get(_DECLARATION_ORDER_KEY)
        if declaration_order is not None:
            declaration_order = expect_int(
                declaration_order, f"{player_context}.{_DECLARATION_ORDER_KEY}"
            )
        players.append(
            _construct(
                PlayerPublicState,
                player_context,
                score=expect_int(player["score"], f"{player_context}.score"),
                discards=tuple(
                    _parse_discard(row, f"{player_context}.discards[{row_index}]")
                    for row_index, row in enumerate(
                        expect_list(player["discards"], f"{player_context}.discards")
                    )
                ),
                melds=tuple(
                    _parse_meld(row, f"{player_context}.melds[{row_index}]")
                    for row_index, row in enumerate(
                        expect_list(player["melds"], f"{player_context}.melds")
                    )
                ),
                riichi=_parse_enum(
                    RiichiState, player["riichi"], f"{player_context}.riichi"
                ),
                riichi_declaration_discard_order=declaration_order,
            )
        )
    drawn = own_raw["drawn_tile"]
    return _construct(
        PolicyInput,
        context,
        self_seat=_parse_seat(raw["self_seat"], f"{context}.self_seat"),
        round=_construct(
            RoundState,
            f"{context}.round",
            round_wind=_parse_enum(
                Wind, round_raw["round_wind"], f"{context}.round.round_wind"
            ),
            hand_number=expect_int(
                round_raw["hand_number"], f"{context}.round.hand_number"
            ),
            dealer_seat=_parse_seat(
                round_raw["dealer_seat"], f"{context}.round.dealer_seat"
            ),
            honba=expect_int(round_raw["honba"], f"{context}.round.honba"),
            riichi_sticks=expect_int(
                round_raw["riichi_sticks"], f"{context}.round.riichi_sticks"
            ),
            dora_indicators=_parse_tiles(
                round_raw["dora_indicators"], f"{context}.round.dora_indicators"
            ),
            live_wall_tiles_remaining=expect_int(
                round_raw["live_wall_tiles_remaining"],
                f"{context}.round.live_wall_tiles_remaining",
            ),
        ),
        players=tuple(players),
        own_hand=_construct(
            OwnHandState,
            f"{context}.own_hand",
            concealed_tiles=_parse_tiles(
                own_raw["concealed_tiles"], f"{context}.own_hand.concealed_tiles"
            ),
            drawn_tile=None
            if drawn is None
            else _parse_tile(drawn, f"{context}.own_hand.drawn_tile"),
        ),
    )
