# 段階Cの、Stableとの対局と記録（#654）

自作席2席とStable 2席の1半荘を、標準ルールのengineで行い、1つの記録（bytes）にする。選抜と本番の
どちらにも使う。実体は `lisjong_arena.miai_teacher.stable_games`。

- roleは **A＝自作席、B＝Stable**。配置は6通りで、同じseedの6半荘を1ブロックとする。
- ルールは `project-standard-v1`。段階Aの互換ルールは使わない。
- 相手は、`Participant` の文書（identity・lisjongのrevision・設定）で固定したPolicyを、席ごとに新しく作る。
- 自作のPolicyは、NNを持つLearning側から渡す。Arenaは、実行前に固定した `participant` と同じ値を
  名乗ることだけを、対局の前後に確かめる。Learningはimportしない。

## 使い方

```python
spec = StableGameSpec(
    seed=seed,
    own=canonical_line(own),  # identity と configuration（モデルのSHA-256など）
    stable=canonical_line(stable.to_document()),
    arena_revision=revision,
    environment=canonical_line(environment),  # measure_environment の値
    plan_digest=plan_digest,
)
games = StableGames(spec, new_policy, wheel_path=wheel)
data = games.play(placement, run_id)
found = read_stable_hanchan(data, spec, placement, run_id)
```

全ブロックがそろったら、`summarize(specs, hanchans)` に、計画の順のspecと、`(seed, 配置)` ごとの
`(記録, 実行ID)` を渡す。1半荘でも欠けるか余れば、何も集計せずに止まる。

## 記録の中身

| 項目 | 内容 |
| --- | --- |
| `hanchan`・`event_facts` | 局単位の結果と公開の事実（#439）。engine版AABBと同じ形・同じ検査 |
| `choices` | 席ごとの、立直と鳴きの選択の件数（下の表） |
| `spec_digest`・`seed`・`placement` | どの条件の、どの半荘か |
| `run` | 実行ID。やり直した時の比較（`comparable`）から除く、ただ1つの項目 |

和了率・放銃率・平均和了打点・平均放銃失点は、`hanchan` から engine版AABBと同じ定義で集計する。
Policyの内部の値、手牌、合法手の一覧は、この記録に入れない。

## 選択の件数

engineが手を適用した後の通知から、自作席とStableを同じ計算で数える。Policyの申告は使わない。

| 名前 | 数えるもの |
| --- | --- |
| `decisions` | engineが席に手を求めた回数 |
| `riichi` | 選んだ立直の全部 |
| `riichi_offered`・`riichi_declared` | 立直が合法で和了が合法でない判断と、そこで立直を選んだ数 |
| `riichi_offered_to_nn`・`riichi_declared_by_nn` | 上のうち、九種九牌と槓も合法でない判断と、そこで立直を選んだ数 |
| `calls_offered` | チーかポンが合法で、ロンと大明槓が合法でない応答 |
| `calls_continuable` | 上のうち、鳴いた後に切れる牌のあるチーかポンが1つ以上ある応答 |
| `calls_passed`・`calls_chi`・`calls_pon` | `calls_continuable` の応答で選んだ手。3つの和は `calls_continuable` |
| `chi_chosen`・`pon_chosen` | 選んだチーとポンの全部。他家の優先で成立しなかったものも含む |
| `chi_formed`・`pon_formed` | そのうち成立したもの |

`_nn` の付く名前は、自作席でNNが受け持つ条件を指す。Stableの席でも同じ条件で数えるだけで、StableがNNを
使うという意味ではない。率は、集計した側が分子と分母を並べて示す。分母が0なら率を出さない。

これらは診断で、GO / NO-GOの判定には使わない。

## 切れる牌の残らないチー

標準ルールのengineは、残りの手牌がすべて喰い替えで切れなくなるチーも合法手に挙げる
（例：3つ鳴いた後の2344mで、2m3mを使って1mをチーする）。選ぶと次の打牌がなく、対局を続けられない。

- `miai_teacher.calls.can_continue` は、その席に見える手牌だけから、鳴いた後に切れる牌があるかを答える。
  Learning側がNNの候補から外す時も、同じ関数を使う。
- engineとStableは変えない。どちらかの席が選べば `no_legal_action` で半荘を止め、記録を残さない。
- 固定したStable（`placement-aware-speed-call`）は、鳴いた後に許される打牌のない鳴きを候補から外す作りで、
  この手を選ばない。合成の半荘と、上の例の局面でも確かめている。

## 検査で分かること、分からないこと

読む時に、形・schema・条件・配置・実行ID、局単位recordの全検査、件数どうしの関係、成立した鳴きと立直の
数が公開の事実と同じことを確かめる。1つでも合わなければ `record_mismatch` で止まる。

- 件数どうしの関係は、「その件数になる判断の並びがあるか」で確かめる。立直の機会、鳴きの機会などは
  別々の判断なので、足して `decisions` を超えない。NNの条件の外の立直は、その条件の外の機会を超えない。
- 合法だったのに選ばなかった機会の数（`riichi_offered`・`calls_offered` など）は、公開の事実からは
  求め直せない。あり得る件数どうしの変更は、この検査では見つからない。保存した後の変更は、ファイルの
  hashと、やり直した時の比較で見つける。
- `participant` は、渡されたPolicyが名乗る値である。実際に読んだモデルから作ることと、推論の間に変えない
  ことは、Learning側の責任とする。
- `summarize` が確かめるのは、渡された `specs` に対する過不足である。計画の全ブロックから `specs` を作る
  ことと、Stableの固定版・設定が計画と同じことは、呼ぶ側が確かめる。
- 点差の区間、K、GO / NO-GO、ファイルの確定、台帳と計画の確認は、この入口に入れない。

## 試験

`tests/test_stage_c_stable_games.py`。標準ルールのengineがある環境だけで動く。山と自作席は合成で、台帳の
seed、Miai、学習済みモデル、牌譜は使わない。
