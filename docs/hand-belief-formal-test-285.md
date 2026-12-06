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
| runtime | `LISJONG_SHANTEN_BACKEND=rust`、[現行pin](lisjong-native-wheel-current.md)（lisjong `f4cb807`、wheel `2924a3ec…8d1c`）、lisjong-engine `91af75e` |
| worker | 32固定 |

## producer identity

manifestの`producer`には実際に実行したrevisionを書く。lisjong#285 のselectionを作った#257のproducer
（Arena `07554c2`、lisjong `e6346ed`、lisjong-engine `8735e89`）とはrevisionの3 fieldが異なるので、
lisjong#279 の方式で、**生成前に** lisjong#285 へformal test用producerを登録する。登録値は、本経路の
merge commit、現行pinのlisjong / lisjong-engine、`PlacementAwareSpeedCallPolicy`の4 fieldである。
lisjongは、この登録と全fieldで一致するsourceだけを評価する
（`python -m lisjong.learning.riichi_wait_v2_formal test --test-producer ...`）。

#464で`compare-reference`を行った後、lisjong pinが`994f529`から`f4cb807`へ変わったため、
**この生成の前に`compare-reference`を現行pinで再実行する**。使ってよいのは使用済みの#257 seed
（933000..933399）だけで、本populationのseedは再生しない。

```bash
LISJONG_SHANTEN_BACKEND=rust python scripts/generate_hand_belief_formal_test_285.py compare-reference \
  --reference <#257 unit directory> [--reference ...] \
  --seeds 933000..933002 --output <new report.json>
```

全行がbyte一致（exit 0）でなければ生成へ進まず、結果をlisjong#285へ記録して止める。

## 失敗時の扱い

#464と同じ。対局を開始した後に失敗・中断した場合は、同じallocationでの再実行はせず、allocationを
RETIREDにし、新しいseed範囲を予約して lisjong#285 の事前登録を更新する。prologue（install・
`check-allocation`）で止まり対局が始まっていない場合は、seedを消費していないので、原因を直して
同じallocationで起動し直す。

## AWS実行

汎用launcher `scripts/aws/lisjong-ec2.ps1`に`scripts/aws/bootstrap-hand-belief-formal-test-285.sh`を渡す。
構成は#473と同じ（`c7i.8xlarge`、`-Workers 32`、wheelと共通prologueを`-InputFile`で渡す）。
prologueは現行pinのwheelについて`verify-wheel`とRust backend probeを行い、失敗すれば対局前に止まる。

1. 本経路をmergeし、merge commitへseed registry workflowでRESERVEDを予約する。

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

2. lisjong#285 へ、seed・allocation・formal test用producer（fileのSHA-256）・`compare-reference`の結果を記録する。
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
5. 成功artifactを保持・hash確認してから、allocationをCOMMITTEDにし、各unitの`manifest.json`・
   `coverage.json`のSHA-256をlisjong#285へ記録する（formal testの`--unit-sha256`）。

生成物はGitへ入れない。
