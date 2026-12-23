"""外部の教師bot（Miai B）との接続・隔離・対局記録（#654、lisbun/lisjong-project#155 T1 段階A）。

仕様と使い方は ``docs/miai-teacher-connection.md``。Miai専用で、ほかのbotや環境への
一般化はしていない。Miaiのコード・実行物・重みは含まない。

```text
tiles         engineの牌とMJAIの牌表記
mjai_stream   1席から見える情報だけのMJAIイベント列
mjai_replies  botの返答を、engineの合法手の1つへ対応付ける
sandbox       systemd user serviceでの隔離、上限、停止
seat          上の3つをつないだ、engineのActionSelector
block         2席対2席の6半荘、局単位record、保存と検査
```
"""
