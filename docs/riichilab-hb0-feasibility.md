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
| replay | `replay_game(..., record_anchors=True, include_wait_mechanisms=True, include_red_five_counts=True)`。既定（False）では#203の挙動・結果は変わらない |
| 独立列挙 | replayとは別の構文追跡で、decision keyとして (局番号, raw record番号, actor) を数え、適用済みprefixも数える（F1）。pending種別ごとに許すactionを制限し（立直宣言後・副露後は打牌だけ）、responseは開いているtriggerと`target`の整合を求める（R1） |
| 照合・集計 | 全照合はfail closed。出力は集計値とhashだけ（UUID・行・手牌は出さない） |

## byte上限（F3）

1卓あたり、全passの合計で2 MiB以下とします。run全体では、実行票で指定した値以下とし、その天井は512 MiBです。

計上する論理passは次のとおりです（R3）。

```text
read      c        原本の実読（EOF確認の1 byteを含めて残枠内で要求）
gate      c + d    展開の入力と出力
parse     d        strict JSONLの走査
validate  c + 2d   既存validatorの内部での再展開（c + d）と、そのtextの再parse（d）
合計      3c + 4d
```

- **読込**：EOF確認の1 byteも含めて残枠に収まらなければ、openせずにSTOPします。各`os.read`の要求長も残枠以下に制限するので、実際に読んだbyteは必ず計上されます。fileが読込中に伸びても、読むのは「size＋1」までで、size不一致としてSTOPします。
- **展開**：始める前に、展開後sizeの上限`d_max = min((R − 2c) // 4, 200c, R − c − 1)`を決めます（`R`はread後の残枠）。上限を超えたら、上限のない既存validatorを呼ぶ前にSTOPします。
- **失敗したpass**：失敗までに生じたbyteも計上します。zlibが例外を出して出力を返さない呼び出しは、その要求上限（64 KiB以下）を保守値として計上し、出力の`bytes.upper_bound_charged`で区別します。
- **manifest**：読込とparseも、run全体の予算に計上します。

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
- **独立列挙の構文**
  - pending種別と合わないaction（例：立直宣言後のhora、ポン後の暗槓、TURNの`none`）
  - triggerのないresponse、trigger自身のresponse、`dahai`以外への副露、`target`の不一致
- **手牌の整合**
  - hidden行の手牌サイズや既知位置の牌数の違反
  - hidden行の席・自風が、viewerから見た3他家（offset 1・2・3）と一致しない。channel（期待枚数・構造待ち・待ち形）のidentityが行と違う（R2）
  - 構造待ちの有無がstable 13-equivalentかどうかと一致しない。構造聴牌がmaskと一致しない。副露数が公開snapshotと一致しない（R2）
  - 赤5の実枚数（縮約前）が無い、保有flagと合わない、5の枚数を超える（R2）
  - 全席の物理inventoryの超過（牌種ごとに4枚、赤5は色ごとに1枚。赤5は実枚数で数えるので、同じ他家の中の重複も、構造待ちがunavailableの行でも止まる）
  - stable handの赤5重複は、canonical builderが例外で拒否します（`unexpected_error:ValueError`）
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
- **外側の資源監督**：CPU・memory・swap・実時間・disk・process treeの監督は、このmoduleの外側で、実行票に固定した仕組みが担います。HB0.2では[HB0.2 launcher](hb0-647-launcher.md)が担います。

## 集計値の読み方

- **分母**
  - games（完了卓）、rounds、decisions（=D）、opponent_rows（=3D）。それぞれ観測席別にも出します。
  - surfaceごとに全体と提供数を分けます。S-Pは`all_decisions`（=D）、S-H1とS-H2は`all_rows`（=3D）です。S-H2は`stable_rows`も出します。全Oに対する提供率は`exact_rows / all_rows`、stable対象率は`stable_rows / all_rows`です。いずれも観測席別にも出します。
- **STOP時の`audit`（R4）**
  - STOPしたrunは`results`（集計値）と`selection`を出しません。代わりに、監査用の`audit`を出します（`use = audit_only_not_for_rates_or_go`）。全体の率やGO判定には使いません。
  - 中身は、止まった段階（`stop_phase`：manifest / read / enumerate / replay / check / finish）、選定の件数とdigest、完了卓の独立列挙による分母（R・D・O、観測席別）です。
  - 止まった卓については、計画内の位置を出します。独立列挙まで済んでいれば（replayか照合で停止）、その卓の列挙分母を、拒否された卓の既知の分母として残します。読込・展開・parse・列挙で止まった卓の分母はunknownです。未開始の卓数も出します。
  - COMPLETEDでも`audit`を出し、完了卓の列挙分母が集計値の分母と一致することを確かめます。
- **層別（`strata`、R4）**
  - 区分値ごと、状態（正例・負例・unavailable）ごとに、行数・episode数・UUID数を出します。
  - 区分は、category×巡目、category、判断slice、観測席、target席（絶対・相対offset）、親子、採用席とその他、target bot（採用botのidか`non_teacher`）、自分の立直、成立済みの他家立直数、待ち牌区分（正例行のmulti-label）です。
  - episodeは区分ごとの集合で数えます。区分をまたいで足しません。
- **赤5（R4）**：色ごとに、保有・非保有の行・episode・UUIDを出します。1つのepisodeが局の途中で赤を引いたり使ったりすると、両方に入ります。
- **supportの目安**
  - 立直成立の正例として、200 episode以上かつ50 UUID以上を目安にします。
  - さらに、待ち牌7区分と待ち形5種のそれぞれについて、20 episode以上かつ10 UUID以上を目安にします。
  - これらは経験的な目安です。精度・区間・検出力は保証しません。
  - `evaluate_support_guide()`は、HB0.2とHB0.3の`riichi_accepted_support`を足した値に適用します。対象卓が重ならないため、足し合わせることができます。
  - HB0.2単独（10卓）では判定しません。
- **全物理inventoryの検査について**：producerが作ったstateに対して、独立に計算するものです。全行を独立に二重replayしたものではありません。

## 主張しないこと

- S-Pの「exact」は、#203のplayer-safe projection契約の範囲（局開始時点の点数・供託等）に限ります。現在点や最終精算は、ここでは再計算も比較もしません（#399の既報と、同じ原本hashに頼ります）。壁と王牌は見えません。
- 既定挙動の回帰testは、正規化した値（#203 reportの`generated_at`を除く）を旧goldenと比べるものです。任意のserializerのbyte互換や、実データで完走することは証明しません。
- 合成fixtureのPASSは、Pilot176の実データで問題が起きないことを意味しません。
