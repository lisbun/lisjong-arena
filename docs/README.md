# Documentation map

`lisjong-arena/docs` には、**現在のcontract / operator向け文書**と、**過去のbounded experiment記録**が共存する。両者は意図的にライフサイクルが異なる。

repository READMEは入口に留め、本ページで「いま正本として読む文書」と「historical evidenceとして読む文書」を分ける。

## 1. Current repository contracts

以下は現在のArena責務・再利用可能なcontractを表し、実装変更に合わせて同期する。

| Document | Role |
| --- | --- |
| [Architecture](architecture.md) | Arena responsibility / ownership / promotion boundary |
| [Roadmap](roadmap.md) | 長期的なArena capability。current Issue trackerではない |
| [Policy strength evaluation policy](policy-strength-evaluation.md) | Policy比較の恒久的な評価規律 / measurement source-of-truth |
| [Learned Policy input schema](learned-policy-input-schema.md) | current experiment-local player-safe input / tensor contract |
| [Offense Foundation O0 prerequisites](offense-foundation.md) | #331 P0/P1 qualification and canonical corpus generator; #332 execution handoff |
| [AWS Offense Foundation execution](aws-offense-foundation-332.md) | #332 two-phase single-instance parallel AWS launcher, retention, gate, and reattachment contract |
| [AWS operational calibration / launch admission](aws-operational-calibration.md) | #340 bounded calibration execution, calibration evidence, matching/freshness policy, runtime and cost prediction, and the phase 0 / Phase 1 / Phase 2 Go/No-Go gates |
| [Durable local game record](durable-local-game-record.md) | RiichiEnv local record schema / writer / loader / integrity / limitation |
| [Durable ranked game record](durable-ranked-game-record.md) | RiichiLab ranked completed-hanchan raw record schema / loader / integrity / limitation |
| [Automated Strength Evaluation](automated-strength-evaluation.md) | machine-readable locked evaluation orchestration contract |
| [Claude Code workflow](claude-code-workflow.md) | repository development workflow |
| [評価artifactのbinding確認表](evaluation-artifact-binding-checklist.md) | 評価artifactのwrite / read / join / verify / lock経路を変えるPRのnegative fixture確認表（project#137 C1） |
| [Testing policy](testing.md) | current test placement, CI coverage, and consolidation gate |
| [Rust-only consumer compatibility](rust-only-consumer-compatibility.md) | D3: 保存物の読取・再集計と旧Policy再実行の境界、Rust-only移行の順序 |

PolicyInputなどの契約と、今後の学習・推論の意味はlisjongが所有する。完了したT1の記録はlisjong-learningに残す。Arenaの担当は、過去の実験と再現、seedの記録、外部対局への接続（今後のbotをつなぐために必要な最小の変更を含む）と、残す機能の保守。それ以外の新規開発はしない。今後のAI開発と新しい対局比較はlisjongに集約する（[Project ADR 0014](https://github.com/lisbun/lisjong-project/blob/main/docs/decisions/0014-consolidate-ai-development-in-lisjong.md)、移行は[Project #175](https://github.com/lisbun/lisjong-project/issues/175)）。部品を移すまでは、ここの既存の実装を使う。

## 2. Current execution / acquisition operator docs

### RiichiLab runtime

- [RiichiLab client runtime contract](riichilab-client.md)
- [RiichiLab development profile](riichilab-dev-profile.md)
- [RiichiLab protocol bridge](riichilab-protocol-bridge.md)
- [RiichiLab durable ranked game record](durable-ranked-game-record.md)
- [AWS execution observability](aws-execution-observability.md)
- [AWS operational calibration / launch admission](aws-operational-calibration.md)

### RiichiLab research corpus

- [RiichiLab self-history acquisition](riichilab-self-history.md)
- [RiichiLab対局のレビュー記録（#663、1席分の全判断）](riichilab-review.md)
- [RiichiLab longitudinal diagnostic](riichilab-longitudinal.md)
- [RiichiLab bounded server-log corpus](riichilab-corpus.md)
- [RiichiLab downstream reconstruction qualification](riichilab-downstream-qualification.md)
- [RiichiLab HB0 adapter（#647、Pilot176の手牌fact・構造待ちcoverage）](riichilab-hb0-feasibility.md)
- [HB0.2 launcher（#647、1つのsystemd serviceによる実行と受理）](hb0-647-launcher.md)
- [RiichiLab source pilot](riichilab-source-pilot.md)
### 外部の教師bot

- [教師候補 Miai B との対局：接続・隔離・記録・判定](miai-teacher-connection.md) — Issue #654（親lisjong-project#155 T1 段階A）。仕組みと偽botの試験まで。本物の取得・実行・対局は未承認
- [段階C：合法手が違ってよい場面の表](miai-stage-c-rules.md) — Issue #654（親lisjong-project#155 T1 段階C）。合成した局面だけで確かめたルール差と、照合で例外を認める条件

### 評価契約と実施記録

以下の実行票・計画の「次の手順」は当時の契約。完了・中止・新規実行の可否は各Issueの現行判断に従う。

- [#625 実行票](points-pilot-625.md)は戦略上中止（NOT-RUN）。[Project #134](https://github.com/lisbun/lisjong-project/issues/134)の調査は完了。補正効果・採算は未測定。
- [旧loopのseed設計](strength-loop-seeds.md)・[guard](strength-loop-guard.md)は凍結済みの参考資料。運用の準備・予約を開始しない。
- [lisjong #285のformal test](hand-belief-formal-test-285.md)は実装済み・未実行のまま、[2027-01-01に終了](https://github.com/lisbun/lisjong/issues/285)。手順は記録として残し、実行しない。
### Bounded evaluation contracts pending execution

- [Progression development evaluation](progression-development-evaluation.md) — Issue #252のfeasibility gate + paired passive-x3 development screen（real executionはmerge後のoperator作業）
- [旧Overall AABB v1](overall-champion-aabb-half.md) — [#583 / #588](https://github.com/lisbun/lisjong-arena/issues/588#issuecomment-6886499017) 完了。400半荘の直接証拠は保存、指定制度は廃止。
- [#423 最新候補対ChampionのRust実行入口](heuristic-candidate-423.md) — event固有のallocation・wheel/revision lock・親/worker証跡と操作手順
- [AABB半荘比較の局単位診断（#432）](aabb-kyoku-diagnostic-432.md) — #423の400半荘を決定的に再生し、局単位の客観的結果と差の内訳を記述分析する診断ツール（正式評価・判定は変更しない）
- [旧Heuristic AABB v1](heuristic-candidate-aabb-half.md) — #375の実施済み採用根拠。旧protocolのまま保存。
- [Heuristic engine AABB v1](heuristic-candidate-engine-aabb-half.md) — 実装・限定校正済み。新規正式eventは[Project #83](https://github.com/lisbun/lisjong-project/issues/83)の条件を個別確認。
- [L0.3 outcome-Q paired-strength protocol v1](l03-paired-strength-385.md) — Issue #385（parent lisjong-project#79 Step F）のoutcome-Q vs canonical-first paired focal-seat評価のpre-execution lock（Step G実行はlock後のoperator作業）
- [Pure-offense benchmark v1](pure-offense-benchmark.md) — Issue #389のfocal vs passive tsumogiri x3 offense benchmark（局収支・形式聴牌速度・和了速度のdescriptive profile + paired comparison。calibration実行はmerge後のoperator作業）
- [Rust向聴数backend：AWS workerへのopt-in導入と検証](rust-shanten-backend-400.md) — Issue #400（親lisjong#216）のwheel導入・fail-closed・worker検査・同値性/性能測定とAWS実行計画
- [Champion 2botのR5 Rust版でのAWS試運転](aws-riichilab-rust-434.md) — 30分試運転、wheel転送・権限、停止・回収、時間評価の限界
- [lisjong pinとwheelの記録](lisjong-native-wheel-current.md) — 実際の実行revision・pin・wheel・gateを再照合する。
- [同点数牌paijia候補の開発比較: 実行前計画](paijia-tie-screen-520.md) — Issue #520（親lisjong-project#84、候補lisjong#330）。B自己対局8半荘での変更頻度gateと、通過時だけの32 seeds × 6配置の開発screen（DEVELOPMENT、実行は別承認）
- [凍結paijia候補の混成相手focal比較: 実行前計画](focal-mixed-recheck-522.md) — Issue #522（親lisjong-project#84、候補lisjong#330、前段#520）。新規32 seeds × 4 rotation × A/Bの256半荘を固定相手3者と1回だけ比べる開発再確認（DEVELOPMENT、実行は別承認）
- [単独副露者genbutsu候補のshadow変更頻度・時間gate: 実行前計画](single-open-genbutsu-activation-524.md) — Issue #524（親lisjong-project#84、候補lisjong#343）。B自己対局8半荘で、Aを通常・trace実行の両方でshadow採点する変更頻度gate（DEVELOPMENT、実行は別承認。192半荘screenは後続Issue）
- [call-value-shadow-v1：鳴き直後の採用閾値割れshadow](call-value-shadow-534.md) — Issue #534（設計#533、解析API lisjong#350）。Champion×4の固定24 seedsで、主対象speed callの直後打牌が採用閾値を割る頻度と速度損失を測る観測・plan・固定判定・strict verify（DEVELOPMENT、実行は後続の実行Issue）
- [riichi-dama-branch-v1：リーチ / ダマの分岐比較](riichi-dama-branch-539.md) — Issue #540（設計#539、特徴API・wrapper lisjong#352）。Champion×4の固定24 seedsで、最初のリーチを同じ宣言牌のダマへ替えて半荘の先頭から再実行し、分岐席の局収支の差を部分集合S1 / S3で見る分岐実行・plan・固定判定・strict verify・時間見積もりgate（DEVELOPMENT、実行は後続の実行Issue）
- [riichi-first-dama-branch-v1：R1 pilot](riichi-first-dama-branch-544.md) — Issue #544（設計lisjong#356、wrapper lisjong#357）。最初のリーチだけを同じ宣言牌のダマへ替え、以後はChampionへ戻すD armで、対の分散・生成時間・データ品質を測るpilotのplan・観測・strict verify・収集費用の一次判定（DEVELOPMENT、実行はIssue #546）
- [riichi-first-dama-source-v1：R1学習のTRAIN / TEST source](riichi-first-dama-source-548.md) — Issue #548（consumer lisjong#360）。22-seedブロック×4のTRAIN / TEST生成、TESTの凍結artifact束縛、累積12時間と各session 4時間の開始条件（DEVELOPMENT、実行はIssue #550）
- [pon-first-pass-branch-v1：P1 pilot](pon-first-pass-branch-553.md) — Issue #553（設計lisjong#362、wrapper lisjong#363）。門前の最初のPonだけPassへ替え、以後はChampionへ戻すD armで、成立 / ロン取消の分母つき記録・対の分散・1 seedの費用・データ品質を測り、本学習の配分（将来のTEST分岐見込み500以上）を判定するplan・観測・strict verify（DEVELOPMENT、実行は後続の実行Issue）
- [pon-first-pass-source-v1：P1学習のTRAIN / TEST source](pon-first-pass-source-556.md) — Issue #556（設計lisjong#365、consumer lisjong#366）。40-seedブロック×3のTRAIN / TEST生成、TESTの凍結artifact束縛、ブロック3時間・session 4時間と累積14時間の開始条件（seed数は縮めない）、Δの統計を持たないsummary（DEVELOPMENT、実行は後続の実行Issue）
- [L2a合成Policyの動作確認](l2a-runtime-smoke-507.md) — Issue #507（親lisjong#318）。凍結したL2a 1席 + C0 3席の16半荘で、完走・全判断の合法・推論時間・RSSを記録する（強さの比較はしない）
- [RRの開発比較](engine-aabb-evaluation.md#14-リーチ下1向聴の押し引き候補の半荘開発比較591) — [#591](https://github.com/lisbun/lisjong-arena/issues/591#issuecomment-6898904723) は500 blocks、INCONCLUSIVE-DEVELOPMENT。RRは開発版。
- [#387候補の6候補同時shadow（発動頻度測定）](all-last-placement-shadow.md) — lisjong #387。RRの基準runの上で6候補を同時に評価し、ゲート到達・規則発動・実際の行動変更と最初の分岐を候補ごとに数える。shadowあり / なしの客観記録の一致検査と、既使用development seedでの測定計画（未承認）
- [既存Learning engine AABB](learning-candidate-engine-aabb.md) — 旧Arm Y対L2a。#573 STOP / INVALID、[#582](https://github.com/lisbun/lisjong-arena/issues/582#issuecomment-6721820386) 600/600 VALID、L2aがLearning Stable。
- [新規Learning discard-v1の半荘実行と開発比較](learning-discard-development.md) — Issue #630（lisjong-learning #1）。clean checkoutのexact commit・公開interface `adapters.host`・worker / モデルのSHA-256を束縛し、AABB 6配置で局単位record・Learningの判断内訳を保存する（DEVELOPMENT、強さの結果ではない。実行は別承認）
- [新規Learning one-player-v1の簡易局と開発比較](learning-one-player-development.md) — Issue #637（lisjong-learning #22）。固定commit・公開interface `adapters.host_one_player`・worker / C0・C2モデルのSHA-256を束縛し、東家だけが判断する簡易局で同一配牌のLearningの固定3方策C2・C0・Eを比較する。局単位record・Learning analysisを分離保存（DEVELOPMENT、強さの結果ではない。実行・seed予約は別承認）
- [Learning S3の一人麻雀による門前手組みの比較](learning-one-player-v2.md) — Issue #642（lisjong-learning #29）。#637の簡易局を変えずに、M2・M0・E・HSを同一配牌の10,000開始で比べ、M2−M0とM2−HSを両側97.5%区間で判定する（DEVELOPMENT、四人麻雀の強さの結果ではない。seed予約は個別承認）
- [通常ツモ補正の射影・join・κ・置換不変性fixture](draw-correction.md) — Issue #598（設計lisjong#390、API lisjong#391、capture #596）。learning engine AABBの順位差だけを対象に、`pre_draw`の射影・半荘結果とのjoin・D / Xのcontrast・κの推定とwrite-once凍結・split検査・補正の分析（r・paired block bootstrap）と、pのgateである未公開牌の置換不変性fixture（実装のみ。pilotは別承認）
- [#245 待ち確率推定器の正式test](riichi-wait-formal-245.md) — Issue #447（owner lisjong#245）の予約済み新規seed 932000..932099の生成・`select`・`test`をAWS 1台で実行する経路（actual runはmerge後のoperator作業）
- [聴牌PUSH/FOLDの対比較source producerとpilot](tenpai-push-fold-source-476.md) — Issue #476（owner lisjong#254）。lisjong#288のwire契約どおりに押す／降りるの局の結果を対で記録する経路と、16半荘pilotの固定値（pilotの実行はmerge後のoperator作業）
- [聴牌PUSH/FOLDの対比較source 本生成](tenpai-push-fold-source-475.md) — Issue #475。400半荘（train 200 / valid 200）の固定値と、AWS 1台で生成する経路（actual runはmerge後のoperator作業）
- [Stage A0 non-riichi Tenpai label path feasibility](stage-a0-tenpai-label-feasibility.md) — Issue #258のlabel path / corpus qualification（retained corpusに対する実測はmerge後のoperator作業）

これらはconcreteなexecution / acquisition surfaceのcontractを記録する。**現在どの研究を優先するか**はactive GitHub Issueを正本とし、reusable contract自体が変わらない限りoperator文書へcurrent priorityを転記しない。

## 3. Historical bounded research evidence

`docs/` 内にはexperiment-specificな記録が多数ある。negative / inconclusive / supersededな結果も再利用価値があるため削除しないが、元文書の `Status`、candidate choice、threshold、`Next step` を**現在のproject priorityとして読まない**。

代表的なLearned Policy record:

- `learned-policy-stage2.md`
- `learned-policy-stage3.md`
- `learned-policy-stage4a.md`
- `learned-policy-offline-q.md`
- `learned-policy-offline-q-diagnosis.md`
- `learned-policy-data-sufficiency-preflight.md`
- `learned-policy-p1-gate-a.md`
- `learned-policy-p1-gate-b.md`
- `learned-policy-p1-shanten-guard.md`
- `learned-policy-p1-guarded-higher-fidelity.md`
- `learned-policy-p1-guarded-higher-fidelity-successor.md`
- `learned-policy-p6-higher-fidelity.md`
- `learned-policy-finite-horizon-curriculum.md`

代表的なHandBelief record:

- `phase10-scale-learning-curve.md`
- `epoch-budget-adequacy.md`
- `optimization-budget-saturation.md`
- `phase11-public-riichi-wait-readout.md`

[September 2026 test-suite audit](test-suite-audit.md) は Issue #236 第1段階の revision 固定 inventory、historical invariant、runtime 記録である。今後の testing policy は上記の `testing.md` を正本とする。

`extended-combined-evaluation.md`、`yakuhai-call-evaluation.md` 等のPolicy-specific comparison reportも、active Issueがcurrent statusへ昇格させない限りhistorical evidenceとして扱う。

### Reading rule

```text
historical experiment document
    = その実験で何をlockし、何を測り、何を結論したか

active GitHub Issue
    = いま何を進めているか

current reusable contract document
    = 現在どのcode / operator behaviorがsupportedか
```

roadmapが進むたびにhistorical experiment documentを書き換えない。元runについて事実として正しいならそのまま保持し、active parent Issueまたはcurrent contract documentを更新する。

## 4. Current project statusは重複管理しない

Learned Policy / HandBeliefのcurrent workはGitHub Issues / PRsを正本とする。これらはdurable documentationより速く変わるため、docsを第二のproject trackerにしない。

project-wide architectureとcurrent research axisは [`lisjong-project`](https://github.com/lisbun/lisjong-project) で調整する。

## 5. 新しい文書を追加する基準

次のいずれかを満たす場合にdurable documentを追加する。

- reusableなoperator / artifact contractを定義する
- bounded experimentのexact protocol / resultをIssue close後も参照可能にする必要がある
- 複数変更で使うArena-local architecture boundaryを定義する

次だけならIssue / PR commentを優先する。

- current priority
- 一時的なnext step
- one-off implementation checklist
- active Issueですでに表現されているstatus

この分離により、historical evidenceを失わずにREADME / architectureがchronological research diary化するのを防ぐ。
