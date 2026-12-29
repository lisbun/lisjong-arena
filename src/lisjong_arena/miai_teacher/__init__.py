"""外部の教師bot（Miai B）との接続・隔離・対局・判定（#654、lisbun/lisjong-project#155 T1 段階A）。

仕様と使い方は ``docs/miai-teacher-connection.md``。Miai専用で、ほかのbotや環境への
一般化はしていない。Miaiのコード・実行物・重みは含まない。

```text
tiles         engineの牌とMJAIの牌表記
mjai_stream   1席から見える情報だけのMJAIイベント列
mjai_replies  botの返答を、engineの合法手の1つへ対応付ける
sandbox       systemd user serviceでの隔離、上限、停止
seat          上の3つをつないだ、engineのActionSelector
rules         段階A専用のルールと、それを動かすengineの版
own_games     段階Cの、教師2席と自作席2席の1半荘。保存と検査
stable_games  段階Cの、自作席2席とStable 2席の1半荘（標準ルール）。保存、検査、集計
block         2席対2席の6半荘、局単位record、保存と検査
stage_a_plan      計測・対局の、実行前に固定する計画と開始条件
stage_a           計画の実行（並列・上限・停止）、保存と検査
stage_a_verdict   40ブロックの差から GO / NO-GO / INCONCLUSIVE
__main__          計画・実行・検査のcommand
```
"""
