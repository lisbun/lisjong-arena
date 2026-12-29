# 段階Cの聞き直しの対局：1半荘の実行と保存

[lisbun/lisjong-project#155](https://github.com/lisbun/lisjong-project/issues/155) T1 段階C の実行票v3 §3・§7・§8 のうち、
Arenaが受け持つ「教師2席と自作席2席の対局」の部分。`lisjong_arena.miai_teacher.own_games` にある。自席の記録の形は
[miai-stage-c-own-seat.md](miai-stage-c-own-seat.md)、教師の接続と隔離は
[miai-teacher-connection.md](miai-teacher-connection.md)。

使うのは段階A専用のルールとengineだけ。棋力の比較には使わない。

## 使い方

```python
games = OwnGames(spec, policy, wheel_path=..., check=...)
data = games.play(placement, run_id)  # 1半荘 = 1つのbytes
found = read_own_hanchan(data, spec, placement, run_id)  # 全部を検査して読む
same = comparable(data)  # やり直しの時に比べる部分
```

- `spec`（`OwnGameSpec`）は、seed、教師、自作席、Arenaの版、環境、計画のdigestを、実行前に固定する。自作席と環境は
  `canonical_line` の文字列で渡す。もとの辞書を後から変えても、条件は変わらない。
- `policy` は席の番号を受け取り、新しいPolicyを返す関数。ArenaはLearningをimportしないので、呼ぶ側が渡す。Policyは、
  実際に読んだモデルから作った `participant` を持つ。2席とも `spec.own` と
  比べ、違えば対局を始めない。対局の後にも、変わっていないことを確かめる。
- 環境がspecと違えば、`OwnGames` を作れない。

| 呼ぶ側が持つこと | 理由 |
|---|---|
| ファイルへの書込み、同期、確定、やり直しの照合 | 実行票 §8-5の手順は、Learningの `t1c_store` にある |
| seedの予約と計画が台帳どおりかの確認 | 1半荘の実行だけでは分からない。`plan_digest` で計画に束ねる |
| NNの点数・候補の番号・入力のハッシュの保存 | NNの内部の値なので、この記録と分ける |

## 記録の中身

| 項目 | 内容 |
|---|---|
| `hanchan`・`event_facts` | 局単位の客観的な結果（[Arena #439](https://github.com/lisbun/lisjong-arena/issues/439)）。既存の評価と同じ検査 |
| `own_seats` | 自作席2席の行と判断 |
| `requests` | engineが自作席に求めた手の一覧（下） |
| `teacher_seats` | 教師2席とのやり取り |
| `run` | 実行IDと教師の計算量。**ここだけが、やり直しの照合から外れる** |
| `spec_digest`・`seed`・`placement` | 実行前に固定した条件 |

## engineが求めた手との照合

自席の記録には、行だけでは分からない誤りがある（応答が1件まるごと欠けた場合、局の最後の判断で手だけが変わった場合など）。
そこで `requests` を、`OwnSeat` を通らない別の経路で作る。もとは、engineが手を**適用した後**に出す通知
（`on_selector_decision_commit`）である。

1件ごとに次の値を持ち、自席の判断と**順番どおりに1件ずつ**比べる。総数だけではないので、1件の欠落と1件の追加は
打ち消し合わない。

| 値 | engine側 | 自席の記録側 |
|---|---|---|
| `round` | 終わった局の数 | 判断の局の番号 |
| `discards`・`calls`・`kans` | 観測にある全員の河と副露から数える | 渡した行を、局の始まりから数える |
| `kind` | 観測の判断の種類 | 直前の行の種類 |
| `seen` | 観測と合法手のハッシュ | 保存した入力と合法手のハッシュ |
| `chosen` | engineが適用した手 | 選んだ手 |

比べる時は、`chosen` の中まで型も見る（0・`false`・0.0 は違う値）。行の中の数も、同じように型を決めて読む。

`round` と `kind` と3つの数の組は、席ごとに1つの判断だけを指す。局の番号は、局単位recordのその番号の局と、場風・局・本場・
供託・親・点が同じことも確かめる。

件数は、engineが適用した手の数と、各席が残した判断の数が、4席とも同じことを要求する。
