# HB0 adapter: Pilot176の手牌fact・構造待ちcoverage（#647）

[lisjong-arena#647](https://github.com/lisbun/lisjong-arena/issues/647) HB0専用の目的限定adapterです（`lisjong_arena.riichilab_hb0_feasibility`）。固定のPilot176 manifest（`issue-399-strong-bot-pilot/1`、SHA-256 `155457e8…`）とHB0の選定順序だけを受け付けます。4観測席について、次の3つのsurfaceを数え、集計値だけを出力します。

- S-P: player-safe snapshot
- S-H1: 他家の枚数と赤5
- S-H2: 構造聴牌・待ち、および待ち形

汎用のcorpus readerやsource契約ではありません。合法手surface、未記録のpass、ロン合法、外部source契約は対象外です。推定精度・棋力についても何も主張しません。

**mergeされても、実データでの実行は承認されません。** HB0.2以降の実行には、実行票（identity、入力、上限、外側の資源監督、保存、停止）を固定したうえで、ユーザーの個別承認が必要です。

## 構成

| 部品 | 内容 |
|---|---|
| manifest gate | 固定digestとの照合 → strict JSON（重複key・NaN・`1e999`等を拒否）→ HB0.1 Bと同じ検査 → eligible / prefix10 / prefix100のdigest照合（`PILOT176`はprotocol invariant） |
| stage | `hb0.2` = HB0順序の先頭10卓、`hb0.3` = 次の90卓（prefix100）。補充はしない |
| bounded raw reader | 祖先を含む全path componentでlink / reparse pointを拒否、containment、regular file、open前後のidentity照合 → 「manifestのbytes＋1」まで読む → SHA-256照合 → zlibでstream展開（単一member、CRC、余剰byteなし） → LF区切りのstrict JSONL → 既存の`validate_mjai_log` |
| replay | `replay_game(..., record_anchors=True, include_wait_mechanisms=True)`。既定（False）では#203の挙動・結果は変わらない |
| 独立列挙 | replayとは別の構文追跡で、decision keyとして (局番号, raw record番号, actor) を数え、適用済みprefixも数える（F1） |
| 照合・集計 | 全照合はfail closed。出力は集計値とhashだけ（UUID・行・手牌は出さない） |

## byte上限（F3）

1卓あたり、全passの合計で2 MiB以下とします。run全体では、実行票で指定した値以下とし、その天井は512 MiBです。

```text
read      c       原本の実読
gate      c + d   展開の入力と出力
parse     d       strict JSONLの走査
validate  c + d   既存validatorの内部での再展開
```

展開を始める前に、`d`の上限を「残枠」と「圧縮比200倍」から決めます。上限を超えたら、上限のない既存validatorを呼ぶ前にSTOPします。manifestの読込とparseも、run全体の予算に計上します。

## STOP（run全体）

次のいずれかで、run全体をSTOPします。部分結果は採用しません。

- **manifest**
  - manifestの不一致、またはschema・license・期間・URL・path・digest・bytesの不一致
  - flagの欠損や型違い（falseとして扱わない）
  - eligibleの集合やprefixのdigestの不一致
- **原本の入力**
  - linkやreparse pointを含むpath
  - sizeまたはSHA-256の不一致
  - gzipの不正、切断、複数member、余剰byte
  - 圧縮比や展開上限の超過
  - 非UTF-8、空行、曖昧な行区切り
  - 重複key、または非有限値
- **validator**
  - lifecycleの不正
  - 伏せられた、または欠落したツモ
  - 4席の配牌と再構成のcoverageの不足
  - 局数やツモ数が独立列挙と一致しない
- **start_game**
  - `game_uuid`の欠落、またはmanifestのUUIDとの不一致
  - `game_mode`が`4p-red-half`以外
- **replay**
  - replayが対局を受理しない。対局単位の許容listは空で、既定はSTOP
  - 漏洩検査の失敗、または公開stateの不整合が1件以上
- **独立列挙との照合**
  - key集合、decision種別、適用済みprefix、response batch、観測者の打牌数・立直成立のいずれかが一致しない
  - keyの重複、またはanchorの欠落
- **行動mapping**
  - 非対応の行動mappingがある（許容listは空。F2により、暗槓への国士ロンもSTOP）
- **手牌の整合**
  - hidden行の手牌サイズや既知位置の牌数の違反
  - 全席の物理inventoryの超過（牌種ごとに4枚、赤5は色ごとに1枚）
- **上限と例外**
  - 1卓または全体のbyte上限の超過
  - 想定外の例外（出力は型名だけ）

S-H2では、stable 13-equivalentでない行を `unavailable`（理由付き）として数えます。ノーテンで埋めることはしません。

## 実行（承認後のみ）

```text
python -m lisjong_arena.riichilab_hb0_feasibility preflight --source-dir <Pilot dir> --stage hb0.2
python -m lisjong_arena.riichilab_hb0_feasibility run --source-dir <Pilot dir> --stage hb0.2 \
    --run-byte-limit <bytes> --output <新規file>
```

- **preflight**：manifest gateと選定を行い、原本は`lstat`でsizeを見るだけです（openしません）。
- **run**：出力先が既にあれば、何も読まずにSTOPします。出力は一時fileへ書いてfsyncし、hard linkで公開します。既存fileは上書きしません（no-clobber）。
- **stdout**：runは判定・停止理由・出力のSHA-256だけを出します。preflightは選定の件数とdigest、sizeが一致した原本の件数を出します。どちらもpathやUUIDは出しません。
- **外側の資源監督**：CPU・memory・swap・実時間・disk・process treeの監督は、このmoduleの外側で、実行票に固定した仕組みが担います。

## 集計値の読み方

- **分母**
  - games（完了卓）、rounds、decisions（=D）、opponent_rows（=3D）。それぞれ観測席別にも出します。
  - STOPしたrunは分母を出しません。
- **supportの目安**
  - 立直成立の正例として、200 episode以上かつ50 UUID以上を目安にします。
  - さらに、待ち牌7区分と待ち形5種のそれぞれについて、20 episode以上かつ10 UUID以上を目安にします。
  - これらは経験的な目安です。精度・区間・検出力は保証しません。
  - `evaluate_support_guide()`は、HB0.2とHB0.3の`riichi_accepted_support`を足した値に適用します。対象卓が重ならないため、足し合わせることができます。
  - HB0.2単独（10卓）では判定しません。
- **全物理inventoryの検査について**：producerが作ったstateに対して、独立に計算するものです。全行を独立に二重replayしたものではありません。
