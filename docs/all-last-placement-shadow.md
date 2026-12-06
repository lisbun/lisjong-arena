# #387候補の6候補同時shadow（発動頻度測定）

lisjong [#387](https://github.com/lisbun/lisjong/issues/387)（オーラスの着順変化による押し引き、
RRへの追加候補）の6候補を、RRの基準runの上で同時にshadow評価し、候補ごとの
**ゲート到達・規則発動・実際の行動変更**を数える。実装は
`lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow`。

**頻度・所要時間の測定であり、強さの比較ではない。** 最終点・順位・pt差は記録も集計もしない。
SELECT / CONFIRM（分岐runによる最終pt差）は別の計画・別の承認で行う。

## 1. 仕組み

```text
基準run   (seed, 焦点席 s): 席 s = RR、他3席 = 現Heuristic Champion
          policy_catalogの
            placement-aware-speed-call-riichi-response-v1.push-dora-1.push-wall-24.fold-dora-1
            placement-aware-speed-call
          半荘ごと・席ごとに新しいPolicy、RuleSetはlocked_rules()（RuleSet.default()）
shadow    焦点席の判断ごとに:
            1. RRの行動を execute_policy で確定し、対局へ適用する（ShadowedPolicy）
            2. 同じ DecisionContext で6候補を固定順に評価する（適用しない）
          候補は(seed, 焦点席)ごとに新しいinstance。候補間で状態を共有しない
          候補ごとに最初に行動がRRと異なった判断を記録し、その候補のshadowはそこで終える
範囲      all-last: lisjongの is_all_last が真の判断だけ候補を評価する（測定）
          all     : 焦点席のすべての判断で候補を評価する（不変性gate）
```

候補ごとに、最初の分岐まで（分岐がなければ半荘の最後まで）次を数える。

| 段階 | 定義 | 出所 |
| --- | --- | --- |
| ゲート到達 | `analyze_all_last_placement(...).gate_reached`（オーラス・他家リーチ・1向聴。同点除外を含む） | lisjong analysis |
| 規則発動 | 同analysisの`fires(rules)`（候補がRRと異なる経路をとる） | lisjong analysis |
| 実際の行動変更 | 候補の行動 ≠ RRの行動（`InternalAction`の等値） | Arenaの比較 |

- 発動しても行動が同じ判断は`fired_same_action_decisions`に数える
- 分岐の記録: 判断の通し番号、局（`south-4` / `west-1`等）、本場、親/子、RRと候補の行動、
  変更の種類（牌種 / 赤だけ / ツモ切りだけ）、lisjongのanalysis（stage・V_real・G・rank_now /
  rank_win / rank_deal）

### fail closed（`ShadowInvariantError` → STOP）

- 規則が発動していない判断で行動がRRと異なる
- 打牌以外の判断で行動が異なる
- 候補の例外、合法でない行動
- shadowあり / なしの客観記録の不一致（下記）
- 集計時の記録の欠落・重複・計画外の(seed, 席)・shadow version / scope / 候補の並びの不一致
- shard間のmanifestの不一致（Arena revision・環境・上限・seed範囲・scope・候補が、shard固有のfieldを除いて同じでない）、manifestの件数と記録の件数の不一致

Arenaは着順・打点・規則の条件を再計算しない。lisjongのanalysisと実際の行動の整合だけを照合する。

### 不変性の検査（shadowあり / なし）

同じ(seed, 焦点席)・revision・設定で、shadowなし（`ShadowedPolicy(RR, None)`）とshadowありの
基準runを続けて実行し、次の客観記録が完全に一致することを要求する（`require_invariant`）。

| 項目 | 内容 |
| --- | --- |
| `completed_match_sha256` | `CompletedMatch`全体（全局の結果・精算・局ごとの点数・random provenance・最終得点の計算）の正規化表現のSHA-256（`canonical_engine_value`） |
| `action_sequence_sha256` | 4席それぞれの、Policyが返した行動列のSHA-256 |
| `selector_call_counts` | 席ごとのselector呼び出し回数 |
| `round_count` / `end_reason` | 局数・終了理由 |

`CompletedMatch`の一致だけでは分岐検出の正確性は示せないため、合成fixtureのtest
（`tests/test_engine_aabb_all_last_placement_shadow.py`）で、非分岐・既知の最初の分岐・
複数回の差・候補の個別shadowと同時shadowの一致・評価順の影響なし・欠落/重複/不正行動の拒否を
固定している。engineを使うtestは`MinimalPolicy`と合成候補だけで行う。

### 保存物（`<output>/`、shardごとにwrite-once）

| file | 内容 |
| --- | --- |
| `manifest-shard-III-of-NNN.json` | seed範囲・shard・scope・上限・候補identity・Arena revision・環境（wheel SHA-256、native SOURCE_REVISION、lisjong / engine / Arenaのprovenance、CPU数、platform、thread設定） |
| `objective-….jsonl` | 客観記録（上の表）。final pointsは含めない |
| `shadow-….jsonl` | Policy側の観測（候補ごとの段階別件数と最初の分岐） |
| `timings-….jsonl` | 半荘ごとのwall・CPU時間・peak RSS（shadowなしrunのwallも） |
| `DONE-….json` / `STOP-….json` | 完了marker / 停止理由 |
| `summary.json` | 全shardがDONEのときだけ作る候補別集計と時間・容量の集計 |

```bash
python -m lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow run \
  --seeds 386000..386199 --shard 0/16 --output <root>/measure --scope all-last \
  --ledger <live seed-ledger.json> --wheel <lisjong_native wheel> \
  --max-wall-seconds 6000 --max-hanchan-seconds 600 \
  --max-rss-kib 1572864 --max-output-bytes 20000000
python -m lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow summarize \
  --seeds 386000..386199 --shards 16 --output <root>/measure
```

`run`は開始前に、clean Arena HEAD、wheelとinstalled nativeのbyte一致・SOURCE_REVISIONとlisjong
pinの一致、全seedがlive ledgerのengine半荘domainでCOMMITTED（使用済み）であることを要求する。

## 2. 発動頻度測定の実行計画（案、未承認）

lisjong #387の測定計画の正本は同Issueのコメントで、ここには同じ内容を記す。
**ユーザーの計画承認（project #118）の前には実行しない。**

### 固定するrevision・環境

| 項目 | 値 |
| --- | --- |
| lisjong | lisjong PR #397 のmain merge commit（Arenaのpinを更新した後の値） |
| Arena | 本機能のArena PRのmain merge commit（clean HEADを要求） |
| lisjong-engine | Arenaのpin `91af75e3aa11520c3b0543719dc74bb4c517ee06` |
| native wheel | 上のlisjong revisionからAI作業環境でbuildしたwheel（SHA-256をmanifestへ記録、#591と同じ方式） |
| ルール | `RuleSet.default()`（`locked_rules()`） |
| 環境 | AI作業環境（Linux container、4 CPU、CPython 3.14、費用0）。AWS・ユーザーPCは使わない |

### seed（既使用のdevelopment seed、新規予約なし）

- 範囲: **386000..386199（200 seed）**。lisjong #384のDEVELOPMENT-SELECT split（386000..388399、COMMITTED）の
  先頭。#384では各seedの東1局だけを打った。正式TEST・OFFLINE-EVAL・RESERVED・RETIREDのseedは使わない
- 結果を見てseedを足さない・差し替えない。#387のSELECT / CONFIRMは別に未使用seedを予約する

### 段階

| 段階 | 対象 | scope | shadowなしとの比較 | 件数 |
| --- | --- | --- | --- | --- |
| G1 不変性gate（全判断） | 386000..386003 × 4席 | all | あり | 16組（32半荘） |
| G2 不変性gate（測定条件） | 386000..386003 × 4席 | all-last | あり | 16組（32半荘） |
| M 測定 | 386000..386199 × 4席 | all-last | なし | 800半荘 |

G1・G2がどちらもDONEで、不一致がないときだけMへ進む。Mの集計はすべてのshardがDONEになってから1回だけ行う。

### 候補別の測定項目（記述のみ、判定なし）

- 分母: 800 (seed, 席)、200 seed（候補間で共通）。オーラスの判断がある(seed, 席)の数
- ゲート到達・規則発動・実際の行動変更（分岐）の、(seed, 席)数と判断数。発動したが行動が同じ判断数
- 分岐seed数（分岐を1つ以上含むseedの数）
- 分岐の内訳: 規則（push / fold）、局（南4局 / 西場以降）、親/子、分岐時の着順、変更の種類
- 時間・資源: 半荘あたりのwall・CPU時間（平均・最大）、shadowなしrunとの比（G1・G2）、peak RSS、保存容量

### 見積りと上限

1半荘（RR 2席 + Champion 2席）は#591の同じ環境で平均75秒・最大160秒、peak RSS 約270〜410 MiB。
合成入力での計測では、RRの1判断が約10 ms、6候補の評価が約100 ms（ゲート内は約240 ms）。

| 段階 | 1組の見込み | CPU時間の見込み | 経過時間（4並列） |
| --- | --- | --- | --- |
| G1 | shadowなし約75秒 + 全判断shadow約190秒 | 約1.2時間 | 約20分 |
| G2 | shadowなし約75秒 + オーラスだけshadow約85秒 | 約0.7時間 | 約12分 |
| M | 約85秒 | 約19時間 | 約5時間 |

| 上限（超えたらSTOP） | 値 |
| --- | --- |
| 1半荘（組）のwall | 600秒 |
| shardのwall | 6,000秒（Mは16 shard × 50組、G1・G2は4 shard × 4組） |
| 全体のCPU時間 | 30時間 |
| 全体の経過時間 | 9時間 |
| processごとのpeak RSS | 1.5 GiB（4並列で6 GiB以下） |
| 保存容量 | shardごと20 MB、全体100 MB（見込みは全体で約2 MB） |

### STOP条件（STOPしたら再試行・条件変更・seed追加をせず、結果を採用せずに報告する）

- G1 / G2での客観記録の不一致
- `ShadowInvariantError`（発動なしの行動差、打牌以外の差、候補の例外・不正行動）
- engine・Policyの例外
- 上限の超過
- 開始時の検査の失敗（Arena HEADがcleanでない、wheel / revisionの不一致、COMMITTEDでないseed）
- 集計時の欠落・重複・不整合、STOPしたshardの存在、DONEのないshard
  （AI作業環境のtask時間切れでshardが途中で終わった場合を含む）

### 報告

`summary.json`の候補別の件数と時間・容量を#387へ記録する。分岐seed数30はSELECTで候補を選択対象に
残すための最低条件であり、検出力の保証ではない。分岐時の効果・SDは未測定のため、SELECT / CONFIRMの
規模の提案では仮定として扱う。頻度測定の結果で候補を選別しない。
