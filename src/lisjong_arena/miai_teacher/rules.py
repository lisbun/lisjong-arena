"""段階A専用のルールと、それを動かすengineの版（lisbun/lisjong-project#155 T1 v3.3・v3.4）。

Miaiが選べる手と、engineの合法手を一致させるための設定で、配点、順位点、赤牌、終局の条件は
標準ルールと同じ。正式評価のルール（``project-standard-v1``）とは別のもので、結果を並べて比べない。

ここで使う設定は、Arena全体のpinより新しいengineにしかない。段階Aは専用の環境で動かし、
版が違えば始めない（``docs/miai-teacher-connection.md`` §3）。
"""

from dataclasses import replace

from lisjong_engine.rules import RiichiAnkanPolicy, RuleSet

from lisjong_arena.heuristic_candidate_engine_aabb.protocol import (
    EXPECTED_RULES,
    rules_document,
)
from lisjong_arena.overall_champion_aabb.lock import document_identity

ENGINE_REVISION = "f6da524562be8e121b34a1e9f8398b7a2a4e2b97"
"""段階Aの環境に入れるlisjong-engine。"""

_CHANGES = {
    "houtei_after_rinshan_enabled": True,
    "kokushi_ankan_chankan_enabled": True,
    "name": "miai-teacher-stage-a-v1",
    "riichi_ankan_policy": "preserve_concealed_wait_only",
    "yakuless_wait_furiten_enabled": True,
}
RULES_DIGEST = "ecf650304fe3864fb0818b1462a61893a6778d9c51edc8a70b1208000bc176a0"
RULES = {"digest": RULES_DIGEST, "values": {**EXPECTED_RULES, **_CHANGES}}
"""計画・各ブロック・局単位の記録に残す、全項目の値とdigest。"""

if document_identity(RULES["values"]) != RULES_DIGEST:
    raise ValueError("the rules of stage A differ from their digest")


def stage_a_rules() -> RuleSet:
    """段階AのRuleSet。engineの項目が1つでも増減するか、値が違えば止める。"""
    policy = RiichiAnkanPolicy(_CHANGES["riichi_ankan_policy"])
    rules = replace(RuleSet.default(), **{**_CHANGES, "riichi_ankan_policy": policy})
    if rules_document(rules) != RULES["values"]:
        raise ValueError("the engine rules differ from the rules of stage A")
    return rules


__all__ = ["ENGINE_REVISION", "RULES", "RULES_DIGEST", "stage_a_rules"]
