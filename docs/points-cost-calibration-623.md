# RR対Championのpoints補正費用校正・ローカル実行票（Arena #623）

**状態は実行承認待ち。** この実行票の承認対象はDEVELOPMENTの費用校正1回。#623への準備承認、旧Gの承認、PRのレビューPASSは実行承認に代用できない。独立レビューの対象headまたはその同一treeのsquash mergeをユーザーが指定し、#623に実行承認を記録する。担当者・実行ホスト・#285と重ならない時間帯、実行commit、下記digest、wheelの絶対パス、private出力先、承認コメントURLを実行票の値として同Issueに追記する。別ホスト・revision・入力への変更やSTOP後の再試行は別判断。

## #600のGを援用できる範囲

| 証拠 | 適用範囲 |
|---|---|
| [旧Gと独立verify](https://github.com/lisbun/lisjong-arena/issues/600#issuecomment-7254386729) | Arena `231319e7ff057c653bce8da363bdf28553dc907b`、24半荘、CPU 30分54秒（0.515 CPU h）。gate digest `1f38e195e149bb7f15cc3ff2b52da4bfdd26522d5615e02a1ad5011fe521c878` |
| 旧G→points実装 `9ce1995e6a50c050230dc6ce483fc20106b8d996` の静的差分 | pyprojectの2 pin、Rust backend/gate、通常hanchan、RR/Championのpolicy catalog、#591 executor、capture hook本体は同じ。#605/#606の保存・読込、#620/#622のpoints・join・producer、今回の校正用観測は独自に検査する |
| 実行時の照合 | WSL2 Linux x86_64、CPython 3.14.7、lisjong `f4cb807b317517c4bbdbbc5c47837639163cc585`、engine `91af75e3aa11520c3b0543719dc74bb4c517ee06`。旧GのCI wheel `lisjong_native-0.1.0-cp314-cp314-manylinux_2_28_x86_64.whl`、301071 bytes、SHA-256 `2924a3ec2c052a549b0a18aa65d3a9119bb8a9f60688a1f2a47a4c6449008d1c`、native API 3、scoring API 1。親の準備段階と各実pair workerでinstalled binary・revision・Rust probeを照合する |

これは旧Gの証跡と呼出経路の対応付けであり、現headのG実測結果は未取得。差分または環境から対応を説明できない場合は対局を開始しない。追加Gの候補は旧条件の12半荘×独立2回＋verify、旧実績0.515 CPU h。必要性・総費用を再提示する。今回の3時間に自動追加しない。

## 固定スケジュールと照合

1. この作業専用のclean checkoutで依存pinとwheelを確認する。形式はRR points、AはRR（push-dora 1、push-wall 24、fold-dora 1）、Bはplacement-aware-speed-call、ルールは#591のlocked RuleSet。1 worker・各段階は新しいprocess。実データと合成データには別のplan・保存先を使う。
2. 既使用seed 591000で通常→capture、591001でcapture→通常。それぞれ全6配置を順に1回、計24半荘。両側とも同じ選択hook、policy/selector回数、CompletedMatch・最終点を照合し、#591の第1・第2層を `event_facts_required=True` で保存する。別processでmanifest、plan・環境binding、配置順、event factsを読み戻す。補正側では同じ対局からpaired producerにも書き、pairedの第1層と共通記録の全行を照合する。各seedの2条件が揃ったところで選択列等のdigestと共通raw manifestを突合する。real splitのTRAIN/EVALは保存形式上のroleで、実pairのκ・r・棋力は計算しない。
3. 合成6・24・240半荘は各1・4・40完全block、各半荘495行。局結果は既存の手書き精算fixture、盤面は独立の決定的生成器で作る。6はread/joinとその再計算。24は別の合成TRAIN 2 block、240は20 blockを用いる。TRAINの鏡像配置と手計算できる通常ツモで正のκを確保し、EVALは配置別の異なる盤面を生成する。κをfreeze・再読後、24は1 resampleの結合確認、240は固定解析seed 13401で10,000回のpaired bootstrap。240で全反復完了かつ補正後分散が正の場合だけ費用を採用する。別processで同じ合成入力・凍結digestから再解析し、完全なsummaryのdigestを照合する。小規模の退化例を240の単価に代用しない。
4. 合成と実pairそれぞれで件数、保存bytes、正確率カテゴリ数の分布、drawer純手牌枚数・異なる手牌数を記録する。向聴は13枚と副露相当の10枚で候補追加後にnativeへ到達する。実pairでは観測専用にpre-drawの形を集計し、補正計算は呼ばない。合成側のnative call増分、fresh process、TRAINの対称性を添える。pinの公開counterはnative呼出数のみでcache hit/missの内訳は未観測。独立生成した盤面は実対局の時系列ではないため、手牌・候補カテゴリ分布・bytesの差を併記する。

## 実行コマンド（ユーザーの実行承認後）

ローカルの専用WSL2、既設のPython環境とwheelを使う。スワップ制御・CPU会計を委譲されたsystemd user managerとcgroup v2が必要。作業diskは専用の**実disk上のext4/xfs（ファイルシステム容量4 GiB以下、開始時空き2 GiB以上）**を指定する。poll間の書込も容量で制限する。tmpfsはconsumerのメモリ測定に混入する。ユーザー所有の0700の作業親directoryを用意し、出力はその下の新規パス1個に限定する。#285の実行領域、評価artifact保存先、AWSは使用しない。環境構築や新規volume作成が別途必要な場合、その費用を見積もってから承認対象に含める。

次の4変数を実行票の記録値で設定する。確認用のheadは独立レビューと照合する。実行票とコードのdigestはこのコマンドで採取できる。

```bash
git rev-parse HEAD
git status --porcelain
sha256sum scripts/*623*.py docs/points-cost-calibration-623.md \
  tests/_engine_aabb_record_fixtures.py tests/test_engine_aabb_half_settlement_fixtures.py
```

```bash
# ARENA623_HEAD   承認対象の40桁commit
# ARENA623_RECORD #623の実行承認を記録したコメントURL
# ARENA623_WHEEL  旧Gと同一のwheel（絶対パス）
# ARENA623_OUT    専用disk上の新規directory（絶対パス）
set -eu
: "${ARENA623_HEAD:?}" "${ARENA623_RECORD:?}" "${ARENA623_WHEEL:?}" "${ARENA623_OUT:?}"
test "$(git rev-parse HEAD)" = "$ARENA623_HEAD"
test -z "$(git status --porcelain)"
systemd-run --user --wait --collect --service-type=exec --unit=arena-623-calibration \
  --working-directory="$PWD" -p CPUAccounting=yes -p CPUQuota=100% \
  -p MemoryAccounting=yes -p MemoryMax=8G -p MemorySwapMax=0 \
  -p RuntimeMaxSec=14400 -p KillMode=control-group -p TimeoutStopSec=2 \
  -p UMask=0077 -p LimitCORE=0 -p StandardOutput=null -p StandardError=null \
  --setenv=OMP_NUM_THREADS=1 --setenv=MKL_NUM_THREADS=1 --setenv=OPENBLAS_NUM_THREADS=1 \
  --setenv=RAYON_NUM_THREADS=1 --setenv=PYTHONHASHSEED=0 --setenv=PYTHONDONTWRITEBYTECODE=1 \
  --setenv=LISJONG_SHANTEN_BACKEND=rust \
  "$PWD/.venv/bin/python" "$PWD/scripts/measure_points_cost_623.py" \
  --approved-head "$ARENA623_HEAD" --approval "$ARENA623_RECORD" \
  --wheel "$ARENA623_WHEEL" --output "$ARENA623_OUT"
```

## 上限、異常時、回収

- ローカルのみ、AWS $0。累積CPU 10,800秒、経過14,400秒。準備、生成、保存、再解析、独立verify、回収を同じserviceに入れる。CPUは全子process・監視を含む `cpu.stat`、wallは単調時計とsystemd。初回の通常blockの開始見積りは420秒、以降は実測block最大×1.25との大きい方。240の重い工程は24の同種工程のCPU/wall最大×12.5、分析と再解析に各900秒を加算。全工程で停止余裕60秒を先取りし、実測中は1秒poll・CPU/wall上限の5秒手前で停止する。事前見積りは完走保証ではない。
- メモリはcgroup生涯peak 6 GiB到達でSTOP、hard 8 GiB、swap 0。段階別にはworker最大RSSを別記する。1半荘900秒、全工程の作業disk 4 GiB。監視不能、上限到達、OOM、worker異常終了、input/digest・局記録・選択列の不一致、bootstrap未完了は `STOP/INVALID`。次工程の余裕不足は初回 `NOT-STARTED-BUDGET`、途中 `INCONCLUSIVE-BUDGET`。サービスが強制終了した場合は最後の完了工程・最後のsampleを参考記録に留める。再試行、seed追加、縮小サイズの成績による救済は行わない。
- 成功時は独立verify後にprivate一時領域を削除して削除時間も課金し、集約・digestのみの `report.json` を残す。停止時のrawは所有者限定で隔離し、7日以内に同じ担当者が削除・記録する。Issueへの転記は状態、件数、digest、CPU/wall、memory/disk、算出境界のみ。手牌、選択行動列、成績、rawや個別traceを転記しない。

## 報告と判断

`report.json`の工程CPUはcgroupの差分。worker内訳は入れ子を引いたCPU/wallで、process生成・監視等は残差に入る。工程合計と全cgroup CPUとの差を残す。通常側のgame内にはfactory生成が含まれ、capture側のfactory生成はpaired書出し工程に含まれる。game欄の比だけを純粋なcapture overheadと読まず、CPU内訳と全block費用の両方を使う。保存量は実bytes、disk peakはsampled、メモリはcgroup peakとworker RSSを区別する。#591の0.125 CPU h/blockは別環境の既測値となる。

完走時は通常・capture各2 blockの実測と、合成の独立TRAIN freeze、EVAL read/join/V1、bootstrap、verifyの実測を別欄に残す。将来比較の試算は+2 pt、K₀=574、P=12 h（校正込み）、M=1/3/5。比較固有TRAINは20 block分の生成・保存・verifyと合成20 block freezeから積む。通常側と補正側は同等の第1/2層を含み、capture側の形状調査費用は単価から除く。費用幅は各2 blockの小さい方×0.8、大きい方×1.25とし、20%節約・60 h・両条件で許容される整数block数と必要削減率を出す。95%区間ではない。

補正をかける40 blockの読込・joinを可変費、bootstrap等の残りを40 blockの費用で固定した**条件付き外挿**である。#591固有の半荘ごとのworker起動・環境検査、stage marker・全stageの最終集約/verify、将来サイズでのbootstrap増分・consumer改修費は未校正。共通の選択hookの負荷も両側に含む。これらが必要な将来比較には費用を戻し、測れていない場合は全費用・採算を未確立とする。pilotは校正累計と20/40 block見込みの合計を12 h案と比較し、メモリ・容量・実行可否を別欄にする。実分散削減率と棋力の判定はこの校正の成果に含まれない。
