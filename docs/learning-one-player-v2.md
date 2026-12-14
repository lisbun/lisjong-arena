# Learning #29（S3）の一人麻雀による門前手組みの比較（#642）

Issue [#642](https://github.com/lisbun/lisjong-arena/issues/642)（科学owner
[lisjong-learning #29](https://github.com/lisbun/lisjong-learning/issues/29)、計画
[v1](https://github.com/lisbun/lisjong-learning/issues/29#issuecomment-7699315644)・
[v1.1](https://github.com/lisbun/lisjong-learning/issues/29#issuecomment-7699643606)）。
M2・M0・E・HSの4腕を同じ配牌・ツモ列の簡易一人麻雀で進め、門前手組みを担うLearningモデルを
選ぶための対応差・判定・選択表を出す実行・観測・集計の入口（`learning_one_player_v2`）である。

**DEVELOPMENTの比較。** 四人麻雀の棋力、Development指定、Stable採用の判断ではない。本評価（実モデル・
予約したseed）は、実行票の確認とSeed RegistryのRESERVEDのあとに1回だけ行う。

簡易局・採点・客観記録は#637の `environment.py` を**変更せずに**使う。局の規則、検査、`starts.jsonl` の
field、R10・I・純収入の定義は [learning-one-player-development.md](learning-one-player-development.md) の
§2〜§4のとおり。この文書は#637と違うところだけを書く。

## 1. #637との違い

| 項目 | #637（v1） | #642（v2） |
| --- | --- | --- |
| 腕 | C2・C0・E | M2・M0・E・HS（M0は#637の「C2」と同じモデル。#637の「C0」は含めない） |
| 開始 | 5,000 | 10,000（予約後に決めた範囲だけ） |
| 決定性の再実行 | Eを50開始 | EとHSを各50開始（計40,100腕開始、統計に入れない） |
| 比較 | C2−E、C2−C0 | 6組すべての区間。判定はM2−M0とM2−HSだけ |
| 判定の区間 | 両側95% | 両側97.5%（片側0.05 / 4経路）。95%は併記だけ |
| 導入済みの版の照合 | runの中で一致すること | 加えて、lisjong・engine・native・shanten backendが固定値と一致すること（HSの実体のため） |
| 合成リハーサルのモデル | 固定の合成定数 | 同じ（M2・M0で別の定数） |

v1のschema・出力・CLI・固定値は変えない。v1のrunner・allocationから、値をplanや引数で受け取る本体を
関数に分けてv2と共有した（v1の試験は無変更で通り、保存済みの#637出力の `verify` も一致する）。

## 2. 束縛（`binding.py`）

固定allowlistの `ONE_PLAYER_V2`（`adapters.host_one_player_v2`、`lisjong-learning-one-player-host-v2`）だけを
importする。期待値は引継ぎ記録から独立に固定した定数で、観測値から作らない。

| 項目 | 値 |
| --- | --- |
| Learning commit・`adapters` tree | `binding.LEARNING_COMMIT`・`46108991452c47866315e4d8d613ea5efda1db5c` |
| M2 model / result.json（Learning #25） | `50ed418acae01c81cf9eb035a91d88749ec1cc901f1dc528648307396d17b932` / `35dbf87b4dbe2cf17cefe7596ff63e541edeecebff09fdbb49cbdb380c62ca4d` |
| M0 model / result.json（Learning #19） | `fcbd2492d79ed56d190db45332f195cad8723988ae525d3bb9baee819305d142` / `1869636779f30e108a70862e8d1033d6d08ff492c3cbce378eb6a1fb52337c41` |
| Rust worker（S2のbuild） | `01afd4b628dc24996c130f6256334044c7f1380af536c30c56e3c242ff0b6180` |
| lisjong（HSの実体）・native | `c0bf758d30696296839d67bad9ad4b95b4385651` |
| lisjong-engine | `91af75e3aa11520c3b0543719dc74bb4c517ee06` |

- M2とM0はモデルの見出しが同じで、取り違えは見出しでは分からない。SHA-256で照合し、同じfileなら拒否する。
- HSは「固定四人親 `c0bf758` のG内打牌（Stable系）」。立直・待ち選択・鳴き・守備は呼ばれない。現行配備の
  Stable全体との同一性は主張しない。
- 各spawn processは最初の開始でbindし、以後は開始ごとにworkerと2モデルのSHA-256を読み直す。環境は開始ごとに
  planと照合する。
- `rehearse` は固定の合成モデル以外を受け付けない（実モデルは本評価の `plan` / `run` だけが読む）。

## 3. 判定（`metrics.py`、計画v1.1 §1・§2）

収入の区間を [LI, UI]（点）、R10の区間を [LR, UR]（割合）とする。不等号は厳密で、上から最初に当てはまる行。

| 順 | 条件 | M2−M0 | M2−HS |
| --- | --- | --- | --- |
| 1 | 価値経路 LI > 0 かつ LR > −0.03、または速度経路 LR > 0 かつ LI > −250 | `m2_gain` | `exceeds_parent` |
| 2 | UI < −250 または UR < −0.03 | `m2_worse` | `below_parent` |
| 3 | LI > −250 かつ LR > −0.03 | `no_demonstrated_gain` | 同左 |
| 4 | その他 | `inconclusive` | 同左 |

`no_demonstrated_gain` は同等の証明ではない。補正の対象は4つの肯定経路で、劣後や探索的な値まで同時に
保証しない。**逆転**はM2−M0が `m2_gain` でなく、UI < 0 または UR < 0。

| M2−HS | M2−M0 | `selection` |
| --- | --- | --- |
| `exceeds_parent` | `m2_gain` | `select_m2` |
| `exceeds_parent` | 順3・順4で逆転でない | `select_m2_without_claim_over_m0` |
| `exceeds_parent` | 逆転（`m2_worse` を含む） | `user_decision_m0_reversal`（自動で選ばない） |
| `below_parent` | どれでも | `not_selected_below_parent` |
| 順3・順4 | `m2_gain` | `not_confirmed_m2_research_candidate` |
| 順3・順4 | `m2_gain` 以外 | `not_confirmed` |

M0は自動選択の対象にしない。M0−HS・M0−E・HS−Eは区間だけの記述。M2−Eは#637の収入・速度の分類と、
推奨表のうちC2−C0に依存しない分岐を95%区間で当てた `reference_637` として併記する（#637の判定は変えない）。
規則（区間の係数・margin・比較の組）は `plan.json` に残し、`verify` が照合する。

## 4. Seed（`allocation.py`）

domainは#637と同じ `lisjong-engine-project-standard-v1-hanchan-v1`。protocol
`arena-learning-one-player-monzen-v2`、population `learning-one-player-29`、split `DEVELOPMENT`、
owner_issue `lisbun/lisjong-arena#642`、provenance_referenceは計画v1.1のコメント。提案する範囲は
`642000..651999` の10,000件（昇順、東1局）。予約・遷移はそれぞれ個別承認の正式workflowで行い、ここでは行わない。
RESERVED・revision・終了時の再確認は#637と同じ検査を使う。

## 5. 実行・上限・STOP（`runner.py`）

```sh
python -B -m lisjong_arena.learning_one_player_v2 write-models --directory /abs/models
python -B -m lisjong_arena.learning_one_player_v2 rehearse \
  --learning-root /abs/learning --worker /abs/worker --models /abs/models \
  --wheel /abs/lisjong_native.whl --workers 4 --starts 300 --label rehearsal-642 --output /abs/out/r0
python -B -m lisjong_arena.learning_one_player_v2 plan \
  --learning-root /abs/learning --worker /abs/worker \
  --m2-model /abs/M2 --m2-result /abs/s2.json --m0-model /abs/M0 --m0-result /abs/issue19.json \
  --wheel /abs/lisjong_native.whl --workers 4 --allocation-identity <sha256> --ledger /abs/seed-ledger.json
python -B -m lisjong_arena.learning_one_player_v2 run ...（planと同じ引数） \
  --plan-digest <承認済みのplan_digest> --output /abs/out/p1
python -B -m lisjong_arena.learning_one_player_v2 verify --output /abs/out/p1
```

| 上限 | 値 |
| --- | --- |
| workers | 本評価は4に固定（合成は1〜4） |
| runのwall / 1開始 / worker応答 | 12,600秒 / 120秒 / 5秒 |
| 1つのspawn processのpeak RSS | 2 GiB（合計は下の外側の監督が強制する） |
| `starts.jsonl`・`analysis.jsonl` / `result.json` / 出力合計 | 各64 MiB / 1 MiB / 256 MiB |
| 開始前の空き | 1 GiB |

`run` は、実際に対局するplanを作り直し、その `plan_digest` が `--plan-digest` の承認値と同じときだけ始める
（`run_plan` を直接呼んでも同じ）。digestはledger revisionを含むので、承認の後に台帳が進んだ場合も、1開始も
行わずに止まる。`verify` は、再導出の結果と一緒に、検証した全5 fileの大きさとSHA-256を標準出力へ返す。
外側の監督は、このSHA-256でコピーとの同一性を確かめる。

1開始の120秒は、開始をprocess poolへ渡した時点から数える（1 workerあたり最大1開始の待ちを含む）。#637と同じ
待ち方で、ほかの開始が完了し続ける間は検出が遅れることがある。全体の期限は外側の監督が守る。

超過・失敗・identityや環境のずれ・EかHSの再実行の不一致は、1開始でも全体をSTOPし、`result.json` を作らない
（exit 2、`stopped.json` に理由）。出力のfile構成と `verify` の扱いは#637と同じで、schemaだけが `-v2`。

全工程の時間（run 12,600秒・verify 14,100秒・全体14,400秒、1つの起点からのRAW絶対時刻）と全process合計の
memory（2 GiB・swap 0、cgroup）は、Learningの `scripts/s3_launch.py` が外側から監督する。runnerの上限は予備である。
#637の「peak × workers」の見積もりは、`observations.json` に残すだけで停止に使わない。HSは1判断だけ一時的に
多く使うことがあり、この見積もりは同時に使った合計を表さないため。

`observations.json` は腕ごとの時間分布（平均・p50・p95・p99・最大）と、本評価への外挿を持つ。外挿は腕ごとの平均 ×
本評価の腕開始数（再実行を含む）に、そのrunで実測した「wall ÷ 全開始の計算時間の和」を掛けたもので、verify・
回収・遅い開始の余裕は含まない。

### 合成リハーサル（実装PRの時点）

合成牌山・合成モデル・実際のHS方策、4 workers、`s3_launch.py` の監督下（2 GiB・swap 0）で400開始（1,700腕開始）を
走らせ、`verify` が一致した。engineのseedと実モデルは使っていない。

| 項目 | 実測 |
| --- | --- |
| 腕開始あたりの平均（最大） | M2 0.69秒（0.87）・M0 0.75秒（0.91）・E 0.61秒（0.81）・HS 1.78秒（6.18） |
| 1開始の最大（再実行を含む） | 13.2秒 |
| run全体 / verify | 414秒 / 1秒未満 |
| 全process合計のpeak（cgroup） / 1 processのpeak | 685 MiB / 304 MiB |
| `starts.jsonl`・`analysis.jsonl` | 各約0.64 MB（10,000開始で各約16 MBの見込み） |

本評価の40,100腕開始への外挿はrunだけで9,635秒（2.68時間）。HSの費用が全体の約半分を占める。HSだけを1 processで
300開始続けると、判断の間のRSSは約110 MBのまま増えず、peakは272 MBだった。runの期限を40秒にした別の実行では、
期限から1秒以内に全processが止まり、出力は公開されなかった。

## 6. 試験

`tests/test_learning_one_player_v2.py`（合成牌山と偽の腕。実Learning・実worker・実モデルなし）:

- 判定：判定表・逆転・選択表の全分岐と等号、あり得ない組の拒否、6組の対応差、97.5%と95%の区別
- 束縛：全identityのずれ、M2とM0の入替え・同一file、腕の順序、v1のinterface、導入済みの版のずれ
- Seed：固定populationだけを受け付けること、範囲の順序と既存ledgerとの重なり
- 実行：公開・再導出、別runのfileの混入・欠落・余剰・順序違い・改ざん、各上限のSTOP、EとHSの再実行の不一致、
  planの固定値、承認digestのないまたは違うplanの対局前の拒否、本評価の直接実行の拒否と終了時の再確認、
  検証した全fileのSHA-256、合成モデル以外の拒否
