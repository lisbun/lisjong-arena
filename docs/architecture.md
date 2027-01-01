# Architecture

## Purpose

`lisjong-arena` はHeuristicとLearningを実行・観測・比較する。既存の接続先はlisjongとengine。担当は、過去の実験と再現、seedの記録、外部対局への接続（今後のbotをつなぐために必要な最小の変更を含む）と、残す機能の保守。それ以外の新規開発はしない。今後のAI開発と新しい対局比較はlisjongに集約する（[Project ADR 0014](https://github.com/lisbun/lisjong-project/blob/main/docs/decisions/0014-consolidate-ai-development-in-lisjong.md)、移行は[Project #175](https://github.com/lisbun/lisjong-project/issues/175)）。部品を移すまでは、ここの既存の実装を使う。以下は既存経路の設計を示す。

project-wideなrepository responsibilityとdependency directionは[`lisjong-project`](https://github.com/lisbun/lisjong-project)の[`docs/architecture.md`](https://github.com/lisbun/lisjong-project/blob/main/docs/architecture.md)を正本とする。本書は、その方針を`lisjong-arena`内部の責務・依存方向・promotion boundaryへ具体化するrepository-local architectureの正本である。

現在のIssue / PR / experiment結果はGitHubを正本とし、本書へcurrent statusを重複して持ち込まない。historical migrationの詳細は該当Issue / PRを参照し、本書は現在のtarget architectureを示す。

## Core responsibility split

target architectureではArenaのproduct responsibilityを次の2本柱に置く。

```text
Execution / Observation
    what happened
        |
        v
objective / player-safe evidence
        |
        +------------------------------+
        |                              |
        v                              v
AI owner                         Arena Evaluation
builds the candidate             measures the candidate
```

短く言うと:

```text
lisjong
    = candidateを作る

Arena Execution / Observation
    = candidateを動かし、何が起きたかを残す

Arena Evaluation
    = candidateを再現可能に比較する
```

Arenaにはhistorical / already-locked experiment-local ML implementationが残り得る。これは移行期間のphysical placement / evidence preservationであり、新しいcanonical responsibilityではない。

既存のArena AWS execution surfaceがconcrete training workloadをhostすることもできるが、training semantics / executable entry pointのownerは該当AI側である。hosting locationからsemantic ownershipを推論しない。

## Module placement and shared infrastructure

Arenaは当面**単一repositoryのまま**維持する。Execution / ObservationとEvaluationをcurrent target responsibilityとし、historical / already-locked experiment implementationはpreservation対象として同repository内に残せる。

内部コードは、新規変更のplacement判断では次の4 categoryで考える。

```text
1. Execution / Observation
2. Evaluation
3. Shared Arena Infrastructure
4. Historical / Transitional Experiment
```

`Shared Arena Infrastructure`は独立したproduct responsibilityではない。複数のArena responsibilityまたは無関係な複数experimentで実際に再利用され、かつ特定protocolの意味を持たないlow-level supportだけを置く。

`Historical / Transitional Experiment`はpreservation classificationである。過去のPhase / Stage / Issue packageがretained experiment identity、frozen protocol、dataset / feature / checkpoint contractを表す場合、見た目のdependency graphを整えるためだけに移動・改名しない。

### Placement rules

| Category | New code belongs here when | Representative current families |
| --- | --- | --- |
| Execution / Observation | concrete environmentを実行・観測し、objective evidenceを取得・transportする | local / external runners、RiichiEnv / RiichiLab integration、`game_trace.py`、durable execution records |
| Evaluation | candidate / Policyを再現可能な条件で比較し、seed / rotation / metric / artifactを所有する | `comparison.py`、strength / benchmark evaluation paths、evaluation artifact semantics |
| Historical / Transitional Experiment | existing locked / retained experimentのprotocol・artifact互換性を維持する | `phase*` / `stage*` experiment families、既存learned-policy / HandBelief research packages |
| Shared Arena Infrastructure | responsibility-neutralで、concreteな複数consumerに既に必要なlow-level primitive | `runtime_measurement.py`、`_artifact_io.py`、`_execution_safety.py`、`_parallel_execution.py`のlow-level primitives |

この表はcurrent treeをすべてrename / relocateする指示ではない。物理配置とresponsibilityが歴史的理由で混在している場合は、new codeのownerだけを明確にし、既存packageはboundedな理由なしに動かさない。

### Shared-infrastructure promotion rule

共通化は次をすべて満たす場合のbounded decisionとする。

```text
concrete repeated use
+ stable responsibility-neutral semantics
+ historical protocol identityに依存しない
+ extractionによるbehavior / artifact semanticsの変更がない
```

単に2つのhistorical experimentが同じhelperをimportしているだけではpromotion理由にならない。逆に、process/runtime measurementのようにexperiment identityと無関係な能力が無関係な複数experimentから再利用されている場合は、neutral Arena-owned moduleへ抽出してよい。

generic `utils.py`、generic trainer / dataset / backend framework、dependency-injection layer等を、将来のreuseを推測して先行導入しない。

### Reusable paired-evaluation mechanics vs scientific contract

paired seed-block評価では、reusable Arena mechanicsとpurpose-specific scientific contractを次で分ける。

```text
reusable Arena mechanics (lisjong_arena/paired_evaluation.py)
    transport                 arm artifactのstrict readとbyte-level digest
    deterministic validation  4-rotation seed blockの形式検証
    mechanical aggregation    block mean -> paired delta -> paired summary

purpose-specific experiment package
    hypothesis                何を主張しようとしているのか
    participants              candidate / parent / comparator identity
    population                ordered seed population
    protocol                  protocol ID、Phase構成、games per arm、schema version
    classification            label、rule identity、gate、evidence role
    interpretation            結果をどう科学的に読むか
```

shared primitiveが存在することは、すべてのexperimentが同じstatistical protocolを使うという意味ではない。主単位となるblock数、その母数でnormal-approx intervalを解釈してよいか、どのlabelへ写像するかは各experimentが自分のprotocolとして固定する。mechanicsを共有しても、scientific interpretationは共有しない。

dependency directionは次を維持する。

```text
purpose-specific experiment
    -> neutral paired-evaluation mechanics
    -> existing Arena model / artifact primitives
```

neutral layerはexperiment packageをimportしない。purpose-specific moduleがutility目的で別experimentのpackageへ依存することも避け、mechanicsはneutral moduleから取得する。experiment identityそのものに由来する依存(historical populationの重複確認、過去armの再解析等)はこのruleの対象外であり、A-type dependencyとして維持する。

### Dependency direction for new code

新規または新たにstable/shared化するcodeは、原則として次の方向を守る。

```text
            AI owner
       AI / Learning semantics
          ^              ^
          |              |
Execution / Observation  Evaluation
          ^              ^
          |              |
       Shared Arena Infrastructure
```

- Shared Arena Infrastructureはhistorical Phase / Stage packageへ依存しない。
- Execution / Observationはtraining objective、research hypothesis、AABB / ABBB semantics、strength statisticsへ依存しない。
- core Evaluationは特定experimentのtrainer / checkpoint内部実装へ依存しない。
- feature / dataset / teacher / trainer / model / inferenceの意味は各AI ownerの契約に従う。
- historical / transitional experiment packageはpreservation対象であり、新規shared codeのdependency ownerにはしない。
- **new stable/shared codeはhelper再利用だけを理由にhistorical experiment packageをimportしない。**

historical cross-phase dependencyは、このruleへの違反という理由だけでrewriteしない。exact experiment identityやfrozen compositionを維持するA-type dependencyとしてgrandfatherし、変更には独立したbounded justificationを要求する。

### Cross-phase dependency classification

notable cross-phase importは、変更前に次へ分類する。

```text
A. historical identity / protocol dependency
   -> KEEP / FREEZE

B. responsibility-neutral reusable infrastructure
   -> EXTRACT when bounded and justified

C. stable AI/domain semantics
   -> respective AI owner

D. truly dead / superseded code
   -> separate evidence-backed cleanup only
```

具体的に、Phase 8やStage 3のresearchがPhase 6のfeature / tensor / model / exact protocol semanticsをconsumeする依存はAとして残してよい。これはhistorical research compositionであり、Phase番号をcrossすること自体はdefectではない。

一方、historicalに`phase6_snapshot.training._peak_process_ram_bytes`へ置かれていたpeak-process-RAM measurementは、experiment semanticsを持たず複数の無関係なexperimentから利用されるBである。canonical implementationは`lisjong_arena.runtime_measurement.peak_process_ram_bytes`が所有し、Phase 6の旧private pathはhistorical compatibility wrapperとしてのみ残せる。新規consumerはneutral ownerを利用する。

### Repository split reconsideration

current decisionは次である。

```text
NO repository split now
```

splitは、例えば次のpressureが複数同時に具体化した場合だけ再検討する。

- ExecutionがArena workflow外から独立consume / versioningされる
- Evaluationが独立consumerを持つstable reusable APIになる
- CI / dependency isolationを単一repositoryで合理的に管理できなくなる
- 一責務に明確に独立したdistribution / lifecycle contractが成立する
- historical / transitional packageのpreservation burdenがtarget responsibilityのrelease / dependency lifecycleをmaterially阻害する

Arena内部のExecution / Evaluation分割とAIの開発先を区別する。今後の学習・予測の開発先はlisjong。既存コードは一括移管せず、必要な部分だけを移す。

## Execution / Observation

concrete environmentでlisjongを実行し、objective execution informationを取得する。

主な責務:

- environment-specific integration
- external / local runner / client
- session lifecycle
- matchmaking / queue participation
- repeated / continuous participation
- retry / reconnect / backoff
- execution profile / credential source resolution
- protocol trace acquisition
- raw game record acquisition
- objective execution event acquisition
- environmentへ実際に送信・適用したActionの記録
- external representationからlisjong-owned Policy contractへのprojection
- `InternalAction`から現在のexternal legal Actionへのmapping / revalidation

Execution / Observationは、AABB / ABBB、evaluation seed suite、seat rotation、strength metric、research hypothesis、training loss、statistical comparison等を知らなくても成立できる構造とする。

### Current execution paths

Arenaは複数のconcrete execution pathを持てるが、早期にgeneric backend abstractionへ統合しない。

```text
Arena
  |
  +--> RiichiEnv local execution
  |
  +--> RiichiLab participation
  |
  `--> first-party lisjong-engine execution
```

各pathは共通化可能性を実測してから抽出し、future consumerを推測して`GameBackend`等のgeneric abstractionを先行設計しない。

RiichiLabのthird-party server log acquisitionは、ranked session transportおよびfirst-party corpusとは
独立したpurpose-specific execution / observation contractとする。raw identityは`game_id`、target Botの
参加情報は別recordとし、bounded snapshot/plan、local cache、validation、provenanceまでをArenaが所有する。
player-perspective dataset化、HandBelief / Learned Policy training、再配布はこのcontractに含めない。

operator-owned self Botのpaginated全対局履歴とserver-side MJAI logは、さらに別のfirst-party
acquisition contractとする。Arena Issue #269の
[RiichiLab self-history acquisition](riichilab-self-history.md)はこの形であり、third-party
bounded corpusのfixed target / 250-game hard cap / corpus schema identityをgeneric化せず、
neutralなHTTP / JSON / gzip / MJAI validation primitiveだけを共有する。metadata completenessと
MJAI coverageは独立に報告し、statistical analysis / Policy比較 / opponent enrichmentは
downstream consumerの責務として持たない。

人間の対局の振り返りは、1対局・1席だけを扱う別のcontractとする。Arena Issue #663の
[RiichiLab対局のレビュー記録](riichilab-review.md)は、判断側（player-safe）と答え合わせ
（他家の手牌・局結果）を別区画に持ち、表示側はRiichiEnvなしで読む。

bounded Issueがexact corpus identityへbindしたdataset化を必要とする場合は、acquisition contractを
拡張せず、そのIssue固有のexperiment-local materialization pathとして持つ。Arena Issue #211の
[RiichiLab source pilot](riichilab-source-pilot.md)はその形であり、麻雀rules / state transitionを
Arenaへ再実装せず、current dependencyである`riichienv`のreplay APIをrules authorityとして使う。
exactに再構成できないlegal action semanticsはheuristicで補完せず、reason code付きでfail closedする。
generic external-dataset framework、generic replay engine、project-wide canonical training datasetは
導入しない。

### Same-process inspection and durable local record

standard RiichiEnv `LocalGameRunner`では、objective `GameTrace`、existing
`LocalGameResult`、実際にPolicyへ渡したplayer-safe `PolicyInput`と
`DecisionTrace`をstep単位でcorrelateするsame-process inspectionを提供する。

そのcompleted inspectionをprocess終了後に利用するconcrete consumerには、
Arena-ownedの[durable local game record](durable-local-game-record.md)を使う。
versioned bundleとstrict loaderはraw execution / decision dataをtransportするが、
次の境界は変更しない。

```text
same-process inspection
    -> completed runのin-memory composition

durable local record
    -> standard RiichiEnv completed runのcross-process transport

project-wide canonical GameRecord
    -> introducedしない

training dataset / viewer presentation
    -> downstream consumer-specific
```

durable recordはGameTraceへAI analysisを混ぜず、PolicyInputへoffline / omniscient
truthを合成しない。loaderはPolicy factoryやexecutable objectを復元しない。

schema version 2では、完了した各局のauthoritative round-result factを追加した。
これはexecution時点でbackendが保持していたobjective terminal truthだけを保持する
Arena-ownedなdurable record detailであり、GameTraceやPolicyInputのsemanticsとは
分離する。Arenaは和了点・han・fu・yaku・tenpaiを後から再計算しない。

```text
GameTrace
    -> objective event stream

PolicyInput / DecisionTrace
    -> player-safe decision semantics

round result facts
    -> execution時点のobjective terminal truth
```

### RiichiLab ranked durable raw record

外部RiichiLab rankedでlisjong自身が完走した1半荘は、Arena-ownedの
[durable ranked game record](durable-ranked-game-record.md)として保存できる。
executionとobservationはArena責務であり、この記録もArenaが所有する。

```text
protocol trace
    -> diagnostic / wire-level evidence

durable ranked record
    -> completed one-hanchan research raw source

training dataset
    -> downstream consumer-specific artifact

omniscient game log
    -> 提供しない
```

RiichiEnv local recordとRiichiLab ranked recordはschemaもdomain modelも共有しない。
共通persistence helperが存在することを理由に、2つのexecution pathをproject-wide
canonical `GameRecord`へ統合しない。

```text
durable local game record
    -> standard RiichiEnv completed runのcross-process transport

durable ranked game record
    -> RiichiLab ranked completed hanchanのcross-process transport
```

ranked recordが持つのはserving時点でlisjong自身に見えていたplayer-safe stateだけで
あり、相手の伏せ手・山・未来のツモのground truthは持たない。したがってHandBelief
teacher labelの供給源としては扱わない。credential / Authorization情報はrecordへ
流さない。

### RiichiLab ranked live presentation seam

RiichiLab ranked実行中のplayer-visible decision stateは、外部presentation
consumer(`lisbun/lisjong-play#41`のlive spectator等)へread-onlyで渡せる。
executionとobservationはArena責務であり、このseamもArenaが所有する。

```text
RiichiLab request_action
    -> RiichiLabSeatAdapter
    -> DecisionContext.input (PolicyInput)
        ├─> Policy / action mapping / send-ready response  (authoritative)
        └─> immutable presentation fact
                -> bounded / non-blocking buffer
                -> external presentation consumer (read-only)
```

presentationはplayer-visible Policy decision stateのread-only consumerであり、
ranked execution timingを支配しない。publishはbounded bufferへのO(1) appendだけで
あり、Policy response、`possible_actions` validation、WebSocket send、次request
処理のいずれもconsumerの遅延で遅れない。consumerがdetachしてもranked sessionは
abortしない。

per-decision factはsessionが所有し、terminal fact(completion / failure)はrun
全体の成否が確定して初めて一意に決まるためone-game runnerが所有する。1 runにつき
completionとfailureのどちらか一方だけをdeliveryし、`end_game`受信後のcleanup失敗で
completionをfailureが後から覆すことはない。

presentation factの正本はPolicyへ実際に渡した`PolicyInput`であり、raw transport
payload(raw `request_action` JSON / base64 Observation)をpresentation APIにしない。
credential / Authorization / WebSocket objectはpresentation boundaryを越えない。
このseamはRiichiLab ranked live presentation専用のbounded prerequisiteであり、
project-wide event bus / telemetry frameworkへ拡張しない。

presentationの有無で、Policy response、requests / responses count、ack semantics、
`RankedGameResult`、durable ranked recordのsemantic contentはいずれも変化しない。

## Historical / transitional experiment-local Research / ML

Arena内の既存dataset / trainer / model / checkpoint / diagnostic implementationは、historical experimentまたは既にlockされたin-flight workloadとして維持できる。

この領域は次の目的に限定する。

- historical evidence / protocol identityの保持
- already-locked experimentの再現・完了
- lisjong-native capability再構築時のreference implementation
- invariants / failure modes / provenance requirementsの抽出
- concrete workloadで既存Arena operational surfaceを再利用するためのcompatibility

新しいcanonical Learning capabilityをArenaへ追加する根拠にはしない。

```text
existing Arena implementation
    = historical / reference / transitional

new canonical feature / dataset / teacher / trainer / model / inference
    = lisjong
```

### Purpose-specific before generic

既存実装を汎用ML基盤へ拡張しない。共通機能は具体的なconsumerが必要になった時点で各AI ownerと検討する。

次をArenaのdefault non-goalとする。

- generic trainer abstraction
- generic dataset framework
- canonical model registry
- ecosystem-wide training platform
- automatic production promotion

### Player-safe / privileged boundary

ArenaがLearning consumer向けsource recordを生成する場合、player-safe observationとprivileged truthを分離する。

```text
player-safe observation + legal / applied action
        |
        v
versioned reusable source record
        |
        v
AI owner: materialization / training

omniscient / privileged truth
        |
        v
explicit offline-only evidence
```

reusable source recordのcanonical representationをencode済みfeature tensorにしない。source schemaはArenaがversion管理し、consumerはunknown versionをfail closedで扱う。

### Stable semantics reuse

shanten、ukeire、HandBelief、value / risk、feature / action vocabulary、teacher / label等のcanonical AI / Learning semanticsは各AI ownerの契約を使う。Arena都合で同じ意味契約を別定義しない。

## Evaluation

Execution / Observationまたは各AI ownerが生成したcandidateをconsumerとして利用し、Policy / game performanceを再現可能な条件で比較する。

主な責務:

- matchup / trial planning
- fixed / ordered seed set
- deterministic seat rotation
- Policy / agent assignment
- execution scope
- raw evaluation result
- evaluation metrics
- statistical comparison
- immutable evaluation artifact / provenance
- strict readback / reaggregation
- external benchmark protocol
- external competitor orchestration

Evaluationはcandidateを生成するLearning / research conditionを暗黙に変更しない。結果を見てtraining seed / feature / threshold / datasetを変更した場合は該当AI側のnew candidate / new experimentとして扱う。

portable automationでは、既存ABBB execution / artifact / aggregationを再実装せず、
machine-readable specから1回のlocked orchestrationとしてcompositionする。このlayerは
candidate generation、seed allocation、scheduling、Champion promotionを所有しない。

```text
ABBB primitives
    -> low-level execution / measurement

Automated Strength Evaluation
    -> one locked orchestration run

historical Strength Loop (frozen)
    -> no scheduling or automatic adoption authority
```

```text
NEGATIVE
!=
INVALID
```

を維持し、execution failure / provenance mismatch / corrupt artifactをnegative strength evidenceへ変換しない。

## AI / Learning semantics ownership

[Project #75](https://github.com/lisbun/lisjong-project/issues/75)・ADR 0012・ADR 0014に従い、以下の意味はlisjongが管理する（完了したT1の記録はlisjong-learning）。以降のlisjong固有の型・契約は既存経路を指す。

- `Policy`
- `DecisionContext` / `PolicyInput`
- `InternalAction`
- shanten / ukeire / HandBelief / danger / value / utility semantics
- stable Policy analysis semantics
- model-facing feature representation / action vocabulary
- Learning dataset semantics
- teacher / label generation
- model architecture / training objective / trainer
- model artifact identity
- Learned Policy / learned estimator inference
- Learning objective固有metricのdefinition / semantic threshold

Arenaはこれらをexecution / evaluationのconsumerとして利用する。historical Arena codeが残ることを理由にcanonical contractをArenaへ戻さない。

## Promotion / preservation boundary

historical Arena experimentの成功を、そのまま新しいcanonical Learning contractへ
promotionしない。

```text
historical / bounded Arena experiment
        |
        v
result / retained evidence
        |
        +--> preserve exact historical identity when required
        |
        `--> extract reusable requirement / invariant
                 |
                 v
           AI owner review
                 |
                 v
        canonical Learning contract
```

最低限、次を確認する。

- semanticsが特定experimentを超えてstableか
- multiple consumers / productionで必要か
- Arena execution / evaluation concernかAI / Learning concernか
- historical artifact identityを新contractへ流用せずversion boundaryを明示できるか
- breaking-change / compatibility policyが必要か
- runtime dependency / weights distribution / artifact deliveryを誰が所有するか

```text
historical experiment model
!= canonical production model

historical feature schema
!= canonical lisjong feature contract

historical checkpoint
!= canonical model artifact
```

## Objective execution, research diagnostics, and Policy analysis

「何が起きたか」「研究で何を測ったか」「Policyがなぜ選んだか」を混在させない。

```text
Objective execution
  GameTrace / applied actions / score / protocol events
        -> Arena Execution / Observation

Learning / experiment diagnostic
  metric definition / semantic threshold
        -> respective AI owner

  Arena-executed measurement / provenance
        -> Arena Execution / Evaluation as applicable

Policy-internal analysis semantics
  shanten / ukeire / value / risk / selection reason
        -> respective AI owner
```

Arenaはlisjong-produced `DecisionTrace` / `AnalysisTrace`等をtransport / persistenceしてよいが、payload semanticsを再定義しない。

RiichiLab longitudinal analysisは、この分離に従うpurpose-specificなoffline
diagnosticである。self-history acquisitionとopponent metadata enrichmentはanalysis
本体から分離し、canonical `riichilab_self_history`、strict local MJAI、exact durable
provenance、明示的legacy epoch、optional local opponent cacheだけをconsumeする。
observational historyをcontrolled Policy comparisonやcausal strength evidenceへ
昇格させない。

## Policy contract ownership

external environmentからPolicyへ投影するimplementationはArena側に置けるが、投影先の意味はlisjongが所有する。

```text
external environment
        |
        v
Arena acquisition / materialization
        |
        v
projection into lisjong-owned contract
        |
        v
DecisionContext / PolicyInput
        |
        v
Policy
        |
        v
InternalAction
        |
        v
Arena external Action mapping / revalidation
```

Arenaがenvironment integrationを所有することは、Policy-visible stateを自由に変更できることを意味しない。

## Action validation boundary

validationを2層に分ける。

### lisjong

```text
InternalActionが
AI-side contractとしてsemanticに妥当か
```

### Arena Execution / Observation

```text
InternalActionが
現在のexternal environmentのlegal Actionへ
正しくmapping / revalidationできるか
```

external environment固有のlegality / identity semanticsをlisjong coreへ逆流させない。

## Artifact and provenance boundary

Arenaはresearch / evaluationのevidenceをversioned / immutable / fail-closedに扱う。

原則:

- raw measurement / corpusをsource of truthにする
- derived summaryを再計算可能にする
- semantic inputsからidentityを再導出できるようにする
- unknown schema / protocolを推測でacceptしない
- exact source / runtime provenanceを捏造しない
- machine-local absolute pathをsemantic identityにしない
- secret / credentialをartifactへ入れない
- large generated artifactをGitへ常設commitしない
- result-driven rescue / seed extensionを自動化しない

artifactを持つこととgeneric artifact registryを所有することは別である。

## HandBelief claim boundary

HandBeliefではclaimを分離する。

```text
HandBelief semantics / canonical learned-estimator Learning
    -> lisjong

interactive population execution / provenance
    -> execution owner
    -> Arena-executed populationなら Arena Execution

Policy / game-strength impact
    -> Arena Evaluation
```

prediction quality、decision quality、game performanceを同一claimとして扱わない。

## Learned Policy claim boundary

```text
feature / dataset / teacher / trainer / model / artifact / inference
    -> lisjong

player-safe source execution / population provenance
    -> Arena Execution / Observation when Arena executes it

candidate strength comparison
    -> Arena Evaluation
```

historical Arena experimentのdataset / checkpoint identityはそのまま保持する。positive experimentをproduction promotionと同義にせず、新しいcanonical pathへのbulk migrationも要求しない。

## Ownership matrix

`lisjong-learning` は完了したT1までの履歴に限る。evaluationの行は、部品をlisjongへ移すまでの既存経路を指す。

| Responsibility | Contract owner | Typical physical owner |
| --- | --- | --- |
| Policy / AI strategy | 該当AI owner | lisjong / lisjong-learning |
| `DecisionContext` / `PolicyInput` semantics | lisjong | lisjong |
| `InternalAction` semantics | lisjong | lisjong |
| shanten / ukeire / HandBelief / risk / value semantics | 該当AI owner | lisjong / lisjong-learning |
| model-facing feature / action vocabulary | 該当AI owner | lisjong / lisjong-learning |
| Learning dataset / teacher / label semantics | 該当AI owner | lisjong / lisjong-learning |
| model / training objective / trainer | 該当AI owner | lisjong / lisjong-learning |
| Learned Policy / learned estimator inference | 該当AI owner | lisjong / lisjong-learning |
| game rules / progression | lisjong-engine | lisjong-engine |
| environment integration / runner / client | Arena Execution | lisjong-arena |
| objective trace / raw execution observation | Arena Execution | lisjong-arena |
| reusable player-safe source-record schema | Arena Execution | lisjong-arena |
| Arena-executed population allocation / seed provenance | Arena Execution | lisjong-arena |
| historical / locked experiment implementation | historical contract | lisjong-arena |
| responsibility-neutral low-level helper | Arena Shared Infrastructure | lisjong-arena |
| AABB / ABBB / other comparison protocol | Arena Evaluation | lisjong-arena |
| evaluation metric / artifact / provenance | Arena Evaluation | lisjong-arena |
| external benchmark orchestration | Arena Evaluation | lisjong-arena |
| reusable paired-evaluation mechanics | Arena Evaluation | lisjong-arena |

実行場所と契約の所有を分ける。Arenaがtraining entry pointをhostしても意味は各AI owner、観測schemaはproducer、population来歴は各実行ownerが管理する。

## Dependency direction

project-wide architectureに従い、少なくとも次を維持する。
以下は既存経路。新規Learningの接続ではpublic interface、allowlist、exact binding、合法手・情報境界とprivate情報の保護を維持する。任意importやcredential共有を許さず、公開CIの権限変更は別判断とする。
```text
lisjong-arena -> lisjong
lisjong-arena -> lisjong-engine

lisjong -X-> lisjong-arena
lisjong-engine -X-> lisjong-arena
```

両AIの契約を利用する。既存実装を理由にAI coreからArena package / checkpoint / evaluatorへの逆依存・循環依存を作らない。

cross-repository source artifactはowner / version / provenanceを明示し、artifact経由のhidden reverse dependencyを作らない。

## External ecosystem boundary

external OSS / model / agentはbackend、reference、benchmark、toolingとして利用できる。

ただし:

- external implementation factをlisjong semanticsへ自動昇格しない
- external modelのhidden contractをcanonical feature semanticsにしない
- benchmark competitorをtraining sourceへ黙って転用しない
- license / provenance / usage rightsが必要な用途ではfail closedに確認する
- independent validationでagreementをproof / majority oracleとしない

## Visibility / secret boundary

```text
runtime credential / Authorization
    -X-> trace / record / artifact

privileged hidden truth
    -X-> online Policy input

spectator / omniscient observation
    -X-> Policy decision path
```

observabilityを増やしてもPolicy-visible information boundaryを変更しない。

## Failure semantics

Arenaのexecution / research / evaluationはfailureをsuccessful evidenceへ偽装しない。

例:

- unsupported schema
- incomplete game
- provenance mismatch
- corrupt artifact
- missing required retained input
- non-deterministic reproduction where locked
- privileged-information leakage

これらはnegative model / Policy resultとは別に`INVALID` / failureとして扱う。

## Documentation source of truth

```text
lisjong-project/docs/architecture.md
    project-wide repository responsibility / dependency direction

lisjong-arena/docs/architecture.md
    Arena internal ownership / promotion boundary

lisjong-arena/docs/roadmap.md
    long-term Arena capability development

purpose-specific docs
    exact schema / protocol / experiment contract

docs/automated-strength-evaluation.md
    portable ABBB orchestration contract

GitHub Issues / PRs
    current work / concrete result / adoption decision
```

現在のIssue番号、特定experimentの結果、temporary dependency pin等を本書の恒久architectureへ埋め込まない。
