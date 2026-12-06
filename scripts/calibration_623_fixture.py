"""Deterministic, synthetic V1 workload. No game runner or stored evaluation inputs."""

import hashlib
import random
import sys
from functools import lru_cache
from pathlib import Path

from lisjong_engine.seat import Seat

from lisjong_arena.lisjong_engine.live_draw_capture import (
    ROW_SCHEMA,
    CapturedHanchan,
    CapturedRound,
)

ROWS = 495
BASE = 623_000_000
WINDS = ("east", "south", "west", "north")


@lru_cache(maxsize=2)
def settlement_script(special):
    # Reuse the hand-authored settlement unit fixtures. No policy chooses an action.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
    try:
        from _engine_aabb_record_fixtures import SCRIPT_X, SCRIPT_Y, play
    finally:
        sys.path.pop(0)
    return play, SCRIPT_Y if special else SCRIPT_X


def board(seed, placement, index, ordinal, draw, dealer, wind):
    # Mirrored placements have identical background V inputs. Only the anchor
    # differs, giving known nonzero TRAIN covariance without selecting on results.
    pair = min(placement, 5 - placement)
    shape_group = pair if seed < BASE + 100 else placement
    rng = random.Random(((seed * 6 + shape_group) * ROWS) + index)
    anchor = pair == 0 and index == 0
    drawer = index % 4
    melds = [[] for _ in range(4)]
    deck = list(range(136))
    rng.shuffle(deck)
    if anchor:
        orphans = (0, 8, 9, 17, 18, 26, *range(27, 34))
        hand = [4 * t for t in orphans]
        good = placement == (0 if seed % 2 else 5)
        tile = 1 if good else 4
        deck = [t for t in deck if t not in hand and t not in (1, 4)]
        hands = [hand] + [deck[i : i + 13] for i in (0, 13, 26)]
        dora = [deck[39]]
        discarded = []
    else:
        if index % 3 == 0:
            quad = list(range(4 * (index % 34), 4 * (index % 34) + 4))
            deck = [t for t in deck if t not in quad]
            melds[drawer].append(
                dict(meld_type="ankan", tiles=quad, called_tile=None, source_seat=None)
            )
        hands = []
        for seat in range(4):
            size = 13 - 3 * len(melds[seat])
            hands.append(deck[:size])
            del deck[:size]
        tile = deck.pop()
        dora = [deck.pop() for _ in range(1 + len(melds[drawer]))]
        discarded = deck[: index % 41]
    seats = [
        dict(
            seat=s,
            seat_wind=WINDS[(s - dealer) % 4],
            hand_tiles=hands[s],
            discards=[
                dict(tile=t, is_tsumogiri=False, called_by=None)
                for t in discarded[s::4]
            ],
            melds=melds[s],
            drawn_tile=None,
            drawn_tile_source=None,
            is_ippatsu=False,
            riichi_status="none",
            missed_ron_furiten=None,
        )
        for s in range(4)
    ]
    revision = 2 + draw * 2
    checkpoint = dict(
        seats=seats,
        dealer_seat=dealer,
        prevailing_wind=wind,
        live_tiles_remaining=70 - len(discarded) - len(melds[drawer]),
        rinshan_tiles_remaining=4 - len(melds[drawer]),
        revealed_dora_indicators=dora,
        riichi_finalizations=[],
    )
    return dict(
        schema=ROW_SCHEMA,
        identity=dict(
            seed=seed,
            placement=placement,
            round_ordinal=ordinal,
            draw_index=draw,
            revision=revision,
            drawer_seat=drawer,
        ),
        pre_draw=dict(
            checkpoint=checkpoint,
            current_seat=drawer,
            phase="awaiting_draw",
            revision=revision - 1,
        ),
        realized=dict(
            source="live_wall",
            tile=tile,
            post_draw_checkpoint_sha256=hashlib.sha256(
                f"synthetic:{seed}:{placement}:{index}".encode()
            ).hexdigest(),
        ),
    )


def synthetic_capture(policies, *, seed, placement, on_selector_call, rules, rows=ROWS):
    if not BASE <= seed < BASE + 1000:
        raise ValueError("not a synthetic fixture id")
    play, script = settlement_script(placement == (0 if seed % 2 else 5))
    match = play(seed, script)
    rounds = []
    records = []
    for i, completed in enumerate(match.history):
        position = completed.position_before
        n = rows // len(script) + int(i < rows % len(script))
        for draw in range(n):
            records.append(
                board(
                    seed,
                    placement,
                    len(records),
                    i + 1,
                    draw,
                    list(Seat).index(position.dealer_seat),
                    position.prevailing_wind.value,
                )
            )
        rounds.append(CapturedRound(i + 1, n, 0))
    return match, CapturedHanchan(seed, placement, tuple(records), tuple(rounds))
