# Claude Code workflow (Skills / Hooks)

このdocumentは、`lisjong-arena`で運用しているrepository-local Claude Code
Skills / Hooksの現状を、operator向けに簡潔に説明する。

## 正本との関係

このdocumentはSkills / Hooksの現在の挙動の要約であり、repository policy、
architecture、ownership、承認境界の正本ではない。それらは常に
[`AGENTS.md`](../AGENTS.md)を正本とする。本documentと`AGENTS.md`が食い違う
場合は`AGENTS.md`を優先する。

Skillsは`AGENTS.md`が定める開発flow（Issue -> branch -> 実装 -> test -> commit
/ push -> PR）を繰り返し実行するための、repeatableな手順書に過ぎない。Skills
自体が新しいpolicyや承認境界を作ることはない。

## 現在のSkills

Skillsは`.claude/skills/<name>/SKILL.md`にあり、`/<name> <引数>`の形で
user-invokedとして実行する。

| Skill | 引数 | 用途 |
| --- | --- | --- |
| `/implement-issue <issue-number>` | Issue番号 | `AGENTS.md`とIssueを読み、branch作成から実装、focused test、commit/push、PR作成・Ready化までを一連で行う |
| `/self-review <issue-number>` | Issue番号 | mainとの差分を読取専用で自己点検。blockingなしでも独立レビュー・CI・merge可否・Issue完了は別判定 |
| `/address-review <pr-number>` | PR番号 | 既存PRのblocking review findingを、scopeを広げずに最小限修正しcommit/pushする |
| `/finalize-pr <pr-number>` | PR番号 | 既存PRの最終pre-review検証（test証跡、Ruff、CI状況、未解決review）を確認し、mergeはしない |
| `/evaluation-preflight <issue-number-or-protocol>` | Issue番号またはprotocol名 | costlyまたはresult-producingなArena評価実行の前に、protocol要件を read-only で検証する |

いずれのSkillも`disable-model-invocation: true`であり、side-effectを持つ
workflow Skillsはmodelが自発的に呼び出すものではなく、ユーザー（または
ユーザーの明示的な指示）からuser-invokedで起動する。

## 現在のHooksの責務

Hooksは`.claude/hooks/workflow_guard.py`と`.claude/hooks/git_global_option_guard.py`
にあり、`.claude/settings.json`のPreToolUse hookとして、`git push`・
`git commit`・`gh pr create`（およびGit global optionを挟んだ同等形）を
実行前に検査する。

Hooksが担うのは、次のdeterministicで常に無効・機械的に判定可能な操作の
guardのみである。

- `main`を更新しうる直接pushの拒否（default push、`main`を明示targetとする
  refspec、`--all` / `--mirror`等を含む）
- 明らかに禁止されたcredential / model-artifact系file名class（`.env`、
  秘密鍵、`.ckpt` / `.safetensors`等のmodel weight拡張子等）を含むcommitの
  拒否
- `gh pr create`前の軽量なdeterministic check（`git diff --check`、
  `ruff format --check`、`ruff check`、forbidden file classの再検査）の
  実行

通常のfeature branchへのpushはこのHooksの対象外であり、引き続き許可される。

forbidden file classの判定（`is_forbidden_path`）はCIでも使う
（lisbun/lisjong-project#138 T2）。`static-checks` jobの
`scripts/check_forbidden_paths.py`が、PRまたはpushの範囲にある全commit
（merge commitは各parentとの差分）と最終差分の、追加・変更・rename先・type変更の
pathを同じ規則で検査する。途中のcommitで追加して後で削除した
fileも拒否し、既存fileの削除は許可する。範囲を検査できない場合（SHAの欠落・省略形・未知、
shallow repository、pushのbeforeがheadの祖先でない場合）はfail closedする。
新規branchのpushなどbeforeが無い場合は現在のtreeだけを検査し、履歴は保証しない。これは`main`への混入を防ぐ検査であり、
pushされたbranchは既に公開されているため漏洩防止の代替ではない。また、PRは
checker自身やworkflowを変更できる。

### 自律loop sessionの保護path（#479）

[Project #97](https://github.com/lisbun/lisjong-project/issues/97)で旧loop運用は凍結。以下は既存保護の説明で、起動手順ではない。

環境変数`LISJONG_LOOP_SESSION`が空でない値のsessionを自律loopのsessionとして
扱う。値の内容は見ないため、`0`を設定してもloop sessionになる。loop sessionでは
次のpathを変更（追加・変更・削除・rename）するcommitを拒否し、`gh pr create`前の
checkでもbranch差分に同じpathが含まれれば拒否する。

- `src/lisjong_arena/`配下の`protocol.py`、`classification.py`、
  `decision_rule.py`、`lock.py` / `*_lock.py`、`gate.py` / `*_gate*.py`、
  および名前が`_lock`で終わるpackage配下の全file
- `src/lisjong_arena/seed_registry.py`、
  `src/lisjong_arena/measurement_allocation_guard.py`、
  `src/lisjong_arena/seed-ledger.json`
- `.github/workflows/`配下の全file
- `.claude/hooks/`配下の全fileと`.claude/settings.json`（guard自体の無効化防止）

commit時は`-a`やpathspec指定の有無によらず、stage済みの変更と追跡fileの
未stage変更の両方を検査する。環境変数を設定しない通常のsessionの挙動は
変わらない。保護pathの正本は`workflow_guard.py`の`LOOP_PROTECTED_*`である。

## Hooksが担わないこと

- Hooksはmerge可否を保証しない。AGENTS.mdの#106の条件（Project #172による更新を含む自己点検・同一headの必要CI・保護条件・該当時の独立レビュー・expected head・個別保留等）を確認する。
- **research / one-shot evaluationのintegrity保証はHooksの責務ではない。**
  評価protocolのseed固定・duplicate layout・one-shot制約等はapplication /
  protocol code側で強制するものであり、`/evaluation-preflight`が行う確認も
  read-onlyな事前確認にとどまる。Claude Hooksはあくまで追加のoperator-error
  guardであり、research-integrity boundaryそのものではない。loop sessionの
  保護pathも同じ位置づけで、環境変数を設定しないsession、Hooksを経由しない
  Git操作、名前の規則に合わない評価moduleは対象外になる。
- **GitHub Actionsに代わるものではない。** `gh pr create`前のHooks checkは
  軽量なローカル確認であり、GitHub Actionsが実行するfull CIの代替ではない。
  full test suite等の正式なpre-merge判定は引き続きGitHub Actionsを正本とする。

## 関連

- [`AGENTS.md`](../AGENTS.md): repository policy / architecture / ownership /
  承認境界の正本
- `.claude/skills/`: 各SkillのSKILL.md本体
- `.claude/hooks/`、`.claude/settings.json`: Hooks実装とfiring条件
