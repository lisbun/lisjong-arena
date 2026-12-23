"""``--analyze`` も答える偽botの、答えの作り方。

engineの合法手を、Miaiの出力と同じ形で並べる。手の順序に意味はない。Miaiのコード・重みは使わない。
"""

import hashlib
import json
from collections import Counter

from _miai_teacher_fake_bot import digest
from _miai_teacher_fixtures import KIND, encode
from _miai_teacher_legal import waits
from _miai_teacher_positions import SeatScript, Step
from lisjong_engine import action_descriptor as actions


def declarations(step: Step) -> list[dict]:
    """立直の宣言牌の候補。engineの答えは使わず、待ちの残る打牌を数える。"""
    held = Counter(tile.tile_type.id for tile in step.observation.hand_tiles)
    found = []
    for option in step.options:
        if type(option) is not actions.DiscardActionDescriptor:
            continue
        left = held - Counter([option.tile.tile_type.id])
        if waits(tuple(left[kind] for kind in range(34))):
            discard = encode(option, step.observation)
            found.append({**discard, "type": "reach_dahai"})
    return found


def listed(step: Step) -> list[dict]:
    """選択の場面で並べる手。立直は宣言牌ごとに分ける。順序は行の内容で決める。"""
    if not step.has_choice or step.observation.decision_kind is KIND.RIICHI_DISCARD:
        return []
    found = []
    for option in step.options:
        if type(option) is actions.RiichiActionDescriptor:
            found += declarations(step)
        else:
            found.append(encode(option, step.observation))

    def order(action):
        return hashlib.sha256((step.line + json.dumps(action)).encode()).digest()

    return sorted(found, key=order)


def in_game(action: dict, seat: int) -> dict:
    if action["type"] == "reach_dahai":
        return {"type": "reach", "actor": seat}
    return action


def answers(
    script: SeatScript, order=lambda found: found
) -> list[tuple[dict | None, list[dict]]]:
    """1行ごとの、返答と並べる手。"""
    found, pending = [], None
    for step in script.steps:
        chosen = order(listed(step))
        event = json.loads(step.line)
        declared = event["type"] == "reach" and event["actor"] == script.seat
        reply = in_game(chosen[0], script.seat) if chosen else None
        if declared and pending is not None:
            reply = {**pending, "type": "dahai"}
        found.append((reply, chosen))
        first = chosen[0] if chosen else {}
        pending = first if first.get("type") == "reach_dahai" else None
    return found


def analysis_line(reply: dict | None, chosen: list[dict]) -> dict:
    return {
        "acted": reply is not None,
        "frames_consumed": 1,
        "chosen_action": -1 if reply is None else 0,
        "reply": reply,
        "top_k": [
            {"action_id": i, "prob": 0.5, "logit": 0, "label": "x", "mjai": action}
            for i, action in enumerate(chosen)
        ],
    }


def riichi_first(found: list[dict]) -> list[dict]:
    return sorted(found, key=lambda action: action["type"] != "reach_dahai")


def recorded(
    script: SeatScript, order=lambda found: found
) -> dict[str, tuple[dict, dict]]:
    """それまでの行のdigestから、``--analyze`` の答えと対局の答えを引く表。"""
    found, lines = {}, []
    for step, answer in zip(script.steps, answers(script, order), strict=True):
        lines.append(step.line.encode())
        found[digest(lines)] = analysis_line(*answer), answer[0] or {"type": "none"}
    return found
