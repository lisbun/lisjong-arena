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
- shadowあり / なしの客観記録の不一致（下記。G1・G2は読み戻しでも再確認する）
- 件数の不整合: 候補ごとに 0 ≤ 発動 ≤ ゲート到達 ≤ 評価 ≤ 範囲内 ≤ 焦点席の判断、
  発動 = 発動したが行動が同じ + 分岐（0か1）。scope `all`では範囲内 = 全判断
- 集計時の記録の欠落・重複・順序違い・計画外の(seed, 席)、別の計画（同じ設定の別runを含む）の記録、
  完了markerと記録fileの不一致、計画外のfile（STOP・別のshard数や番号・監督のSTOP等）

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

### 計画・監督・独立readback

段階（G1 / G2 / M、下記）ごとに、空のdirectoryへ計画を書いてから実行する。

```text
plan        計画（plan.json）を書く。そのSHA-256がrun identity（同じ設定でもrun_idが違う）
supervise   全shardを子processで最大parallelism個ずつ実行し、外から上限を強制する
run-shard   1 shard（superviseが起動する。単独では使わない）
verify      別processで読み戻して検査し、PASSならsummary.jsonとVERIFY-PASS.jsonを書く
```

- **計画**（`plan.json`）: 段階、seed範囲、shard数、並列数、段階の上限、seedの出所（下記）、
  Arena revision（clean・mainにmerge済み）、wheelのSHA-256、候補identity、shadow / 探索空間のversion、
  gate（前の段階のVERIFY-PASS.jsonのSHA-256）とその使用量。scopeとshadowなしとの比較は段階で決まり、
  callerは選べない（G1: `all`・比較あり、G2: `all-last`・比較あり、M: `all-last`・比較なし）
- **gateの結合**: G2の計画はG1の、MはG1・G2の`VERIFY-PASS.json`を要求する。計画を作るときに
  gateのdirectoryを読み戻して検査し直し、保存済みのsummary・PASSと一致すること、同じArena revision・
  wheel・seedの出所・候補であること、G2がそのG1の上でPASSしていることを確かめる
- **累積上限**: 各段階の上限（CPU時間・経過時間・保存容量）は、全体の上限（CPU 30時間・経過9時間・
  100 MB）からgateの実使用量を引いた残りを超えられない。並列数 × processごとのRSS上限は6 GiB以下、並列数は4以下
- **shard**: 全(seed, 席)を通し番号でshardへ配る（Mは16 shard × 50組、G1・G2は4 shard × 4組）
- **監督**（`supervise`）: 子processをprocess groupごとに起動し、監督processが消えたら子も止まる
  （Linuxの`PR_SET_PDEATHSIG`）。`/proc`から子のCPU時間とpeak RSS（VmHWM）を読み、終了した子は
  rusageで数える。次のどれかで全shardを止め（SIGTERM、猶予後SIGKILL）、残存processがないことを
  確かめて`SUPERVISOR-STOP.json`を残す。自動再試行はしない
  - 段階の累積CPU時間・経過時間・保存容量の超過、子のpeak RSSの超過
  - 1組の上限（G1・G2は2半荘分）+ 猶予300秒を超えて、子のtiming行が増えない（ハング）
  - 子のSTOP・異常終了・DONEのない終了
  - `/proc`を読めない（監視不能はfail closed）
- 子process（`run-shard`）も、1組・shardの経過時間・RSS・保存容量の上限を内側で検査する（二重の上限）
- **独立readback**（`verify`）: 計画のSHA-256、監督の完了記録（全shardが終了コード0、段階の上限内）、
  各shardのmanifest・DONE（各記録fileのSHA-256とbyte数）・各行の計画SHA-256、計画から導いた
  (seed, 席)の順序と件数（objective・shadow・timingの3列）、件数の整合、G1・G2のshadowあり / なしの
  一致を突き合わせる。どれかが合わなければSTOPで、summaryを作らない

### 保存物（`<output>/`、段階ごとに別directory、write-once）

| file | 内容 |
| --- | --- |
| `plan.json` | 上の計画（正規化JSON） |
| `manifest-shard-III-of-NNN.json` | 計画SHA-256・run_id・shard・件数・Arena revision・環境（wheel SHA-256、native SOURCE_REVISION、lisjong / engine / Arenaのprovenance、CPU数、platform、thread設定） |
| `objective-….jsonl` | 客観記録（上の表）と、G1・G2ではshadowなしrunの客観記録。final pointsは含めない |
| `shadow-….jsonl` | Policy側の観測（候補ごとの段階別件数と最初の分岐） |
| `timings-….jsonl` | 組ごとのshadowなし / ありそれぞれのwall・CPU時間、組のwall、peak RSS |
| `DONE-….json` / `STOP-….json` | 完了marker（各記録fileのSHA-256とbyte数）/ 停止理由 |
| `log-….txt` | 子processの標準出力・標準エラー |
| `SUPERVISOR-DONE.json` / `SUPERVISOR-STOP.json` | 監督の記録（shardごとの終了コード・CPU時間・peak RSS、段階の使用量、停止理由、残存process） |
| `summary.json` / `VERIFY-PASS.json` | 独立readbackがPASSしたときだけ作る候補別集計・時間集計と、次の段階へ結び付ける要約 |

時間集計は組の数（`pair_count`）と半荘の数（shadowなし・ありそれぞれ）を分け、G1・G2では
shadowなし / ありのCPU時間・wallと比を出す。

```bash
set -euo pipefail  # どのコマンドもSTOP・非0なら、その場で後続を実行しない
# 実行前に次の変数を実行記録の具体値で置き換える
ledger_revision=...  # seed-registry branchの40桁revision
ledger=...           # git show "$ledger_revision":src/lisjong_arena/seed-ledger.json > "$ledger"
wheel=...            # pinからbuildしたwheel
root=...             # Arenaのcheckoutの外（clean HEADを要求するため）
shadow_cmd=(python -m lisjong_arena.heuristic_candidate_engine_aabb.all_last_placement_shadow)
common=(--ledger "$ledger" --wheel "$wheel")
caps=(--max-pair-seconds 600 --max-shard-wall-seconds 6000
      --max-shard-output-bytes 20000000 --max-rss-kib 1572864)
stop_after=(timeout --signal=TERM --kill-after=120)

# G1（386000..386003 × 4席 = 16組、4 shard × 4組）
"${shadow_cmd[@]}" plan --stage G1 --seeds 386000..386003 --shards 4 --parallelism 4 \
  --output "$root/g1" --ledger-revision "$ledger_revision" "${common[@]}" "${caps[@]}" \
  --max-cpu-seconds 7200 --max-wall-seconds 3600 --max-output-bytes 20000000
"${stop_after[@]}" 4500 "${shadow_cmd[@]}" supervise --output "$root/g1" "${common[@]}"
"${shadow_cmd[@]}" verify --output "$root/g1"

# G2（同じ16組、scope all-last）
"${shadow_cmd[@]}" plan --stage G2 --seeds 386000..386003 --shards 4 --parallelism 4 \
  --output "$root/g2" --ledger-revision "$ledger_revision" "${common[@]}" "${caps[@]}" \
  --max-cpu-seconds 5400 --max-wall-seconds 3600 --max-output-bytes 20000000 \
  --gate "$root/g1"
"${stop_after[@]}" 4500 "${shadow_cmd[@]}" supervise --output "$root/g2" "${common[@]}"
"${shadow_cmd[@]}" verify --output "$root/g2"

# M（386000..386199 × 4席 = 800組、16 shard × 50組）
# 次の3つは、G1・G2のVERIFY-PASS.jsonのusageから計算し、実行記録に数値で固定する
m_cpu=...    # 108000 − G1・G2のcpu_seconds − 3600（予備）
m_wall=...   # 32400 − G1・G2のwall_seconds − 1800（予備）
m_bytes=...  # 100000000 − G1・G2のoutput_bytes − 5000000（予備）
"${shadow_cmd[@]}" plan --stage M --seeds 386000..386199 --shards 16 --parallelism 4 \
  --output "$root/m" --ledger-revision "$ledger_revision" "${common[@]}" "${caps[@]}" \
  --max-cpu-seconds "$m_cpu" --max-wall-seconds "$m_wall" --max-output-bytes "$m_bytes" \
  --gate "$root/g1" --gate "$root/g2"
"${stop_after[@]}" "$((m_wall + 900))" "${shadow_cmd[@]}" supervise --output "$root/m" "${common[@]}"
"${shadow_cmd[@]}" verify --output "$root/m"
```

`timeout`は外部コマンドなのでshell関数を起動できない。コマンドは配列（`shadow_cmd`）で渡す。
STOP（終了コード2）・`timeout`による停止（124 / 137）・その他の非0では、`set -e`により後続の段階へ進まない。

各段階の後に、`pgrep -af "all_last_placement_shadow run-shard"`が何も出さないこと（残存processなし）を
確かめて実行記録に残す。`timeout`は監督自身のハング・停止猶予の超過に対する外側の停止手段で、
監督が止まると子processは`PR_SET_PDEATHSIG`で止まる。

`plan`・`supervise`・`run-shard`は開始前に、clean・merge済みのArena HEADが計画のrevisionであること、
wheelとinstalled nativeのbyte一致・SOURCE_REVISIONとlisjong pinの一致・wheel SHA-256が計画と同じこと、
seedが下記の固定した出所に入ることを要求する。

### seedの出所（固定）

#387で使えるのは、live ledgerのlisjong #384のallocation
`a299249d70bd7fd097961a664925bb8dc6adcdfea8162f2ea5fe85e8856e2fea`（domain
`lisjong-engine-project-standard-v1-hanchan-v1`、DEVELOPMENT-SELECT、COMMITTED、owner
`lisbun/lisjong#384`、`386000..388399`）のうち **386000..386199** だけ（`ELIGIBLE_SEED_SOURCE`・
`PERMITTED_SEED_RANGE`）。そのallocationがledgerにちょうど1件、固定した内容で存在し、同じdomainの
他のallocation（COMMITTEDのformal test・OFFLINE-EVAL、RESERVED、RETIREDを含む）がseedと重ならない
ことを要求する。ledgerのSHA-256と`seed-registry` branchのrevisionを計画に記録する。

## 2. 発動頻度測定の実行計画（案、未承認）

lisjong #387の測定計画の正本は同Issueのコメントで、ここには同じ内容を記す。
**ユーザーの計画承認（project #118）の前には実行しない。**

### 固定するrevision・環境

| 項目 | 値 |
| --- | --- |
| lisjong | `c0bf758d30696296839d67bad9ad4b95b4385651`（lisjong PR #397のmain merge commit、Arenaのpin） |
| Arena | 本機能のArena PRのmain merge commit（clean HEAD・mainにmerge済みを要求） |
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
| G1 不変性gate（全判断） | 386000..386003 × 4席 | all | あり | 16組（32半荘）、4 shard × 4組 |
| G2 不変性gate（測定条件） | 386000..386003 × 4席 | all-last | あり | 16組（32半荘）、4 shard × 4組 |
| M 測定 | 386000..386199 × 4席 | all-last | なし | 800組（800半荘）、16 shard × 50組 |

G1 → G2 → Mの順に実行する。G2の計画はG1の、MはG1・G2の独立readback PASSに結び付き、
読み戻しが合わなければ計画を作れない（上記）。Mの集計はすべてのshardがDONEになってから1回だけ行う。
G1・G2は小規模なsmoke gateで、母集団全体の非干渉の証明ではない。

### 候補別の測定項目（記述のみ、判定なし）

- 分母: 800 (seed, 席)、200 seed（候補間で共通）。オーラスの判断がある(seed, 席)の数
- ゲート到達・規則発動・実際の行動変更（分岐）の、(seed, 席)数と判断数。発動したが行動が同じ判断数
- 分岐seed数（分岐を1つ以上含むseedの数）
- 分岐の内訳: 規則（push / fold）、局（南4局 / 西場以降）、親/子、分岐時の着順、変更の種類
- 時間・資源: 組・半荘あたりのwall・CPU時間（平均・最大）、G1・G2はshadowなし / ありそれぞれと比、peak RSS、保存容量

### 見積りと上限

1半荘（RR 2席 + Champion 2席）は#591の同じ環境で平均75秒・最大160秒、peak RSS 約270〜410 MiB。
合成入力での計測では、RRの1判断が約10 ms、6候補の評価が約100 ms（ゲート内は約240 ms）。

| 段階 | 1組の見込み | CPU時間の見込み | 経過時間（4並列） |
| --- | --- | --- | --- |
| G1 | shadowなし約75秒 + 全判断shadow約190秒 | 約1.2時間 | 約20分 |
| G2 | shadowなし約75秒 + オーラスだけshadow約85秒 | 約0.7時間 | 約12分 |
| M | 約85秒 | 約19時間 | 約5時間 |

| 上限（超えたらSTOP） | 値 | 強制する場所 |
| --- | --- | --- |
| 1組のwall | 600秒（G1・G2は進捗の監視で2半荘分の1,200秒 + 猶予300秒） | 子process（組の終了時）・監督（進捗がないとき） |
| shardのwall | 6,000秒 | 子process |
| 段階のCPU時間 | G1 7,200秒、G2 5,400秒、M = 全体の残り（最大でも30時間 − G1・G2の実使用量） | 監督 |
| 段階の経過時間 | G1 3,600秒、G2 3,600秒、M = 全体の残り（最大でも9時間 − G1・G2の実使用量） | 監督 |
| 全体のCPU時間 / 経過時間 / 保存容量 | 30時間 / 9時間 / 100 MB（段階の上限の和として計画が強制） | 計画 |
| processごとのpeak RSS | 1.5 GiB（4並列で6 GiB以下） | 子process・監督 |
| 保存容量 | shardごと20 MB、段階ごと20 MB（M = 全体の残り） | 子process・監督 |

Mのshardは50組で、平均85秒なら約4,250秒。shardのwall上限6,000秒は1組平均120秒までに相当し、
#591の最大160秒の組が多数続く場合はSTOPする（結果を採用しない）。経過時間は16 shardを4並列で
4巡して約4.7時間の見込み。段階の間の待ち時間は全体の経過時間に数えない。

### 実行承認前の確認事項（未実施。対局を伴わない確認だけで行う）

- **範囲**: G1・G2は各386000..386003の16組、Mは386000..386199の800組に固定する。CLIが受け付ける
  他の範囲・shard数・並列数は承認範囲ではない
- **段階間の環境一致**: 計画（gate）が結ぶのはArena revision・wheel・seedの出所・候補だけで、
  実行環境の一致は各段階内のmanifest比較に留まる。G1・G2・Mは同じホスト・同じvenvで、
  Python・lisjong-engine・CPU割当（`nproc`）・thread設定（`OMP_NUM_THREADS` / `MKL_NUM_THREADS` /
  `RAYON_NUM_THREADS`）を固定する。各段階の開始前に、これらとkernel・`pip freeze`のSHA-256を
  記録した環境票を作り、G1の環境票と一致しなければ開始しない。Mの集計を採用する前に、
  G1・G2・Mの`manifest-*.json`の`environment`が一致することも確かめる
- **予算に含める工程**: 監督が数えるのは段階ごとの子processのCPU時間、`supervise`の経過時間、
  保存容量（DONEまで）。`plan`・`verify`・監督自身・段階間の読み戻し・停止猶予は数えないため、
  Mの上限は全体上限から予備（CPU 1時間・経過30分・5 MB）を引いて決める（上のコマンド）。
  段階の間の待ち時間は全体の経過時間に数えない
- **上限の意味**: 上限は計画が固定し、監督が数秒ごとのpollで検査してSTOPする。超過の瞬間に
  止まる厳密なhard capではなく、poll間隔と停止猶予（最大でSIGTERM後10秒 + SIGKILL）だけ超え得る。
  監視不能・未完了・STOPした段階は採用しない
- **残存process**: 監督はSTOP時にprocess groupの残存を確かめて記録する。成功時は上記の`pgrep`で確かめる
- **作業環境の継続時間**: Mは単一の監督の下で約4.7時間（上限は<M-wall>）続く。AI作業環境の
  コマンド実行には時間制限（background実行で最大2時間）があり、これが残る限り**Mはそのまま開始しない**
  （NOT-STARTED）。承認前に、対局を伴わない合成process（例: 監督と同じ起動方法で`sleep`する
  子processを<M-wall>以上監視する）で、単一の監督がMの経過時間を通して継続できることを確認する。
  G1・G2はそれぞれ1時間の上限で、この制限内に収まる
- **実行環境**: G1・G2・Mは、Mまで続けられると確認した同じ環境で、G1から実施する。別の環境で
  先に行ったG1・G2をMへ流用しない。実行環境の選定は別に判断する
- **smoke gateの範囲**: G1・G2は4 seedのsmoke gateで、母集団全体の非干渉の証明ではない。Mの二重runはしない

### STOP条件（STOPしたら再試行・条件変更・seed追加をせず、結果を採用せずに報告する）

- G1 / G2での客観記録の不一致
- `ShadowInvariantError`（発動なしの行動差、打牌以外の差、候補の例外・不正行動）
- engine・Policyの例外
- 上限の超過、ハング（進捗のない子process）、監視不能（`/proc`を読めない）
- 開始時の検査の失敗（Arena HEADがclean・merge済みでない、wheel / revisionの不一致、固定した出所に入らないseed）
- 前の段階の読み戻しの不一致、全体の残り予算に段階の上限が収まらない（計画を作れない＝開始しない）
- 集計時の欠落・重複・順序違い・別runの記録・DONEとの不一致・計画外のfile、STOPしたshard、
  監督のSTOP、DONEのないshard（AI作業環境のtask時間切れで監督ごと止まった場合を含む。
  子processは監督が消えると止まる）
- 監督の停止後に残存processがある（`residual_shards`が空でない）

### 報告

`summary.json`の候補別の件数と時間・容量を#387へ記録する。分岐seed数30はSELECTで候補を選択対象に
残すための最低条件であり、検出力の保証ではない。分岐時の効果・SDは未測定のため、SELECT / CONFIRMの
規模の提案では仮定として扱う。頻度測定の結果で候補を選別しない。
