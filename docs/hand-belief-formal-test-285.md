# lisjong#285 formal test用200半荘sourceの生成

owner: lisbun/lisjong#285（他家リーチ者の構造的待ち確率 v2）。source契約は lisbun/lisjong#256 v1
（[HandBelief手牌正解source](hand-belief-source-453.md)）。Arenaは対局の実行と観測事実の記録だけを担い、
ラベル・評価・合否はlisjongが所有する。**強さの評価ではない。**

生成経路は[#473](hand-belief-formal-test-473.md)（= [#464](hand-belief-formal-test-464.md)）と同じで、
seed・予約用の文字列・pinだけが違う。実行前の照合、出力の形、`generation.json`がなければ評価へ進まないこと、
resume・reuseがないことは#464の文書のとおりで、ここでは繰り返さない。

## 固定値

`scripts/generate_hand_belief_formal_test_285.py`（引数では変えられない）

| 項目 | 値 |
|---|---|
| seed | 941000..941199（engine domain `lisjong-engine-project-standard-v1-hanchan-v1`）。1 seed = 1半荘、rotationなし |
| 分割 | 全件`test`。train / validは空 |
| 生成単位 | 100半荘ずつ2個のv1 source。`unit-0` = 941000..941099、`unit-1` = 941100..941199 |
| 予約 | owner `lisbun/lisjong#285`、protocol `riichi-wait-v2-formal-test-285-v1`、population `riichi-wait-v2-formal-test-285-200-hanchan`、split `TEST200`。`arena_revision`は実行するmerge commit |
| 使用済み範囲 | #473の一覧に 937000..937199（lisjong#260）、938000..938015（#476）、939000..939399（#475）、940000..940229（RETIRED #503）を加えたもの |
| Policy / rule | `PlacementAwareSpeedCallPolicy`（Champion）×4、`RuleSet.default()` |
| runtime | `LISJONG_SHANTEN_BACKEND=rust`、#598のpin（lisjong `f4cb807`、wheel `2924a3ec…8d1c`。bootstrapが凍結し、Arena #621で現行pinが`c0bf758`へ移った後も変えない）、lisjong-engine `91af75e`。実行するArena revisionはpinが`f4cb807`のもの（実行票で40桁を固定し、prologueが実行時に検査する） |
| worker | 32固定 |

## producer identity

manifestの`producer`には実際に実行したrevisionを書く。lisjong#285 のselectionを作った#257のproducer
（Arena `07554c2`、lisjong `e6346ed`、lisjong-engine `8735e89`）とはrevisionの3 fieldが異なるので、
lisjong#279 の方式で、**生成前に** lisjong#285 へformal test用producerを登録する。登録値は、本経路の
merge commit、現行pinのlisjong / lisjong-engine、`PlacementAwareSpeedCallPolicy`の4 fieldである。
lisjongは、この登録と全fieldで一致するsourceだけを評価する
（`python -m lisjong.learning.riichi_wait_v2_formal test --test-producer ...`）。

#464で`compare-reference`を行った後、lisjong pinが`994f529`から`f4cb807`へ変わったため、
**この生成の前に`compare-reference`を現行pinで再実行する**。使ってよいのは使用済みの#257 seedだけで、
本populationのseedは再生しない。

### compare-referenceのgate（生成前に必須）

`run`は`compare-reference`の成功を入力として要求しないので、次の手順で固定する。どれかが満たされなければ
STOPし、seed予約・生成へ進まない。

1. **比較元**: #257の登録済みsourceそのものを使う。渡す各unitの`manifest.json`・`coverage.json`の
   SHA-256が、lisjongの`REGISTERED_257_UNITS`（#285 selectで照合した4 unit）と一致することを、実行前に確認して記録する
2. **seed**: `933000..933002`の3半荘に固定する（変えない・増やさない）
3. **実行環境**: 本経路のmerge commitのclean checkoutで、生成と同じpin（lisjong `f4cb807`、lisjong-engine
   `91af75e`）・同じwheel（SHA-256 `2924a3ec…8d1c`、`verify-wheel`）・`LISJONG_SHANTEN_BACKEND=rust`で実行する
4. **判定**: exit 0かつ`identical=true`。さらに報告の
   - `current_producer`が、#285へ登録するformal test用producer（merge commit・`f4cb807`・`91af75e`・
     `PlacementAwareSpeedCallPolicy`）と全fieldで一致する
   - `runtime`の`arena_revision`・依存revision・`shanten_backend`が、上の3と一致する
   - `differing_producer_fields`がrevisionの3 fieldだけである
5. **記録**: 報告JSONとそのSHA-256、比較元unitのSHA-256を、**seed予約の前に** lisjong#285へ記録する

```bash
LISJONG_SHANTEN_BACKEND=rust python scripts/generate_hand_belief_formal_test_285.py compare-reference \
  --reference <#257 unit-0 directory> \
  --seeds 933000..933002 --output <new report.json>
```

この比較は3半荘のbyte一致による回帰確認で、全seedでの同値性の証明ではない。AWS上の生成環境との一致は、
同じmerge commit・pin・wheel・backendを使うことで担保する。AWSのprologueが記録する
`environment/wheel.json`・`backend.txt`を回収後に照合する。

## 失敗時の扱い（#285 formal計画に従う。再試行・条件変更はしない）

| 状況 | 対応 |
|---|---|
| 対局開始前の環境不整合（install・`check-allocation`・`compare-reference`等） | STOPして報告する。自動では起動し直さない。原因とseed未消費の証拠（対局開始の記録がないこと）を#285へ記録し、ユーザーの判断を待つ |
| 対局開始後の失敗・中断 | STOP。allocationをRETIREDにして報告する。同じallocationでの再実行はしない |
| 一部unitだけ完成 | 診断用途のみ。評価には使わない（`generation.json`がなければ評価へ進まない） |
| 新しいseed範囲での再試行 | 自動では行わない。行う場合は#285での新しい事前登録とユーザーの承認が必要 |

## AWS実行

汎用launcher `scripts/aws/lisjong-ec2.ps1`に`scripts/aws/bootstrap-hand-belief-formal-test-285.sh`を渡す。
構成は#473と同じ（`c7i.8xlarge`、`-Workers 32`、wheelと共通prologueを`-InputFile`で渡す）。
prologueは現行pinのwheelについて`verify-wheel`とRust backend probeを行い、失敗すれば対局前に止まる。

1. 本経路をmergeし、上の`compare-reference`のgateを通した後、merge commitへseed registry workflowで
   RESERVEDを予約する。

   ```text
   gh workflow run seed-registry.yml --repo lisbun/lisjong-arena \
     -f operation=reserve -f owner_issue=lisbun/lisjong#285 \
     -f protocol=riichi-wait-v2-formal-test-285-v1 \
     -f seed_domain=lisjong-engine-project-standard-v1-hanchan-v1 \
     -f purpose=riichi-wait-v2-formal-test -f population=riichi-wait-v2-formal-test-285-200-hanchan \
     -f split=TEST200 -f seeds=941000..941199 \
     -f arena_revision=<merge-sha> -f protocol_revision=riichi-wait-v2-formal-test-285-v1 \
     -f provenance_reference=https://github.com/lisbun/lisjong/issues/285
   ```

2. lisjong#285 へ、seed・allocation・formal test用producer（fileのSHA-256）を記録する
   （`compare-reference`の記録は予約前に済んでいること）。
3. Preflight（EC2を作らず、課金しない）で構成・料金・quotaを`plan.json`に固定する。

   ```powershell
   .\scripts\aws\lisjong-ec2.ps1 -Action Preflight -AwsProfile <profile> `
     -Label hand-belief-formal-test-285 -InstanceType c7i.8xlarge -Workers 32 `
     -Bootstrap .\scripts\aws\bootstrap-hand-belief-formal-test-285.sh `
     -BootstrapArgs @('--arena-revision','<merge-sha>','--allocation-identity','<identity>') `
     -InputFile @('<wheel directory>\lisjong_native-0.1.0-cp314-cp314-manylinux_2_28_x86_64.whl',
                  '.\scripts\aws\measurement-source-prologue.sh') `
     -EstimatedRuntimeHours @(0.25, 1) -FailSafeHours 2 -CostBudgetUsd 5
   ```

   参考実績は#464の200半荘・32 workersで生成wall 831秒、上限算定0.57 USD（旧pin・同じ構成）。
4. `-Action Launch -Plan <plan.json>`、完了後に`-Action Collect`。
5. 成功artifactを保持・hash確認し、`environment/wheel.json`・`backend.txt`がgateの3と一致することを
   確かめてから、allocationをCOMMITTEDにする。各unitの`manifest.json`・`coverage.json`のSHA-256を
   lisjong#285へ記録する（formal testの`--unit-sha256`）。失敗した場合は上の表に従う。

生成物はGitへ入れない。
