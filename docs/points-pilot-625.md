# RR対Champion・通常ツモpoints補正の独立pilot実行票

> **中止 / NOT-RUN / NOT-LAUNCHED** — [#625](https://github.com/lisbun/lisjong-arena/issues/625) はclosed / not planned。投資見送り。科学的NO-GOではない。[監視等の未解決指摘](https://github.com/lisbun/lisjong-arena/issues/625#issuecomment-7640721165)を保存し、以下の旧準備承認で再開・予約・追加準備を行わない。

計画v1／DEVELOPMENT。準備担当はChatGPT Work、実機担当はClaude Code Local。計画PASSと準備承認を受けた。**現時点はNOT-LAUNCHED。** 科学用実行・実対局・予約は本人の別承認後とする。[判断表](https://github.com/lisbun/lisjong-project/issues/134#issuecomment-7519872372)・[独立レビュー](https://github.com/lisbun/lisjong-arena/issues/625#issuecomment-7519985949)・[子Issue](https://github.com/lisbun/lisjong-arena/issues/625)

## 実行物を分離する

科学checkoutはArena `45db57cb23f7f0418a2c3aad535680115480cdbf`、lisjong `f4cb807b317517c4bbdbbc5c47837639163cc585`、engine `91af75e3aa11520c3b0543719dc74bb4c517ee06`。CPython 3.14.7、#623の依存、CI wheel 301071 bytes、SHA-256 `2924a3ec2c052a549b0a18aa65d3a9119bb8a9f60688a1f2a47a4c6449008d1c`、API 3／scoring 1。専用のWSL2・x86_64・1 workerとする。mainのpinや他Issueのwheelに追従しない。#623は同じ科学revisionでの費用・同一入力照合の証跡。今回追加のwrapper、時計、共通記録、独立refit、summary、実機のsystemd制御は別途検証する。

1. `SCI`を科学checkout、`REVIEW`を準備PRの読取checkout、`PREP_SHA`を独立レビュー済みの正確な40桁head（または同一treeのmerge）、`TOOLS`を新規のrepo外private directoryに設定する。既存の#623のwheelとローカル保存物を所有者が照合。代替wheelで開始しない。#623のprivate helperは本票の依存に含めない。
2. 空の`TOOLS`に下記4ファイルのみを書き出す。実行時は固定科学checkoutのvenv・scriptsを参照する。初回setupで作業者がenv・Python実体・固定checkoutのclean HEAD、`pip check`、wheelファイルとinstalled binary、probe・各ファイルSHA、独立に保管した期待値との一致を記録する。

```bash
set -euo pipefail
umask 077
mkdir -m 700 "$TOOLS"
for f in pilot_625.py pilot_625_science.py pilot_625_guard.py pilot_625_launch.sh; do
    git -C "$REVIEW" show "$PREP_SHA:scripts/$f" > "$TOOLS/$f"
done
sha256sum "$TOOLS"/pilot_625*
cd "$SCI"
source .venv/bin/activate
export PYTHONPATH="$SCI/scripts" PYTHONNOUSERSITE=1 LISJONG_SHANTEN_BACKEND=rust
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
python -c 'import calibration_623_stages as c; print(c.__file__)'
python "$TOOLS/pilot_625.py" probe
```

`probe`のみなら対局・seed・systemd・native wheelを使わない。別processのGILを保持するC関数を外側の時計で止める短縮fixture。科学用CLIに時間短縮やforce-passの指定はない。

## Claude Code Localへの引継ぎ

**先に実機の非対局preflightを完了し、初めて予約を検討する。** 現在の環境からユーザーPCのsystemd、mount、wheelの実物、#623保存helper、#285/#387の稼働状況は保証できない。#285/#387の計算・時間帯に競合すれば延期。旧preflightの数値は参考。以下を本人に提示し、実機上の対象範囲・実行時間帯と担当を確認する。

- 校正を保守的に0.44 CPU hとして既計上。残41,616 CPU秒。外部作業・停止・回収に最低900秒を残す。wallは校正50分17秒を引いた54,583秒、回収用1,800秒を留保。最初の環境準備・照合・予約の直前に `python "$TOOLS/pilot_625.py" origin` と実時刻を記録（それ以前の実機準備は開始時刻とCPU台帳に遡って含める）。起算後は判断待ち、WSL休止、cleanupまで連続。boot ID変更／時計不整合はSTOP。事前に済ませた準備用preflightのCPUも計上する。全工程でAWS $0。
- #623の残工程予測4.45 hに、追加の独立TRAIN再推定・stage identity／registry確認・補助診断の再読・外部停止・回収の全額が含まれると仮定しない。実行票用の初期見積りは下表。単一workerのCPU／wallで、校正からの外挿と追加余裕を含む**予算案**。同一scopeの事前見積りを本人承認に添付し、追加工程が枠を使い切る見込みならNOT-STARTED-BUDGET。

| stage（順番固定） | CPU秒 / wall秒の予約見積り |
|---|---:|
| identity | 60 / 120 |
| TRAIN | 6,600 / 7,200 |
| check-TRAIN | 120 / 240 |
| freeze | 180 / 300 |
| refit | 180 / 300 |
| EVAL | 13,200 / 14,400 |
| check-EVAL | 240 / 360 |
| analyze、verify 各 | 420 / 600 |
| setup・preflight・監視・回収の別枠（最終余裕込み） | 1,800 / 3,600 |

CPU計23,220秒（6.45 h、校正を含め約6.89 h）という運用上の余裕を置く。各stageの予算は入場時にremainingと比較する。実際の費用は各stage前後のslice累計差と外部作業を突合し、通常の対局を新たに走らせて計測しない。

### 監視とpreflight

専用実disk上の4 GiB以下ext4/xfs、rawは新規空directory・開始空き2 GiB以上。evidenceは外の別private directory、両方0700・umask 077。ランタイムのuser unit-directoryに下記の専用sliceを作り、`systemctl --user daemon-reload`。既存unitとの衝突時は開始不可。CPUQuota=100%は総量制御に使わず、`cpu.stat`を積算。スライスの生成から停止・回収までの総量と、外側の準備・台帳作業を合わせる。前工程の二重計上を避ける。sliceが再作成された場合は旧cgroupの最終値を保存し、新インスタンスの外部既消費として繰り越す。CPU計測が復元できなければSTOP。

```ini
# $XDG_RUNTIME_DIR/systemd/user/pilot625.slice
[Unit]
Description=RR points development pilot 625
[Slice]
CPUAccounting=yes
CPUQuota=100%
MemoryAccounting=yes
MemoryMax=8G
MemorySwapMax=0
```

preflight専用のlock JSONは `kind="no-game-probe"`、`raw`・`evidence`（新規絶対path）、`origin`（上記3 field）、`prior_cpu_seconds`（現slice外で発生した準備・過去のprobe CPU、校正分を除く）だけ。値とSHAをprivate台帳に保管し、`bash "$TOOLS/pilot_625_launch.sh" host-probe "$PROBE_LOCK" "$PROBE_SHA"`。この経路はregistry・plan・対局を読み込まない。実機ごとに以下をダミー負荷と専用unitだけで確認し、unit値、journalの停止理由、最悪遅延、残存PID数、memory.peak・events、wall/CPU、専用volumeのデバイスと空き、CPU台帳を保存する。

| 試験 | 受入条件 |
|---|---|
| 正常、native-hang | host-probeが正常終了。短縮試験ではGILを保持する子を停止、残存0。科学用1半荘では親と独立watchdogが開始から900秒を監視し、完了時にも経過を検査する。 |
| 主監視／外部watchdogの故障 | 専用ダミーで主監視をSIGSTOP、watchdogをSIGKILL／SIGSTOPする3試験。主pulse経過8秒またはsystemd WatchdogSec=20s・ExecStopPost/BindsToでtargetのcgroup全体停止。正常終了時の誤STOPも確認。 |
| CPU、wall、memory、disk | ダミーと短い残枠／専用の小さいhard上限で各停止理由・遅延を確認。科学用は6 GiB soft・8 GiB hard・swap 0、OOM/max、空き256 MiB以下でSTOP。監視不能（存在しないcounter、読取不能、broken heartbeat）でも停止。 |
| WSL運用 | sliceと両serviceの実cgroup、cpu.max/usage_usec、memory.max/swap.max、RuntimeMaxSec、scope外CPU（watchdogはslice内）、経過時計・cleanup余裕を照合。監視ログを失った場合、業務unit・他Issueを止める必要がある場合は開始不可。 |

host-probeは短いので、別unitで故障注入する場合は同じproperty・cgroup配置・停止依存を使い対象のunit名・PIDを照合。自動化済みは通常起動と短縮native-hang。OS全体の障害に対する絶対停止や停止遅延ゼロは仮定しない。実測遅延に余裕がなければ残枠を縮めるかNOT-STARTED。失敗した本体をpreflight扱いで再起動しない。

### 将来の実行・予約承認が得られた後のみ

1. 本人の直接承認とIssue記録、レビュー済みhelperのSHA、UTC/JST起算時刻、実機preflight、非競合を照合する。最新mainの正規Seed Registryで履歴を検証。全domain全state、legacyと台帳外既使用を排除して小さい順で未使用を選び、TRAIN20・EVAL40の2 allocationに分ける。owner `lisbun/lisjong-arena#625`、domain `lisjong-engine-project-standard-v1-hanchan-v1`、protocol `arena-rr-champion-engine-aabb-draw-correction-points-v1`、population `pilot-625-train` / `pilot-625-eval`、split `TRAIN` / `EVAL`、arena_revisionは科学checkout。片側のみ成功・中止・失敗時には実行せず、新しい予約をRETIREDとして記録。完全TRAINでκ=0は使用したTRAINをCOMMITTED、未使用EVALをRETIRED。正常完走・採用した証拠は両方COMMITTED。途中STOP/INVALIDは予約・消費分ともRETIREDとして処置し、再利用しない。これらのmutationはすべて別承認の範囲を確認する。
2. live snapshotの履歴検査結果、branch SHA、canonical file SHA、authorizing binding、全allocation以外に除外した整数の一覧を保存。`main`のbootstrapや手編集ledgerは使わない。承認済みlockのfieldは次表。数値・URL・digestを本人の承認と独立台帳から取り、検査対象の自己申告だけで置き換えない。

| lockのkey | JSONの内容 |
|---|---|
| kind, execution_approval | `pilot-625-v1`、本人による科学実行・予約承認の記録URL（計画PASSや準備許可のURLは不可） |
| origin, prior_cpu_seconds | originのUTC epoch秒・CLOCK_BOOTTIME秒・boot_id（keysは `utc,boot,boot_id`）、起算後の現slice外CPU秒 |
| raw, evidence, plan, wheel | privateな絶対path。plan・lockはrawと別に保管 |
| ledger, ledger_sha256, excluded_seeds | 正規live branchから取り出したsnapshotの絶対path、生bytesのSHA-256、台帳外も含む事前除外整数の配列 |
| TRAIN, EVAL | それぞれ `{"seeds":[...],"binding":{...}}`。各receiptの5 fieldは正規workflowのshow/binding出力、完全リストと順序を事前確認 |
| stage_estimates | 上表identity～verifyの各名前から `[CPU秒,wall秒]` への対応 |
| plan_sha256 | 事前登録したpoints planの期待SHA。実行中は上書き不可 |

3. 二つの予約・順序付きseed一覧を独立照合してから、次の順に進む。make-planは新規fileにだけ書く。事前台帳と照合したplan digestを追加した**最終lock**をwrite-onceで別に保存。期待SHAは実行対象からその場で再計算した値をそのまま渡さず、別保管値を入力する。実行直前にもう一度live `show/check` し、binding・所有・状態・revision・全domain除外を照合する。台帳が進んだ場合は無関係な更新か確認して最新snapshotを承認範囲内で確定する。EVALはTRAIN完了・凍結・別process再推定一致の後に自動解放する。

```bash
python "$TOOLS/pilot_625.py" make-plan "$INPUT_LOCK" "$INPUT_LOCK_SHA"
# 最終lockと独立台帳の照合を終えてから1回だけ
bash "$TOOLS/pilot_625_launch.sh" run "$FINAL_LOCK" "$FINAL_LOCK_SHA"
```

## 判定・費用照合・終了

- 各splitは同一対局のpaired結果とcommon第1/2層を保存する。fresh workerでmanifest・各row・全6配置・独立計算のraw Dを照合。別workerで受領時TRAIN digestからκを再導出してfreezeに照合。EVAL後は別workerからanalysisと診断を再実行し、summary完全一致を要求する。K<20や欠損の異常をκ=0終了に流さない。
- EVALの両側95%区間は凍結κ条件付き。paired block 10,000回、seed 13401。厳密なκ・r、raw/補正の平均・分散/SD、XとκX、平均差CI、上位5、役別4副指標と分母をprivateに残す。CI欠落、補正後一定、等号、感度内で不一致はINCONCLUSIVE。正のκに対するクリアな悪化と単なる不明を区別。TRAINのκ=0は全20 blockと再推定が揃ったときだけNO-GO。科学用値を見ての再fit・除外・再試行・seed追加はしない。
- 集計の `economic_signal_before_cost_reconciliation` は仮判定。**最終費用照合が済むまで経済性は未確立**。P=12、M=1、K₀=574を固定。二軸9セル（c₀=.0721s、a=q c₀、s=.75/1/1.25、q=.988/1.009/1.042）を用いる。C₀=574c₀、C₁=12+20a+.01633+.00245+K(a+.00170)。raw統計の U<201/574 かつ技術PASSでGO候補、L>303/574 でNO-GO候補。統計的低下はU<1、悪化はL>1。正規のCI未確立なら算出不能と記す。
- 各receiptにあるstage前後のslice CPU/UTCと監視ログから、生成・common/paired保存・block verify、両層の照合、追加の診断・refit・独立verify・回収を別記する。生成/照合worker CPUから4副指標集計を引いた60 block平均を参考出力する。#623は2単独block、単価にreal workerの環境照合・起動やverifyも入り、shapeのみ除外。新経路はsplit単位の起動・stream verify・独立raw Dなどの差がある。差分のCPUを同じ範囲へ戻した金額と根拠を記す。対応を確認できない場合、または対応後単価が [.0721×.75×.988, .0721×1.25×1.042] の外なら**経済性INCONCLUSIVE**。数値が範囲内というだけでは比較可能と判定しない。
- 完了報告は3欄。①統計（rとCI、生/補正平均等）②経済性（費用境界、追加F₀/F₁・変動費、差分の有無）③技術（pilot上限、verify・cleanup、将来Kは未確立）。GO候補ではK=ceil(574U)で追加費用を含め全9セルで20%節約と60h以内が成立するか確認。NO-GO候補ではK=ceil(574L)で通常固有費込みの有利セルに逆転がないか確認。費用の未確立・逆転時はINCONCLUSIVEにだけ変更可。技術STOP/INVALIDでは部分sample判定をしない。GOの用途は次段階の検証設計まで。
- `finished`の成功は科学処理の終了。両unit・子孫0、sliceの最終CPU、watchdog/ledger、最終wall・OOM/swap・disk peak、approval/lock/plan/freeze/summary/receipts/digest、allocation処置を回収。freezeの非privileged fileも別保管し、所有者がraw（common/capture、stagingや失敗時残骸含む）の専用path・mountを確認して削除、unmount/loop解除とimage削除を検証。停止時は隔離し、原則終了時、遅くとも回収/停止から7日以内に削除と実時刻を記録。回収に伴う超過はそのまま報告。Issueには集約・費用とdigestのみ。期限・監視・照合違反を統計的NO-GOと記録しない。
