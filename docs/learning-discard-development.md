# 新規Learning discard-v1の半荘実行と開発比較（#630）

Issue [#630](https://github.com/lisbun/lisjong-arena/issues/630)（Learning側
[lisjong-learning #1](https://github.com/lisbun/lisjong-learning/issues/1)）。lisjong-learningの
discard-v1（Rust worker + 親Heuristic）を、lisjong-engine上でAABBの6配置の半荘として走らせ、
局単位の客観的結果とLearning側の判断の内訳を保存する実行入口である。

**DEVELOPMENTの実施記録。** 合成モデルのR0に続き、[初回学習](https://github.com/lisbun/lisjong-learning/issues/1#issuecomment-7663333518)のモデルでD18を完走した（§7）。
3ブロックの記述値から棋力の優劣は判定しない。追加実行・新規取得・課金は別途承認が必要。
既存の[Learning engine AABB](learning-candidate-engine-aabb.md)（L2a専用protocol）・Heuristic engine
AABBのprotocol・lock・schema・過去結果は変更しない。

## 1. 接続方式（Arena ↔ lisjong-learning）

Arenaの依存定義（`pyproject.toml`）は変えない。Learningはpackageとしてinstallせず、
operatorが指定したclean checkoutをexact commitで束縛し、公開interfaceの1 moduleだけを読む。

| 項目 | 束縛・検査 |
| --- | --- |
| checkout | `git rev-parse --show-toplevel` がroot、`HEAD` == 指定commit（40-hex）、`git status --porcelain --untracked-files=all` が空 |
| `adapters/` | HEADのtreeで通常fileだけ（symlink・submodule・`__init__.py` なし）。disk上の全fileを読み、gitのblob idがHEADと一致し、余分なfile（`__pycache__` 等）がないことをArenaが直接確かめる（gitのstatus・filter・index flagに頼らない）。Learningの試験は `python -B` で実行しておく |
| git | 呼び出し側の `GIT_*` 環境変数を外し、`core.fsmonitor=false`・`core.untrackedCache=false` で実行する |
| interface | `adapters.host` だけをimportする（`adapters` は名前空間package。Arenaが`ModuleSpec`でroot直下の`adapters/`に固定し、他所の同名package・残った`adapters.*`があれば拒否）。bytecodeを書かず外部のpycache prefixも使わず、読み込んだ`adapters.*`がすべて`adapters/<name>.py`のsourceから来たことを確かめる。`INTERFACE_VERSION == "lisjong-learning-host-v1"`、`SUMMARY_SCHEMA == "lisjong-learning-discard-decision-summary-v1"` |
| worker | Rust worker binaryのSHA-256 |
| model | モデルbytesのSHA-256（形式・版の検査はLearning側の`WorkerPolicy`が行う） |
| identity | `{adapters_tree, commit, interface, model_sha256, parent_policy, worker_sha256}`。`adapters_tree` は `git rev-parse HEAD:adapters` |

identityは計画作成時と、spawn workerの各半荘の開始時・終了時に同じ関数で作り直し、完全一致を要求する
（実行中のcheckout・worker・モデルの差し替えはSTOP。半荘中に差し替えて終了前に戻した場合は検出しない。
実行環境はoperatorが管理する）。任意のmodule・path・factory・callableは
受け付けず、credentialは扱わない。

Learning側の公開interface（`adapters/host.py`、Learning側が所有）:

| 名前 | 意味 |
| --- | --- |
| `WorkerPolicy(parent, model, model_sha256, command, *, timeout, compare_parent)` | context manager。Rust workerを起動し、打牌判断をworkerへ、それ以外を親Policyへ回す。抜けるときworkerの正常終了を確かめ、例外時はkillして回収する。`usage` はclose後のCPU秒・peak RSS |
| `DecisionSummary` | trace sink。判断数、モデル経由の判断数、親との比較数・不一致数、routeごとの件数を数え、`document()` で返す |
| `WorkerError` | workerの異常（timeout・応答不正・異常終了） |

`compare_parent=True` のとき、モデル経由の判断でも親Policyを同じ判断へ1回呼び、その行動を
analysisへ記録する（行動は変えない）。親は全判断でちょうど1回呼ばれる。

## 2. 実行

| 項目 | 値 |
| --- | --- |
| engine・rules | Heuristic engine AABBと同じ（`locked_rules()`、rules digest `RULES_DIGEST`） |
| 配置 | seedごとにplacement 0..5 = AABB、ABAB、ABBA、BAAB、BABA、BBAA |
| A | Learning `WorkerPolicy`（親 `placement-aware-speed-call`、`compare_parent=True`）。policy identityは `lisjong-learning-discard-v1.<model SHA-256>` |
| B | `placement-aware-speed-call`（`policy_catalog`） |
| 生成 | Policy・Rust workerは半荘ごと・席ごとに新しく作る。半荘の終わりにworkerの正常終了を確かめる |
| executor | 既存の`run_tasks`（spawn worker 1つ、半荘ごとのtimeout、環境の完全一致、全体のwall上限） |
| 環境 | `local_environment_document`（#591と同じ。pinしたlisjong sourceからbuildしたwheelを許し、SHA-256をplanが束縛。installed nativeとのbyte一致と`SOURCE_REVISION`とpinの一致は要求）+ Learningのidentity |

次のどれか1つでも起きたら全体を止め、何も公開しない（stagingから1回のrenameで公開する）:
半荘の失敗・timeout、全体のwall上限、環境・Learning identityの不一致、違法行動、workerの異常終了、
局recordの不整合、Learning summaryの形・件数の不一致。失敗した半荘の除外・再実行・入替はしない。

seedは既使用の開発seed（#472、registry外の472000〜472006）から1〜3個だけを受け付け、Seed Registryの
どのallocationとも重ならないことを実行前に確かめる。台帳は変更しない。正式評価用の未使用seedは使えない。

## 3. 出力（新しいdirectory、write-once）

| file | 内容 |
| --- | --- |
| `plan.json` | Learningのsource・identity、Arena revision（clean HEAD）、環境とdigest、seed、上限、participant |
| `raw/` | 局単位record（engine AABBの第1層・第2層。bindingsはplanのdigest） |
| `analysis.json` | A席ごとのLearning decision summary（Learning側の値をそのまま保存し、Arenaは形と件数だけを検査する） |
| `summary.json` | 件数、seed blockごとの最終点、最終点の差、局指標、Learningの合計と率 |
| `observations.json` | 半荘のwall・peak RSS、席ごとの判断時間、Rust workerのCPU秒・peak RSS（verifyは再導出しない。workerのpeak RSSはexec前のfork元の像を含む上限値） |

`summary.json`:

- `final_points_difference`: seed blockごとの `(S_A − S_B) / 120`（1 seat-resultあたりの最終点の差、正 = A有利）と平均
- `secondary_metrics`: 役割別の和了率・放銃率・平均和了打点・平均放銃失点など（`summarize_secondary_metrics`、#439の局単位記録）
- `learning`: 判断数、モデル経由の判断数と率（`model_application_rate`）、親との不一致数と率（`parent_disagreement_rate`）、route別件数。
  Arenaが検査するのは、判断数 = 局recordのPolicy呼び出し数（Arena側の照合）と、Learningの`host.py`が
  v1契約として示す関係（routeの合計 = 判断数、不一致 ≤ 比較数 = モデル経由数）だけ
- `analysis_digest`・`raw_manifest_sha256`・`plan_digest`・`summary_digest`

Policy内部の推定（モデルの出力・特徴量など）は局recordへ入れない。Learningのsummaryは別file
（`analysis.json`）に置き、Arenaは意味を再計算しない。

## 4. 実行方法

前提: Arena・Learningともclean checkout。Learningのworkerは
`cargo build --release --locked`、wheelは[現行のpin・wheel](lisjong-native-wheel-current.md)の
pinからbuildし、新規venvへ導入する。pathはすべて絶対path。

```bash
python -m lisjong_arena.learning_discard_development plan \
  --learning-root /abs/lisjong-learning --learning-commit <40-hex> \
  --worker /abs/lisjong-learning/target/release/lisjong-learning --model /abs/model.txt \
  --seed 472000 --wheel /abs/lisjong_native-….whl \
  --timeout-seconds 300 --wall-seconds 1800 --score-timeout-seconds 5.0 > plan-preview.json
python -m lisjong_arena.learning_discard_development run \
  --learning-root /abs/lisjong-learning --learning-commit <40-hex> \
  --worker /abs/lisjong-learning/target/release/lisjong-learning --model /abs/model.txt \
  --seed 472000 --wheel /abs/lisjong_native-….whl \
  --timeout-seconds 300 --wall-seconds 1800 --score-timeout-seconds 5.0 \
  --output /abs/out/r0
python -m lisjong_arena.learning_discard_development verify --output /abs/out/r0
```

`plan` は対局せず、seed規則・Arena clean HEAD・環境とLearningの束縛を確かめてplanを標準出力へ出す
（何も書かない）。実行前にその `plan_digest` をIssueへ記録し、`run` が同じ入力から作る `plan.json` の
`plan_digest` と一致することを確かめる。

失敗時（record・保存物の検査失敗を含む）は `STOP: <理由>` を出してexit 2。半荘のtimeoutではspawn workerが
止められ、Rust workerは入力の終了で終わる。外側の上限は `timeout -s INT <秒>`（またはsystemd-runの
`RuntimeMaxSec`）で `--wall-seconds` より長く置く。

### ローカル環境の構築（Linux / WSL2）

R0（#630）はAI作業環境のLinux container（x86_64、uv CPython 3.14.6、rustc 1.97.0、git 2.43.0）で、
次の手順で構築した。D18はWSL2（Ubuntu 24.04、CPython 3.14.7）で完走した（WSL2 / uv CPython 3.14.7でのnative wheel導入の記録は
[現行のpin・wheel](lisjong-native-wheel-current.md)）。`<pin>`はArenaの`pyproject.toml`が固定する
lisjong revision（Arena `96f8663`では`c0bf758d30696296839d67bad9ad4b95b4385651`）。

- **置き場所**: Arena・Learningのcheckout、venv、wheel、モデル、出力はWSLのLinux filesystem（`~/`以下など）に
  置き、`/mnt/c`等のWindows側driveを使わない。Windows側でcloneしたcheckoutは改行変換（`core.autocrlf`）等で
  fileのbyteがcommitと変わり得て、Learningの束縛（`adapters/`のblob一致）で拒否される。pathはすべて絶対path。
  出力はどちらのcheckoutの外にも置く。
- **必要なもの**: git、C compiler / linker（Ubuntuでは`build-essential`）、uv、Rust stable（rustup。Learningは
  Edition 2024で`rust-toolchain.toml`がstableを指定。native wheelのbuildにも使う）、coreutilsの`timeout`。
  依存の導入とwheelのbuildはGitHub（pinしたVCS依存）とPyPI（build用のmaturinを含む）への接続を使う。

```bash
uv python install 3.14
uv venv --seed -p 3.14 /abs/venv          # --seedでpipを入れる（以下の手順はpipを使う）
cd /abs/lisjong-arena && /abs/venv/bin/python -m pip install -e ".[dev]"
LISJONG_NATIVE_SOURCE_REVISION=<pin> /abs/venv/bin/python -m pip wheel --no-deps \
  --wheel-dir /abs/wheelhouse "git+https://github.com/lisbun/lisjong.git@<pin>#subdirectory=native"
/abs/venv/bin/python -m pip install --only-binary=:all: --no-index --no-deps --force-reinstall \
  /abs/wheelhouse/lisjong_native-0.1.0-cp314-cp314-linux_x86_64.whl
/abs/venv/bin/python -c 'import _lisjong_native; print(_lisjong_native.SOURCE_REVISION)'   # = <pin>
/abs/venv/bin/python -m lisjong_arena.environment_verify --project pyproject.toml
cd /abs/lisjong-learning && cargo build --locked && cargo build --release --locked   # 試験はdebug、実行はrelease
/abs/venv/bin/python -B -m unittest -v adapters.test_discard adapters.test_process adapters.test_run
/abs/venv/bin/python -B -m adapters.run rehearse /abs/rehearsal \
  --worker /abs/lisjong-learning/target/release/lisjong-learning   # 合成モデル /abs/rehearsal/model.txt
```

- `LISJONG_NATIVE_SOURCE_REVISION`を付けずにbuildすると`SOURCE_REVISION`が`unknown`になり、`plan`が
  `STOP`する（fail closed）。この入口は同じrevisionのsourceからbuildしたwheelを前提とし、planの
  `wheel_identity`は固定文言で記録する。wheelのSHA-256はtoolchainで変わるので、環境ごとにplanへ記録された値を使う。
- Learningの試験・`rehearse`はArenaのvenv（pinのlisjongを含む）で、`-B`を付けて実行する。
  `adapters/__pycache__`が残ると束縛で拒否されるので、できていれば消す。このcontainerでは、この手順で
  作り直した合成モデルがR0のモデル（SHA-256 `6d96545285136918f95d12677e2cab0585bc3c5192457e4afddf9e3e5cfdf410`）と
  byte一致した（別のtoolchainで一致するかは未確認。planはモデルのSHA-256を記録する）。
- 実行は[上の手順](#4-実行方法)のとおり。外側の上限は`timeout -s INT <秒>`で足りる。systemd-runを使う場合、
  WSLではsystemdの有効化（`/etc/wsl.conf`の`[boot] systemd=true`）が要る。D18の実行環境では有効だった。
- WSL2の注意: 全体wallは`time.monotonic()`で計り、Windowsのsleep等でWSLのVMが止まる間は進まない
  可能性がある（#517）。実行中はWindowsをsleepさせず、開始・終了の実時刻を記録する。WSL2のVMのメモリは
  既定でWindows側の一部に制限されるので、必要なら`%UserProfile%\.wslconfig`の`[wsl2] memory=`で確保する。
  R0（workers 1）では半荘processのpeak RSSが235〜243 MiB、空きメモリの減少は約0.3 GB、全体329秒だった
  （[結果](https://github.com/lisbun/lisjong-arena/issues/630#issuecomment-7661830565)）。

## 5. 読み方の限界

- 強さの結果ではない。18半荘（3 seed blocks）では差の区間・判定を出さない。
- Aの判断時間には親の比較呼び出しとworkerの往復が入る。合成fixtureでは判断時間の席平均がA・Bとも約35〜115 ms / 判断で、worker CPUは1半荘・1 workerあたり約5〜10 ms。速度の比較に使わない。
- `parent_disagreement_rate` は親と違う行動を選んだ割合で、行動の良し悪しではない。
- 合成モデル（Learningの`adapters/synthetic.py`）の結果は配線の確認にだけ使う。
- workerの`peak_rss_bytes`は上限値（§3）。R0では46〜243 MiBで、各値はworkerを起動した時点までの起動元
  （spawn worker）processのpeak（最初の半荘では46 MiB、以降は1つ前の半荘までのpeak）と一致した。
  worker自身のメモリとして読まない。

## 6. テスト

`tests/test_learning_discard_development.py`（Rust worker・Learning checkoutなしで動く）:

- binding: exact checkoutの束縛、commit・top-level・worker・未追跡・変更のdrift、interface版、他所の`adapters`、sourceの型、余分なfile（`__pycache__`）、assume-unchanged / skip-worktree、clean filterで隠した変更、外部のpycache prefix、symlink・`__init__.py`、残った`adapters.*`、bytecodeを書かないこと、呼び出し側の`GIT_DIR`
- 1半荘: 実engine・試験用seed（20260824）で、席ごとの新しいworker、正常終了、呼び出し数とanalysisの一致、失敗時の全workerのabort、spawn入口の環境がplanと一致、半荘中のworker差し替えでSTOP
- run / verify: 18半荘（scripted）の公開と再導出、JSON各fileと`raw/`の改ざん、別runの`raw/`の混入、別identityを返す半荘でSTOP、失敗時に何も公開しないこと、seed規則、planの束縛、`plan` が対局せずに出すplanと`run`のplanの一致、環境の束縛失敗、CLIのSTOP

実Rust workerでの1半荘はopt-in（`LISJONG_LEARNING_ROOT`・`LISJONG_LEARNING_WORKER`・
`LISJONG_LEARNING_MODEL` を指定したときだけ）。CIでは動かない。

## 7. 承認事項と実施状況

| 段階 | 内容 | 前提 |
| --- | --- | --- |
| R0 rehearsal | 合成モデル、seed 472000の1 block = 6半荘。#439の記録 → 保存 → verify → 集計の経路と完走・時間・RSSの確認だけ。差・率を解釈しない | Learning・Arenaのmerge後のmain commit、worker・モデル・wheelのSHA-256をplanに記録。**2026-12-12に実施・完走**（Arena `96f8663`・Learning `febd431`、`plan_digest` `1bbd6430…7c53`、[実行前の記録](https://github.com/lisbun/lisjong-arena/issues/630#issuecomment-7661712051)・[結果](https://github.com/lisbun/lisjong-arena/issues/630#issuecomment-7661830565)） |
| D18 開発比較 | 初回学習のモデル、seed 472004〜472006の3 blocks = 18半荘 | 2026-12-13、attempt 2で18半荘・205局を完走しverify成功。Arena `265ce05`、Learning `36f1e59`。[D18結果](https://github.com/lisbun/lisjong-learning/issues/1#issuecomment-7664092295)・[訂正](https://github.com/lisbun/lisjong-learning/issues/1#issuecomment-7664125490) |

D18ではモデル経由がA席の4,516/9,030判断、そのうち親と選択が異なったのは2,751件。
集計から個別判断の候補別スコアや選択の良否は復元できない。先行STOPの記録は成功runと分けて保持する。

実行時の上限: 半荘 `--timeout-seconds 300`、全体 `--wall-seconds 1800`（R0）/ `3600`（D18）、
`--score-timeout-seconds 5.0`、外側 `timeout -s INT` で +300秒。合成モデル・試験用seedでの実測は1半荘あたり
約26〜49秒（5〜10局）、R0（seed 472000）では25.1〜87.6秒（6〜15局）・全体329秒。STOP・失敗・上限超過では再試行・条件変更をせず報告する。
