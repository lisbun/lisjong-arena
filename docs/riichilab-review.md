# RiichiLab対局のレビュー記録

Issue #663。RiichiLabの1対局・1席について、全判断を版付きの1つのJSONにする。
lisjong-play（[#60](https://github.com/lisbun/lisjong-play/issues/60)）が、再計算せずに表示するための入力になる。

- 対象は四人打ち半荘（`4p-red-half`）の`playtest`と`ranked`。プレーヤーは固定しない。
- 学習、独立評価、対局中の支援には使わない。全履歴の一括取得もしない。
- Bot専用の契約（#170のcorpus、#269のself-history）は変更しない。HTTP・gzip・MJAIの検証だけを共用する。
- Policyの選択は参考であり、正解ではない。

## 作り方

手元の牌譜から作る（通信しない）:

```powershell
python -m lisjong_arena.riichilab_review build `
  --log-file C:\Dev\lisjong-artifacts\riichilab\review\input.jsonl.gz `
  --player-name <表示名> `
  --output-dir C:\Dev\lisjong-artifacts\riichilab\review
```

対局URLかUUIDから作る:

```powershell
python -m lisjong_arena.riichilab_review build `
  --game https://riichi.dev/games/<uuid> `
  --player-id <プレーヤーID> `
  --output-dir C:\Dev\lisjong-artifacts\riichilab\review `
  --fetch
```

`--fetch`を付けたときだけ、その1対局の対局情報と牌譜を取得する。認証情報は使わない。保存済みなら再取得しない。
**牌譜の追加取得には個別の承認が必要**で、この機能があることは取得の承認を意味しない
（[Project #86](https://github.com/lisbun/lisjong-project/issues/86)）。

保存済みの記録の検証と件数の表示:

```powershell
python -m lisjong_arena.riichilab_review show C:\...\reviews\<uuid>-seat0.json
```

席は`--player-id`（人間のID。対局情報が必要）か`--player-name`（表示名の完全一致）で決める。手元の対局情報は
`--game-info-file`で渡せる。`build`は、実行したArena・lisjongのrevisionを記録するため、commit済みのArena
checkoutで動かす。

## 保存先

`--output-dir`はGitの外に限る。牌譜とレビュー記録はcommitしない。

| path | 内容 |
| --- | --- |
| `reviews/<uuid>-seat<N>.json` | レビュー記録。上書きしない |
| `excluded-games.jsonl` | 独立評価から除外する対局の一覧 |
| `logs/`、`games/` | `--fetch`で取得した牌譜と対局情報 |

## 記録を作らずに終える条件

- 席が0件または2件以上に一致する。
- 対局情報と牌譜で、対象席の表示名が違う。改名でも起こるが、席の取り違えと区別できないため止める。改名と分かっているときは、対局情報を渡さず、牌譜の表示名で席を指定する。
- `game_type`・人数・`game_mode`・event・対局情報の形が未知。
- 伏せ牌がある、手牌を復元できない、対局を復元できない。
- 牌譜に`game_uuid`がない、または指定した対局と違う。取得した牌譜でも、URLだけでは対局を確認したことにしない。
- 評価用のprocessを一度も起動できない。
- 保存先がGitの中、同じ記録が既にある、除外一覧を読めない。

牌譜を開いた対局は、その後に失敗しても`excluded-games.jsonl`に残る。除外は卓ごとで、全席・全局・派生物に及ぶ。
人が見る一覧（[Project #74](https://github.com/lisbun/lisjong-project/issues/74)）への転記は自動では行わない。

## 記録の形式

`schema`は`lisjong-arena-riichilab-seat-review`、`schema_version`は1。未知の版と余分なfieldは拒否する。

| 区画 | 内容 |
| --- | --- |
| `game`、`subject` | 対局、対象席。他のプレーヤーの名前とIDは持たない |
| `source` | 牌譜のURL・SHA-256・byte数、利用条件と帰属表示 |
| `policy`、`runtime`、`evaluation` | Policyの識別子、revision、時間上限、並列数 |
| `independent_evaluation_exclusion` | 独立評価からの除外 |
| `unresolved` | 復元できなかった判断の理由別件数。空なら全判断を収録 |
| `decisions` | 判断側。その席に見えた情報だけ |
| `answers` | 答え合わせ。他家の手牌、局結果、最終結果 |

### 判断側 `decisions`

- `policy_input`と`legal_actions`はlisjongの契約の値。形式は[durable local game record](durable-local-game-record.md)のversion 3と同じ。
- `actual_action_index`は実際の手の`legal_actions`内の位置。`actual_is_implicit_pass`は、牌譜に行がなく見送りと確定したもの。
- `efficiency.shanten`は現在の向聴数。`efficiency.discards`は合法な打牌ごとの打牌後の向聴数と受入。受入の枚数は、その席から見えていない残り枚数。
- `policy_choice.status`が`evaluated`なら、`action_index`と`agreement`を持つ。`agreement`は`exact`（同じ手）、`same_tile`（同じ牌で、手出しとツモ切りだけが違う）、`different`。
- `not_evaluated`は「評価なし」で、一致とは別に扱う。`reason`は次のどれか。

| `reason` | 意味 |
| --- | --- |
| `single_legal_action` | 選択肢が1つ |
| `timeout` | 時間上限を超えた |
| `policy_error` | Policyが例外を出した。`detail`は例外の型名 |
| `worker_failed` | 評価用のprocessが落ちた。`detail`が`startup_failed`なら、途中からprocessを起動できなくなり評価していない |

時間上限は1判断ごとで、既定は60秒。超過した判断は止め、残りを続ける。所要時間は端末の負荷で変わるため、
上限付近の判断は再実行で`timeout`になったりならなかったりする。

processの起動失敗は、個々の判断の失敗と分ける。一度も起動できなければ、記録を作らずに終える。一度でも起動できた
後の失敗なら、済んだ評価を残して起動し直し、続けて3回失敗したら増やすのをやめる。動くprocessがなくなれば、
残りの判断を「評価なし」にする。

### 答え合わせ `answers`

- `decisions[i].other_hands`は、`decisions[i]`と同じ時点の他家3席の手牌。
- `rounds`は局ごとの結果。`subject_result`は対象席から見た結果で、放銃は`deal_in`。終了点は次局の開始点、最終局は`end_game`の点を使い、どちらかを`end_scores_source`に残す。
- `subject_score_delta`は終了点−開始点で、立直の供託を含む。最終局の`end_game`の点が、残った供託などの精算を含むかは未確認。`wins`と`draw`の`deltas`は牌譜の値そのままなので、合計が`subject_score_delta`と一致するとは限らない。
- 牌譜に点数がなければ`null`にする。`null`は「不明」と表示し、0点として扱わない。
- `final.subject_rank`は公開された順位を優先する。公開値がなければ最終点から求め、同点なら`null`。

## 読み方

`lisjong_arena.riichilab_review.record`の`load_review_record(path)`を使う。このmoduleはRiichiEnvをimportしないので、
RiichiEnvのDLLを読み込めない環境でも動く（lisjongは必要）。`policy_input`は`PolicyInput`、手は`InternalAction`として得られる。

## 利用条件

[RiichiLab規約](https://riichi.dev/terms)では、2026-12-13 00:00 UTC以降に終了した対局の牌譜はCC BY 4.0。
それより前は個人の非商用研究に限られ、再配布は認められない。対局日時が分からない記録は、厳しい方の条件として扱う。
人間が参加した卓への個別の言及は規約にない。記録を見せるときは`source.license`の帰属と変更の表示を添える。

## 未確認の点

- 対局情報の形と牌譜URLの規則は、2026-12-26に公開文書と公開ページから確認した。実際の応答では未検証で、違えば記録を作らずに止まる。
- 人間卓の牌譜の`game_uuid`と表示名が、対局情報と同じ形で入っているかは未確認。違えば記録を作らずに止まる。
- `played_at`が対局の開始と終了のどちらかは未確認。
- 実行したlisjong revisionの`placement-aware-speed-call`が、採用版のStableと同一とは限らない。
