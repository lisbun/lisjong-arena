# lisjong-arena

lisjong ecosystem向けの、reproducibleなexecution / observation / Policy evaluation arenaです。

> [!IMPORTANT]
> `lisjong-arena` は [lisbun](https://github.com/lisbun) が開発する独立した個人の日本式麻雀AI projectの一部です。他のLisJong / lisjong名称のprojectとは関係ありません。

## 概要

Arenaのtarget responsibilityは次の2つです。

```text
Execution / Observation
    what happened
        |
        v
player-safe / objective evidence
        |
        +------------------------------+
        |                              |
        v                              v
AI owner                          Evaluation
candidate generation             matchup / seeds / rotation
feature / dataset / training     metrics / artifact / provenance
```

担当は、過去の実験と再現、seedの記録、外部対局への接続（今後のbotをつなぐために必要な最小の変更を含む）、進行中のT1と、残す機能の保守です。それ以外の新規開発はしません。今後のAI開発と新しい対局比較はlisjongに集約します（[Project ADR 0014](https://github.com/lisbun/lisjong-project/blob/main/docs/decisions/0014-consolidate-ai-development-in-lisjong.md)、移行は[Project #175](https://github.com/lisbun/lisjong-project/issues/175)）。部品を移すまでは、ここの既存の実装を使います。Arena内の既存Learning実装は、
historical / already-locked experimentのpreservation / referenceとして残せます。

重要な境界は次です。

```text
Arena execution host / historical Learning code
!= canonical Learning ownership
!= production Policy promotion
```

project-wideなrepository responsibility / long-term directionは [`lisjong-project`](https://github.com/lisbun/lisjong-project) を正本とします。

Arena内の文書は次から辿ってください。

- [Documentation map](docs/README.md) — current contractとhistorical experiment recordの区別
- [Architecture](docs/architecture.md) — responsibility / ownership
- [Roadmap](docs/roadmap.md) — 長期的なArena capability
- [Policy strength evaluation policy](docs/policy-strength-evaluation.md) — Policy比較の恒久的な評価規律
- [Cross-repository environment identity](docs/environment-identity.md) — internal VCS pinとinstalled revisionのfail-closed検証

**current work / next actionはGitHub Issues / PRsを正本**とし、READMEへ重複転記しません。

## Responsibility summary

### Execution / observation

Arenaはconcrete environment integrationを所有します。

- local / external runner / client
- session lifecycle、retry / reconnect、continuous participation
- execution profile / credential-source resolution
- protocol trace / raw game record acquisition
- objective applied-event observation
- external representationと`lisjong` Policy contract間のprojection
- external legal Action mapping / revalidation

Execution / observationはresearch hypothesisやPolicy comparison conclusionを所有しません。

### Historical / transitional Learning implementation

Arena内の既存dataset / trainer / model / checkpoint / diagnosticは、historical experimentまたはalready-locked workloadとして保持できます。

学習と推論の意味は該当AI ownerが管理します。新規接続方式は未決です。

```text
AI owner
    feature / dataset / teacher / training / artifact / inference

lisjong-arena
    execution / observation / source record / strength evaluation
```

既存Arena implementationはreferenceとして利用できますが、bulk migrationやhistorical artifact identityの遡及変更は行いません。

### Evaluation

Arenaはreproducibleなcomparison mechanicsを所有します。

- matchup definition
- fixed seeds / deterministic seat rotation
- game / round execution plan
- immutable result artifact / provenance
- strict readback / reaggregation
- diagnostic / strength metrics
- external competitor orchestration

Evaluationはcandidateをconsumerとして扱い、結果を見てcandidate生成条件を暗黙に変更しません。

### Arenaがownerにならないもの

stable AI-side semanticsは該当する場合`lisjong`側に残します。例:

- Policy behavior
- `DecisionContext` / `PolicyInput` / `InternalAction`
- shanten / ukeire / HandBelief / value / risk semantics
- model-facing feature / dataset / teacher / training semantics
- model artifact / Learned Policy / learned estimator inference

麻雀ルールやgame state transitionもArenaへ複製しません。

## Execution paths

### RiichiEnv local execution

Policy-vs-Policy development evaluationではArenaの`LocalGameRunner`とRiichiEnv adapter / `GameTrace`を利用します。

```text
Arena evaluation / experiment
        v
LocalGameRunner
        v
RiichiEnv
        v
lisjong Policy contract
```

正常終了したstandard local gameは、opt-inでArena-ownedの [durable local game record](docs/durable-local-game-record.md) として保存できます。recordはstrict / versioned / cross-process readableで、schema v2ではRiichiEnvからcapture時点で取得できるauthoritative per-round result factも保持します。

これはtraining datasetでもproject-wide canonical `GameRecord`でもありません。

```bash
python -m lisjong_arena.durable_local_game_record_cli record \
  --seed 12345 \
  --game-mode 4p-red-single \
  --policy 0=two-step --policy 1=two-step \
  --policy 2=two-step --policy 3=two-step \
  --output /durable/path/game-12345
```

### RiichiLab

ranked / validation / continuous participation runtime integrationはArenaが所有します。
network run / important smokeの前に、current checkoutのinternal VCS dependency identityを検証します。

```powershell
python -m lisjong_arena.environment_verify --project pyproject.toml
```

```powershell
python -m lisjong_arena.riichilab.ranked --profile lisjong-dev
python -m lisjong_arena.riichilab.validation --profile lisjong-dev
python -m lisjong_arena.riichilab.continuous_ranked --profile lisjong-dev
```

完走したranked 1半荘は、opt-inでArena-ownedの [durable ranked game record](docs/durable-ranked-game-record.md) として保存できます。

```bash
python -m lisjong_arena.riichilab.ranked \
  --profile lisjong-dev \
  --record-dir /durable/path/ranked-records
```

protocol traceとdurable ranked recordは別のものです。

```text
protocol trace         diagnostic / wire-level evidence
durable ranked record  completed one-hanchan research raw source
training dataset       downstream consumer-specific artifact
omniscient game log    提供しない
```

詳細:

- [RiichiLab client runtime contract](docs/riichilab-client.md)
- [RiichiLab protocol bridge](docs/riichilab-protocol-bridge.md)
- [RiichiLab durable ranked game record](docs/durable-ranked-game-record.md)
- [RiichiLab bounded server-log corpus](docs/riichilab-corpus.md)
- [RiichiLab対局のレビュー記録（#663、1席分の全判断）](docs/riichilab-review.md)
- [RiichiLab downstream reconstruction qualification](docs/riichilab-downstream-qualification.md)
- [RiichiLab HB0 adapter（#647、Pilot176の手牌fact・構造待ちcoverage）](docs/riichilab-hb0-feasibility.md)
- [HB0.2 launcher（#647、1つのsystemd serviceによる実行と受理）](docs/hb0-647-launcher.md)
実戦参加、取得・保持、学習、再配布は個別に確認します。[Project #86](https://github.com/lisbun/lisjong-project/issues/86)の新規取得はHOLDです。新条件の実際の切替・対局終了時刻・帰属・取得負荷・再構築互換性を照合し、旧ログや外部weightに拡張しません。実戦は解決後のpin・profile・Policy・公開条件と個別承認を確認してから開始します。
runtime participation、corpus acquisition、downstream ML qualificationは別責務です。technical accessibilityだけからML利用・redistribution permissionを推定しません。

### First-party `lisjong-engine`

Arena-owned bridgeを介してfirst-party `lisjong-engine`上でも`lisjong` Policyを実行できます。engine rule semanticsをArenaへ複製しません。

```text
lisjong-arena
   |---> lisjong Policy
   `---> lisjong-engine execution
```

## Policy evaluation

ArenaはAABB / ABBB comparisonを、explicitなseed / seat rotation / Policy lifecycle / artifact identity / provenanceで実行します。

以下は単局の開発比較例です。新規対局・seed利用の許可ではありません。重要な棋力判断は[用途別の評価方針](docs/policy-strength-evaluation.md)と個別計画に従います。

```powershell
python -m lisjong_arena.single_round_compare `
  --candidate hand-value-aware `
  --baseline two-step `
  --seeds 0:99 `
  --workers 4 `
  --progress
```

installed environmentからimport可能なfirst-party research Policyはexplicit import referenceでも指定できます。

```powershell
python -m lisjong_arena.single_round_compare `
  --candidate lisjong.policies.some_new_policy:SomeNewPolicy `
  --candidate-id some-new-policy-experiment `
  --baseline mechanism-riichi-defense `
  --seeds 0:99
```

既存のexplicit referenceは許可された `lisjong.*` に限定します。任意importや新規Learningへの接続を許可しません。カタログ登録は採用やdefault変更を意味しません。

`mechanism-riichi-defense` はABBB単局比較の基準例、`yakuhai-call` は歴史的比較相手です。#423の候補 `placement-aware-speed-call-kobalab-0004-belief-paijia` と実行記録は当時の契約に従います。

初期Stableはplacement-aware-speed-callとexact L2a M1+R1、Heuristic DevelopmentはRR、Learning Developmentは未指定です。[採用根拠](https://github.com/lisbun/lisjong/blob/main/docs/policy-status.md)と実際のpin・wheel・participantを照合し、同名mainや稼働版との同一性を仮定しません。

[Automated Strength Evaluation](docs/automated-strength-evaluation.md)は単一の固定runを構成します。Overall指定は廃止、無人loopは凍結しています。

Mortal等のexternal competitorもArena evaluationがorchestrateできますが、そのmodel / protocol semanticsをstable `lisjong` Policy contractへ取り込みません。

## Research documentation lifecycle

Arenaにはnegative / inconclusive / superseded resultも含むexperiment-specific文書が多数あります。これらはevidenceとして保持しますが、**すべてがcurrent-status文書ではありません**。

[docs/README.md](docs/README.md) で次を区別します。

```text
current reusable contract
historical bounded experiment record
operator documentation
```

古いexperiment文書の元の`Status`や`Next step`から現在のpriorityを推測しないでください。current research choiceはactive GitHub Issueを正本とします。

## Artifact discipline

Arena artifactはpurpose-specific / versionedで、必要なprotocolではimmutable / fail-closedに扱います。

原則:

- raw measurement / corpusをsource of truthとする
- derived summaryは再計算可能にする
- unknown schema / protocolを推測してcompatible扱いしない
- unresolved provenanceをresolvedとして報告しない
- result exposure後にseed / threshold / rescue runを暗黙追加しない
- large generated artifactをrepositoryへ常設commitしない
- secret / credential / machine-local identityをresearch artifactへ入れない

artifactを保存できることとgeneric artifact registry / cloud platformを持つことは別です。

## 開発環境

通常版CPython 3.14を初期基準とします。free-threaded 3.14tは依存libraryを含む互換性を個別検証するまで対象外です。

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Windows PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m lisjong_arena.environment_verify --project pyproject.toml
```

ML experimentでは各experiment documentationが指定するextra / exact provenance requirementを優先します。formal / locked experimentではeditable local installを拒否する場合があります。

### 品質確認

```text
python -m ruff format --check .
python -m ruff check .
python -m unittest discover -s tests -v
```

文書のみの変更では最低限 `git diff --check` を確認します。

repository-specificなdevelopment / review guidanceは`AGENTS.md`と [Claude Code workflow](docs/claude-code-workflow.md) を参照してください。

## Documentation rule of thumb

```text
current implementation / reusable contract
    -> README / architecture / purpose-specific current doc

current work / next action
    -> GitHub Issue / PR

bounded experiment protocol + result
    -> experiment record + Issue / artifact

project-wide ownership / roadmap
    -> lisjong-project
```

READMEを入口に留め、chronological research ledger化させないことを基本方針とします。

## License

[MIT License](LICENSE)
