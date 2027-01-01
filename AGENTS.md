# lisjong-arena

過去の実験と再現、seedの記録、外部対局への接続（今後のbotをつなぐ最小の変更を含む）と、残す機能の保守を担当する。それ以外の新規開発はしない。今後のAI開発と新しい対局比較は[lisjong](https://github.com/lisbun/lisjong)で行う（[ADR 0014](https://github.com/lisbun/lisjong-project/blob/main/docs/decisions/0014-consolidate-ai-development-in-lisjong.md)）。部品を移すまでは、ここの既存の実装を使う。

**作業の前に[開発の共通ルール](https://github.com/lisbun/lisjong-project/blob/main/docs/development-rules.md)を読む。** 要点: 予測に相手の手牌や未来を入れない。課金・ランク戦・公開・新しい牌譜や依存の追加は事前承認。秘密情報・牌譜・モデルをcommitしない。mainへ直接pushせず、自動テストの成功後にmergeする。

## 固有の決まり

- 過去の実験・結果・固定した版・識別子を変えない。既存の保存物を上書きせず、食い違いがあれば読み込みを止める。
- `seed-registry` branchは過去の記録として保護する。直接書き換えず、履歴を変えない（[seed契約](docs/seed-registry.md)）。ここで既存の比較を実行する場合だけ、従来の手順で予約する。`lisjong` のseedは `lisjong` で管理する。
- 既存の比較を再実行・再現する時は、その実験の計画と[評価の手順](docs/policy-strength-evaluation.md)に従う。Policyは対局ごと・席ごとに作り直し、失敗した対局を除いて結果を出さない。
- `DecisionContext` と `InternalAction` の意味は `lisjong` が決める。Arenaは外部の情報をそれへ変換し、行動を現在の合法手と照合する。`lisjong` からArenaへの依存を作らない。
- 実行の記録に、AIの内部推定、相手の手牌、認証情報を混ぜない。
- 外部対局への接続は、実際の版・設定・棋譜の公開条件がユーザーの承認と合うことを確かめてから行う。

## 確認

通常版CPython 3.14を使う。変更に関係するテストと、`python -m ruff format --check .`・`python -m ruff check .` を手元で実行する。全件（`python -m unittest discover -s tests -v`）はGitHub Actionsで確認する。
