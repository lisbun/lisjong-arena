# Learning #22の簡易一人麻雀による門前手組みの比較（#637）

Issue [#637](https://github.com/lisbun/lisjong-arena/issues/637)（科学owner
[lisjong-learning #22](https://github.com/lisbun/lisjong-learning/issues/22)）。Learningの固定3方策
C2・C0・Eを、同じ配牌・ツモ列の簡易一人麻雀で進め、速度（R10）と価値（I）の開始単位の
対応差から、計画v1の表で分類・推奨を出す実行・観測・集計の入口である。

**DEVELOPMENTの診断。** 正式評価・棋力・採用の判断ではない。本評価（#19の実モデル・
予約したseed）は、実行票の承認とSeed RegistryのRESERVEDのあとに1回だけ行う。この文書の
範囲（実装・合成試験・合成リハーサル）では、実モデル・engineの新規seed・Seed Registryの
変更を使わない。

## 1. 束縛（Arena ↔ lisjong-learning）

#630（[learning-discard-development.md](learning-discard-development.md) §1）のcheckout検査を
共通化し、importできるLearningの公開interfaceを固定allowlistにした。

| interface | module | version | summary schema |
| --- | --- | --- | --- |
| `HOST_V1`（#630、挙動は不変） | `adapters.host` | `lisjong-learning-host-v1` | `lisjong-learning-discard-decision-summary-v1` |
| `ONE_PLAYER_V1`（#637） | `adapters.host_one_player` | `lisjong-learning-one-player-host-v1` | `lisjong-learning-one-player-gate-summary-v1` |

外部入力からmodule名・factory・callableを受け付けない（allowlistの定数以外は拒否）。

本評価の期待identity（`binding.PRODUCTION_IDENTITY`）は、Learningの
[引継ぎ記録](https://github.com/lisbun/lisjong-learning/issues/22#issuecomment-7671412540)から
独立に固定した定数で、観測値から作らない。

| 項目 | 値 |
| --- | --- |
| Learning commit | `ba9189acfbe5dd7cc9a02214a7e883347959dc63` |
| `adapters` tree | `b01a1eb34e79ba47b486676d7415c414f561d943` |
| C0 model SHA-256 | `68cf1869f07e96cf2ac28cfdd3432d7532e9cebaae3e106e7195e4caf7c9dbbd` |
| C2 model SHA-256 | `fcbd2492d79ed56d190db45332f195cad8723988ae525d3bb9baee819305d142` |
| #19 worker SHA-256 | `18c483332b925a7e76a714ab293321d73804f9df9acb43e717be834fa44dbeaf` |
| #19 result.json SHA-256 | `1869636779f30e108a70862e8d1033d6d08ff492c3cbce378eb6a1fb52337c41` |

合成リハーサルは、commitとadapters treeだけ本番と同じにし、モデルは固定の合成定数
（`runner.rehearsal_models()`、#19のモデルではない）、workerはoperatorがbuildしたもの、
#19結果はなし（`reference: null`）で照合する。planの `mode` が `rehearsal` / `production` を区別する。

各spawn processは最初の開始でbindし、以後は開始ごとにworker・2モデルのSHA-256を読み直して照合する。

## 2. 簡易局（`environment.py`）

engineの局進行（`MatchState` / `RoundState`）・観測・合法手・採点をそのまま使い、engineは変えない。

| 項目 | 内容 |
| --- | --- |
| 局 | 東1局、親（東家）が評価する腕。13枚配牌、親は最大18自摸（第k自摸はdeal後の通常山の 4(k−1) 枚目） |
| 他家 | 受動ツモ切りだけ（`DiscardLegalAction(ツモ牌)` をengineが `apply` で再導出して照合する） |
| 反応window | 全席見逃し（ロン・鳴きなし）。親が他家の牌を見逃すとフリテンになるが、ツモ和了には影響しない |
| 終局 | 親のツモ和了、または親18打の反応windowを閉じた時点の打切り。流局・ロン・槓・九種九牌の選択・想定外のphaseはSTOP |
| 規則 | `ONE_PLAYER_RULES` = locked rules（`RuleSet.default()`）から**四風連打の途中流局だけを外す**。他家の受動ツモ切りで局が切れないようにするため。rules document の digest は `67d8d6ce…6c24fd` |
| 立直 | 2段階（立直 → 宣言牌の判断）。立直の成立（供託1,000点）は最終stateから読み、engineの立直支払いと照合する。親18打の時点で通常山は1枚なので、立直は第17自摸まで |
| 採点 | `WinResult` の最高点候補の `winner_points`（本場・供託なし）。偶発役（天和・ダブル立直・一発）と裏ドラ枚数は最高点候補の全件で一致しなければSTOP |
| 牌山 | 本番は `seed_wall(seed)`（engineの `create_round_wall` をmatch seedの東1局から独立に導く）、試験・リハーサルは `synthetic_wall(label, index)`（engineのseedを使わない）。配牌・通常山・王牌が物理IDで一致し136枚がそろうことを開始時に確かめる |

### 親の判断ごとの検査（Policyを呼ぶ前、STOP）

engineの合法集合がLearning `ONE_PLAYER_V1` の段階の契約に収まることをArenaが確かめる
（Learning側の検査で代えない）。

| 段階 | engineの合法集合 |
| --- | --- |
| 立直前 | ツモ牌あり・副露なし。打牌（1つ以上）と、該当すれば立直・ツモ・暗槓・九種九牌 |
| 宣言牌 | 打牌だけ。全候補で、engineの待ち牌種（`find_winning_tile_types`）とlisjongの `effective_tile_types` が一致し、観測から独立に数えた未見枚数（4 − 手牌・全河・ドラ表示牌）とlisjongの `ukeire_count` が一致し、待ちが空でないこと。4枚使い切り・全待ち既知（未見0）・七対子・国士を合成で照合する |
| 立直成立後 | ツモ切り1つと、該当すればツモ・暗槓 |

DecisionContextはArena既存の `build_decision`（player-safeな `SeatObservation` だけ）から毎回新しく作る。
選ばれた行動はdescriptor → engineの合法行動へ戻し、物理牌が手牌にあり、公開牌（牌種・赤）と
ツモ切りの区別が一致し、同じ公開牌の**最小物理ID**であることを確かめてから適用する（engineの
projectionの正規化と同じ）。暗槓・九種九牌が選ばれたらSTOP（簡易局の外）。

## 3. 記録

1開始・1腕ごとに新しいarm（Learning `create_arm`）と `GateSummary` を作り、withの中で例外を捕まえない。
最初の50開始は、同じ牌山でEをもう1回走らせ、記録とanalysisの完全一致を確かめる（統計に入れない）。

`starts.jsonl`（1行1開始、開始の順）:

| field | 意味 |
| --- | --- |
| `index`・`seed`・`repeated` | 開始の番号、match seed（リハーサルは `null`）、Eの再実行の有無 |
| `dealt_shanten`・`dealt_engine_tenpai` | 開始の属性：配牌13枚のlisjong向聴、engineで聴牌か（全腕で一致しなければSTOP） |
| `arms.<腕>.actions` | 親の行動列。`t` ツモ、`r` 立直、`d<34種>[r][g]`（赤・ツモ切りの印） |
| `arms.<腕>.first_*` | 最初に立直合法・ツモ合法・聴牌になる打牌が合法・打牌後にengineで聴牌、となった自摸番号 |
| `arms.<腕>.declaration` | 最初の宣言：自摸番号、選んだ宣言牌の待ち牌種と未見枚数 |
| `arms.<腕>.win` | ツモ和了：自摸番号、点、天和・ダブル立直・一発・立直・裏ドラ枚数 |
| `arms.<腕>.accepted`・`riichi_legal_tsumo_chosen`・`decisions`・`draws` | 立直の成立、立直合法でツモを選んだ判断数、判断数、自摸数 |

`analysis.jsonl` はLearningの `GateSummary.document()` をそのまま保存する（客観記録と分ける）。
Arenaは公開された関係（段階別・理由別の件数の和 = 判断数 = 環境が数えた判断数、
`g_decisions` = `in_g` ≤ `turn`、`reentries` ≤ `g_decisions`）だけを確かめ、意味は再定義しない。

## 4. 指標・判定（`metrics.py`、計画v1）

- R10：第1〜10自摸のどれかで立直又はツモが合法になった（0/1）。配牌時点0は含めない。
- I：親のツモ和了の `winner_points`、未和了は0。分母は全開始。
- 補助：純収入（I − 1,000 ×［立直成立・未和了］）、累積曲線（k = 1..18：聴牌打牌合法・立直合法・宣言・和了・打牌後聴牌）、
  配牌時点の聴牌数、配牌向聴別（0〜4、5以上）、最初の宣言の未見枚数と2種以上の待ち率（分母は宣言した開始）、
  和了率・条件付き平均打点、偶発役の件数、立直合法でツモを選んだ数、腕の間で最初に行動が分かれた判断の分布、
  Learning analysisの合計。条件付きの分母が0なら `null`。
- 対応差：C2−E、C2−C0。開始を1 blockとして `paired_evaluation` の平均・SD（n−1）・SE・両側95%正規近似CI。
  SD = 0ならCIは [平均, 平均]。R10は不一致件数も出す。
- 分類・推奨：計画v1の表の優先順（不等号は厳密。m_I = 250点、m_R = 0.03）。
  `speed_noninferior` でUB < 0なら `speed_slower_within_margin` を付ける。

## 5. Seed（`allocation.py`）

| 項目 | 値 |
| --- | --- |
| domain | `lisjong-engine-project-standard-v1-hanchan-v1` |
| protocol | `arena-learning-one-player-monzen-v1` |
| population / split | `learning-one-player-22` / `DEVELOPMENT` |
| owner_issue | `lisbun/lisjong-arena#637` |
| provenance_reference | Learning #22 計画v1差分のコメント |
| seeds（提案） | `637000..641999` の5,000件、昇順。各seedのmatch seedの東1局（ordinal 1）を1開始に使う |

本評価は、live ledgerの**未消費のRESERVED** allocationで、`arena_revision` と `protocol_revision` が
どちらも実行するclean・merged Arena revisionと一致するときだけ始まる（`require_allocation_binding`
にないrevisionの検査をここで足す）。run終了時にも同じallocationがRESERVEDのままであることを確かめる。
成功後のCOMMITTED、STOP・中止後のRETIREDは別承認の正式workflowで記録し、再利用しない。
予約前のfreshnessは `allocation.collisions(ledger)` とdomainの既存割当で確かめる。

## 6. 実行・上限・STOP（`runner.py`）

```sh
python -B -m lisjong_arena.learning_one_player_development write-models --directory /abs/models
python -B -m lisjong_arena.learning_one_player_development rehearse \
  --learning-root /abs/learning --worker /abs/worker --models /abs/models \
  --wheel /abs/lisjong_native.whl --workers 4 --starts 300 --label rehearsal-637 --output /abs/out/r0
python -B -m lisjong_arena.learning_one_player_development plan \
  --learning-root /abs/learning --worker /abs/worker --c0-model /abs/C0 --c2-model /abs/C2 \
  --reference /abs/result.json --wheel /abs/lisjong_native.whl --workers 4 \
  --allocation-identity <sha256> --ledger /abs/seed-ledger.json
python -B -m lisjong_arena.learning_one_player_development run ...（planと同じ引数） --output /abs/out/p1
python -B -m lisjong_arena.learning_one_player_development verify --output /abs/out/p1
```

| 上限 | 値 | 扱い |
| --- | --- | --- |
| wall | 7,200秒 | 超えたらworkerをkillしてSTOP |
| 1開始 | 120秒 | 同上 |
| worker応答 | 5秒 | Learning側のtimeout（`WorkerError`）でSTOP |
| host RSS | 2 GiB | 各spawn processのpeak RSSの最大 × workersの見積もりで超えたらSTOP（強制はcgroupで実行票に書く） |
| `starts.jsonl`・`analysis.jsonl` | それぞれ16 MiB | 受け取った開始ごとに累計を確かめ、超えた時点でSTOP（公開前にも確かめる） |
| `result.json` | 1 MiB | 超えたらSTOP |
| 空き容量 | 1 GiB | 出力の親directoryで開始前に確かめる |

`workers`（1〜8のspawn process数）はplanで固定する実行性能の設定で、開始の順序・結果の意味を変えない
（結果は開始の順に並べ直す）。STOPでは `result.json` を作らず、`stopped.json`（理由・完了開始数）と
途中の記録を同じdirectoryに公開する（集計・判定には使わない）。CLIはexit 2。外側の強制kill（timeout・
cgroup）では `.<出力名>-staging-*` が残ることがあり、公開物として扱わない。
`verify` は保存物だけから `result.json` を再導出して完全一致を確かめ、STOPの出力と公開file集合の欠落・余剰を拒否する。
`observations.json`（時間・RSS・外挿）は再導出できない資源の観測値で、科学集計（`result.json`）に入らない。
`verify` はschema・`plan_digest`・腕開始数が同じrunのものであることだけ確かめる（値の真正性は検証しない）。

本評価の `run_plan` は、CLIの `plan` / `run` を経ずに直接呼ばれても、1開始もする前に
clean・merged Arena revisionがplanの `arena_revision` と一致し、live ledgerの同じallocationが未消費RESERVEDの
ままであることを再確認する（ledgerを渡さなければ拒否）。終了時にも同じ確認をする。

## 7. 試験

`tests/test_learning_one_player_development.py`（Learning・Rust worker・実モデルなしで動く。合成牌山と
lisjongのPolicy契約だけを満たす偽の腕を使う）:

- 簡易局：天和、立直2段階・供託・ダブル立直・一発・裏ドラ、立直成立・未和了、第17 / 18自摸の境界、
  全待ち既知・4枚使い切り・七対子・国士の宣言照合、赤五・ツモ牌と同種の打牌の最小物理ID、
  未来の牌山を入れ替えても前の判断のcontextが同じ（情報境界）、同じ牌山で同じ記録、腕の例外の伝播、
  seeded pathの牌山照合（既存の試験用seed）
- 検査：段階ごとの合法集合の拒否、宣言照合の不一致、和了以外の終局
- 指標：分類・推奨の全分岐と等号の境界、SD = 0、条件付き指標の `null`、不一致件数・分岐の分布
- 束縛：allowlist、identityのずれ、versionの違い、source documentの検査（#630の試験はそのまま通る）
- Seed：RESERVED・revision・provenance・membershipの検査、提案範囲の順序とledgerとの重なり
- 実行：spawn process並列での公開・verify・改ざん検出・STOP・環境のずれ・Eの再実行の不一致・planの検査

## 8. 合成リハーサルと費用（実装PRの時点）

固定Learning commit `ba9189a` のhost・operatorがbuildしたrelease worker・合成モデル・合成牌山
（label `rehearsal-637`、engineのseedなし）で300開始（4 spawn process、Eの再実行50）を走らせ、
`verify` が一致した。腕の開始あたり平均はC2 0.76秒・C0 0.65秒・E 0.62秒（最大1.19秒）。

| 見積もり（15,050腕開始 = 5,000 × 3 + 再実行50） | 値 |
| --- | --- |
| 逐次 | 約10,100秒（約2.8時間） |
| 4 workers | 約2,550秒（約43分、7,200秒の上限内） |
| process peak RSS | 約48 MiB（4 workersのhost見積もり約190 MiB） |
| `starts.jsonl` / `analysis.jsonl` | 各約5.9 MB（5,000開始） |

費用の約3/4はengineの待ち牌導出（立直の合法判定）で、engineは変えない。値は実行hostのcore数に依存する
ため、実行票でworkers・core数を固定し、rehearsalの観測で60分以内を確かめてから本評価を始める。
合成モデルの指標・推奨はpipelineの確認にすぎず、意味を持たない。
