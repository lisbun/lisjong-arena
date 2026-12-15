# #645 RR＋#402 ローカル開発評価の実行票

**準備・独立レビュー用。実行承認待ち。** 起票、候補実装のレビュー、Arena PRのCI、合成試験の成功は実行承認の代わりにならない。ChatGPTの独立レビュー後、ユーザー本人の承認をArena #645に記録してから、対局・DEVELOPMENT seed予約へ進む。

## 比較と固定identity

| 項目 | 固定値 |
| --- | --- |
| 評価 | DEVELOPMENTの機序・費用・分散の校正 |
| Arm A / B | `rr-yaku-tenpai-call-402`（固定RR＋#402） / `placement-aware-speed-call-riichi-response-v1.push-dora-1.push-wall-24.fold-dora-1`（固定RR） |
| RRの親 | lisjong `35d51986f051a2c8481d9bba4ecf94fd9672ac0c`、設定1/24/1。両armは共通の統合tree上で生成。親との差は候補と候補テスト・文書、共有テストの登録だけ |
| 依存 | lisjong `3c1acf9b3c41cd26028af59ea0d4fa3ff2f92067`、lisjong-engine `91af75e3aa11520c3b0543719dc74bb4c517ee06`、RiichiEnv 0.4.12（既存provenance用） |
| native | lisjong main CI run 49355360050の公式manylinux_2_28 x86_64 cp314 wheel、301,067 bytes、SHA-256 `5e44a66bb46713ed11b9da37a2ce0fa5945352ca48a2cfe9bed6a3c31675a0c2`、native API 3、採点API 1 |
| ルール・順序 | `arena-heuristic-candidate-engine-aabb-half-v1`のengine固定RuleSetと6配置。seed昇順、配置0〜5、worker 1、席・半荘ごとに新規factory |
| rehearsal | #591・#623で既使用の591000、591001、各6配置。局記録・発動記録の保存からverifyまでと資源の確認。手順・費用判断のみ集計 |
| 本計測 | 新規DEVELOPMENT-CONFIRM 24 block・144半荘、1回。各blockに全配置、各arm 12席半荘 |
| Arena revision | PRの独立レビュー対象head、またはレビュー対象と同一treeのsquash merge。ユーザー承認前に40桁SHAとtreeを #645へ記録し、plan・全workerでclean HEADを照合 |
| ホスト | ローカル Ubuntu 24.04 WSL2、x86_64、通常版CPython 3.14.7。実測8論理CPU、15 GiB、cgroup v2、systemd user manager |

[#645](https://github.com/lisbun/lisjong-arena/issues/645) · [#402評価案](https://github.com/lisbun/lisjong/issues/402#issuecomment-7706949988) · [#403評価案](https://github.com/lisbun/lisjong/issues/403#issuecomment-7706968898) · [上流統合CI・wheel](https://github.com/lisbun/lisjong/actions/runs/49355360050)

#403（孤立役牌の最終同点処理）は専用factoryから単独で選べる。今回のrunnerは実行対象を#402対RRに固定する。#403個別・#402+#403統合は別設計・別承認。統合案の効果は組合せ全体に帰属し、#403で変化する手牌・鳴き機会を含むため単独効果の足し算はできない。

## 記録、照合、集計

- A席における合法Chi/Ponを含む応答要求、同一seat-visible context上のRR Pass、そのPassを置換した候補提案を数える。実行には候補の合法選択だけを返す。RRの比較はA席の応答窓だけで行い、通常打牌等の同一入力回帰は上流試験とArena合成fixtureで確認する。この範囲を越える全判断の同値性は未検証。
- 鳴き提案は局・actor・被鳴打牌orderで一意に識別する。engineの公開応答から成立、他家優先、ロン、局終了を区別する。成立時は直後の合法手での選択・公開適用・AI所有の有役聴牌traceの対応を照合する。有役聴牌はlisjong #402の定義（未見のある全形待ちに通常ロン役あり、自河との衝突なし、未見合計2枚以上）。実山、一時振聴、実際のロン可能性の証明は範囲外。実際の合法集合で別打牌が適格なら提案打牌との差を記録する。欠測・適用不整合・適格打牌なしはSTOPにする。
- 同一実行の第1層（局精算）・第2層（公開event）を `raw/` に保存する。客観記録と別の `observations.json` へ提案・取消・成立・直後打牌とAIの疎な分析値を保存する。両者をplan digest・raw manifestに束縛する。手牌・合法手の全件dump、非公開evidence、認証情報の取得や保存は範囲外。別processのverifyは独立に記録したplan digestとrun receiptを定数として用い、raw、観測、summaryを再照合する。
- 分母はA席判断、Chi/Ponあり応答窓、RR Pass、全候補席局、候補席半荘、全block。提案・成立・維持・取消を件数で併記し、同じ席局・席半荘は集合で重複を除く。提案0の半荘も観測1行を持つ。成立があったblockは最初の適用差1件以上を表す。
- 主指標は各blockの `D=(S_A−S_B)/120` pt。合計はengineの順位点込み最終pt（内部0.1 pt）から計算し、ゼロ和と6配置を照合する。非発動blockもDをそのまま含める。全24個のD、等重み平均と標本SD（K−1）を記述する。
- 副指標は[局記録契約](engine-aabb-kyoku-record.md)の和了率・放銃率（分母はrole別の延べ席局数）、平均和了打点（和了1回あたり手役の移転額）、平均放銃失点（支払先の和了1件あたり手役の支払額）。供託等を含む収入・支払も別欄に残す。分母ゼロの条件付き値はnull。各局を独立標本として扱わない。副指標で主指標や投資判断を上書きしない。
- 調査は成立blockが5未満なら単独追加投資を保留、5以上なら実測単価・SD・非発動率で費用を再検討。符号や区間による優越判定・採用は行わない。検討用の尺度は仮にδ=1 pt、両側5%、80%の `K≈(2.80×SD/δ)^2`。K=24のSDは不確かで、SD=0でも低費用を推論しない。本計測中は資源と進捗だけを監視し、収支の中間閲覧・Kの継ぎ足し・条件変更は行わない。

## 予約と開始条件

- seed domain は `lisjong-engine-project-standard-v1-hanchan-v1`、populationは `heuristic-candidate-engine-aabb-rr-402-645`、ownerは `lisbun/lisjong-arena#645`。予約案は所定のauthorityから未使用24 seedを選び昇順に固定する。事前レビューとユーザー承認後に [seed契約](seed-registry.md) に従って予約・readback・重複照合を行い、allocation IDと権威側ledger snapshotを固定する。対象は既使用の確認seed、独立評価seed、他allocationと分離する。現時点で具体seedを割り当てていない。
- WSL側のext4に専用Git checkoutを作る。Windows checkoutを `/mnt/c` から見ると改行差でclean HEAD検査に失敗することを確認済み。新規venvに固定lisjong/engine/RiichiEnvとwheelを導入し、`pip check`、`SHA256SUMS`、BUILD-INFO、native/API、installed wheel bytes、Rust向聴・R5 probe、候補の合成試験を確認する。Arenaは `pip install --no-deps -e .` で専用checkoutから導入する。既存評価の依存pinは維持するため、`pip check` はArena登録の前に、実行中の依存照合は本runnerのplan/workerで行う。
- 承認は同じArena head、ホスト、依存・wheel、実行順、上限、時間帯、保存先、承認URLに対して行う。本計測の開始にはrehearsalの独立process readback成功と次節の予算内判定が必要。STOP・不一致・予算不足はそのまま報告し、承認を移用しない。

## 資源、停止規則、費用

**上限は合計4 CPU時間 / 4 wall時間、1半荘600秒、worker 1、AWS $0。** 起動後の連続作業を事前確認100秒、rehearsal 1,800秒、本計測12,400秒に割り当てる（合計14,400秒に対して停止余裕100秒）。各Linux cgroupを `CPUQuota=100%` と `RuntimeMaxSec` で制限し、親と子を合算する。ウォッチャー・回収の時間/CPUは残余枠に含め、枠が足りなければ開始しない。準備用venvの構築と合成試験は今回の事前作業として別記録する。

- `CPUAccounting=yes`、`MemoryAccounting=yes`、`MemoryHigh=3G`、`MemoryMax=4G`、`MemorySwapMax=0`、`LimitFSIZE=64M`、`KillMode=control-group`、`TimeoutStopSec=5s`、`UMask=0077`。Linuxの私有ext4領域を使い、事前に空き1 GiB以上、出力（stage・ログを含む）停止線512 MiB。出力は既存ディレクトリに重ねない。
- 最大15秒間隔で `systemctl --user show` の状態、`CPUUsageNSec`、`MemoryPeak`、cgroup `memory.events` と `memory.swap.current`、作業dirの `du -sb`、空き容量、完了half数だけを監視する。メモリ3 GiB到達、swap使用、oom、ディスク停止線、時間・CPU上限、監視不能、版・seed・配置不一致、例外、欠録、verify失敗でサービス全体を停止。stage出力は未検証のまま隔離する。再試行・再開・seed差し替えは行わない。
- 歴史的な単価 #623 0.0721 CPUh/block、#591 0.125 CPUh/block。24 blockは **1.73–3.00 CPUh**、2 blockのrehearsalを含む26 blockは **1.87–3.25 CPUh**。今回の有役判定・親併走・保存・verifyによる増分は未測定。親併走はA席のChi/Pon応答窓に絞り、手牌や全判断の記録を作らない。#623の共通raw 87–108 KB/blockを26倍すると約2.3–2.8 MB。疎な観測・JSON等の増分はrehearsalで確認する。
- rehearsalは各blockの6半荘wall合計とサービス全体のCPU・wall・peakメモリ・bytesを記録。最大6半荘合計 `t` に対し `24 × 1.25 × t + 120秒` が本計測12,400秒とCPU残予算の両方に収まる場合だけ開始する。2 blockなので校正幅は粗い。推計が超える場合は `NOT-STARTED-BUDGET`。Kをその場で削らず、校正だけで止め、次の計画で規模・単独／統合を再判断する。

[#591実績](https://github.com/lisbun/lisjong-arena/issues/591#issuecomment-6898904723) · [#623費用校正](https://github.com/lisbun/lisjong-arena/issues/623#issuecomment-7497538123)

## 承認後の実行コマンド

以下の変数は #645 に記録した値。専用checkoutで各phaseのplan digestを読み戻し、実行時の引数に明記する。runの標準出力は終了まで進捗と最終行のreceiptのみ。receiptはartifact directoryの外に保存して別processのverifyに渡す。開始前に同じsystemd設定を無負荷コマンドで検査する。

```bash
module=lisjong_arena.heuristic_candidate_engine_aabb.rr_402_development
# mode は rehearsal または measurement。measurement だけ registry_args を設定する
registry_args=()
# registry_args=(--ledger "$AUTHORITY_SNAPSHOT" --allocation "$ALLOCATION_ID")
"$PYTHON" -m "$module" plan --mode "$MODE" --wheel "$WHEEL" \
  --approval "$APPROVAL_URL" --output "$PLAN" --run-output "$OUTPUT" "${registry_args[@]}"
```

`PLAN_DIGEST` に固定したplanの出力、`PHASE_SECONDS` に1,800または12,400を渡す。rehearsalの `LEDGER` は空、measurementでは上記の権威snapshotを使う。同じ実行phaseで `run` → receipt回収 → 新規processで `verify` を連続実行する。

```bash
systemd-run --user --wait --pipe --unit="arena-645-$MODE" \
  -p "RuntimeMaxSec=${PHASE_SECONDS}s" -p CPUQuota=100% -p CPUAccounting=yes \
  -p MemoryAccounting=yes -p MemoryHigh=3G -p MemoryMax=4G -p MemorySwapMax=0 \
  -p LimitFSIZE=64M -p KillMode=control-group -p TimeoutStopSec=5s -p UMask=0077 \
  -- /bin/bash -eu -o pipefail -c '
    module=lisjong_arena.heuristic_candidate_engine_aabb.rr_402_development
    ledger=()
    if [[ -n $6 ]]; then ledger=(--ledger "$6"); fi
    set -o noclobber
    : > "$5"
    "$1" -m "$module" run --plan "$2" --digest "$3" --output "$4" "${ledger[@]}" | tee -a "$5"
    receipt=$(tail -n 1 "$5")
    "$1" -m "$module" verify --plan "$2" --digest "$3" --output "$4" --summary-digest "$receipt"
  ' bash "$PYTHON" "$PLAN" "$PLAN_DIGEST" "$OUTPUT" "$RECEIPT_LOG" "${LEDGER:-}"
```

起動前に `RECEIPT_LOG` が新規パスであることも確認する。正常終了時はCPU・wall・memory・diskの消費、plan/summary/manifestのdigest、局記録検証、件数・集計をIssueに残す。STOP時は到達工程・消費・停止理由を残す。未検証のrawを提出せず、確認後のseed状態遷移・保管は承認と正本の手順に従う。
