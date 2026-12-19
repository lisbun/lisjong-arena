"""lisjong-arena#647 HB0の目的限定adapter（Pilot176の手牌fact・構造待ちcoverage）。

HB0専用であり、汎用のcorpus readerやsource契約ではない。固定のPilot176
manifest（`issue-399-strong-bot-pilot/1`）とHB0の選定順序だけを受け付け、
4観測席のplayer-safe snapshot（S-P）、他家の枚数・赤5（S-H1）、構造聴牌・待ちと
待ち形（S-H2）を数えて集計値だけを出す。

```text
manifest gate (manifest.py)      固定digest・strict検査・HB0順序・stage slice
bounded raw reader (raw_reader)  上限付き読込・gzip gate・strict JSONL・validator
replay (opt-in anchor / 待ち形)  riichilab_downstream_qualification.replay
独立列挙 (enumerator.py)         replayと別の構文追跡でdecision keyを数える
照合と集計 (aggregate.py)        全照合はfail closed（STOP）、集計値だけを出力
runner (__main__.py)             preflight（原本を開かない）と1回限りのrun
```

合法手surface、未記録pass、ロン合法、外部source契約、推定精度・棋力の主張は
対象外である。このmoduleがmergeされても実データでの実行は承認されない。
HB0.2以降の実行は、実行票を固定したうえでユーザーの個別承認を要する。
"""
