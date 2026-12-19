# RiichiLab corpus downstream reconstruction qualification

Issue #203のtoolは、Issue #170で取得済みのimmutableなRiichiLab corpusを、
**player-safeなdecision-time reconstruction**へ変換できるかどうかをofflineで技術判定します。
training、新規acquisition、network accessは一切行いません。

```text
exact immutable #170 corpus
        |
        v
player-safe deterministic replay
        |
        v
behavior supervision qualification
+
hidden-state supervision qualification
        |
        v
coverage / leakage / provenance report
        |
        v
parent handoff only
```

## Source boundary

処理開始前に、local corpusの`corpus_identity`と`manifest_sha256`の両方が、Issue #203で
固定された値と完全一致することを確認します。値は
`lisjong_arena.riichilab_downstream_qualification.qualification`のmodule constantとして
固定しており、caller-configurableにしません。

```text
corpus_identity
064b949733b13026bdbe951c9f69b90653c5977e894449d23f99ce830718b865

manifest_sha256
378edce0a3a117abd47e1f400e92c59de52be2fb990947865c08d815b2f9b0ca
```

不一致、またはlocal cacheがsnapshotを網羅していない場合は`STOP / INVALID`です。newer snapshotへの
置換、raw recordのsilent repair、partial fallbackは行いません。identity gateを通過するまで、
cached gameのbytesを読みません。

manifestとcache indexはmetadataだけを表すため、identity gateの直後に**全対象gameのcached bytesと
participation seat joinをpreflightで検証しきってから**、1件目のdownstream replayを開始します。
raw fileが後から欠損・破損している場合も、一部gameをreplayしたあとで中断するのではなく
`STOP / INVALID`になります。検証済みbytesはそのままreplayへ渡し、読み直しません。

Issue #170から継承するcompliance boundary（personal non-commercial利用はGO、
raw-log redistributionとpublic raw datasetはNO-GO）は本toolでも変わりません。

## Reconstruction contract

server-side MJAI recordは`start_kyoku.tehais`や他家の`tsumo.pai`といったomniscient fieldを
持ちます。そのため、player-safe stateはraw eventを直接読まず、必ずviewerごとのprojectionを
経由します。

```text
raw MJAI event
    -> project_visible_event(event, viewer)
    -> VisibleEvent
    -> PlayerSafeRoundState.apply()      # 前向きに1回だけ
    -> decision到達時にsnapshotをfreeze
```

player-safe channelへ流さないもの:

```text
他家のconcealed hand
future wall / future draw / future action
terminal result / future score change
server-only hidden truth（裏dora、終局時公開手牌等）
```

completed gameやfinal stateから過去decisionを逆算する経路はprimary implementationにしません。
decision pointのsnapshotは、そのactionが観測される直前にfreezeします。

未知のevent typeはsilentに無視しません。state transitionへ影響しないことをevent semanticsから
確定できるtype（`start_game` / `end_game` / `none`）だけをallowlistで無視し、それ以外の未知typeは
`unrecognized_event_type`としてfail closedします。

1つのdahai / kakanに対して複数の`hora`が続くmulti-ron（および明示`none`の連続）では、`hora` /
`none`の適用を次のnon-response eventまで遅延させ、同じtriggerへのresponse decisionをすべて
同一のpre-response prefixからfreezeします。先行responseを観測済みのprefixから後続responseのstateを
freezeしません。

scoreは`start_kyoku`が公開した**局開始時点の値**としてだけ保持します（`round_start_seat_scores` /
`round_start_riichi_sticks`）。局中のscore移動（立直供託の支払い、和了・流局の点数移動）は
麻雀rules semanticsに属し、Arenaはそれを再実装しません。局中に観測できる公開事実は
`accepted_riichi_declarations`（局内で観測したreach成立件数）として別に保持します。

### decision pointの存在証明

server logへ現れないdecisionは、current Arenaのrules semanticsだけではexactに存在証明できません。
推測で補完せず、実際に観測されたactionだけをdecision pointとして計上します。

| decision kind | 観測条件 |
| --- | --- |
| `turn` | 自身の`tsumo`直後 |
| `post_call_discard` | 自身の`chi` / `pon`直後 |
| `riichi_discard` | 自身の`reach`宣言直後 |
| `call_response` | 他家の`dahai` / `kakan`に対するcall / ron / 明示`none`が観測された場合 |

未解決のdecisionが無い状態で届いた終局`ryukyoku`は、通常流局でありdecisionではありません。
teacher actionを結び付けられるseatが存在しないため、decisionを作りません。

## Behavior supervision（Surface A）

観測されたMJAI actionを、current lisjong canonical `InternalAction` semanticsへ対応付けられるかを
判定します。計測するaction familyは次のとおりです。

```text
discard_tedashi / discard_tsumogiri
reach
chi / pon / daiminkan / ankan / kakan
pass
ron / tsumo
kyuushu_kyuuhai
```

- 赤5は`5mr`等のidentityを保持したまま扱い、通常5へ潰しません。
- chi / pon / daiminkanは、直前のdiscard triggerと`target` / 打牌が一致することまで確認します。
- kakanはadded tileだけで元Ponを推測せず、current meld snapshotとserver recordの`consumed`の
  両方で一意性を確認します。
- ron / tsumoは`hora`の`actor` / `target` fieldだけに依存せず、直前のtrigger contextと和了牌の
  一致まで確認します。
- `hora`の`pai`はcurrent RiichiEnv MJAIではoptionalです。存在する場合はtrigger牌との一致を
  検証し、存在しない場合だけ既に確立済みのtriggerから和了牌を導出します
  （自身のtsumo → tsumo牌、discardへのron → 打牌、kakanへのchankan → 加槓牌）。導出に使うのは
  そのdecisionより前に観測済みのeventだけであり、後続eventは参照しません。`target`は必須のままで、
  triggerのactor / target整合もfail closedで確認します。解決できない場合は
  `ron_trigger_context_unresolved` / `tsumo_trigger_context_unresolved`として計数します。
- 明示`none`は、他家のdahai / kakanに対するresponse contextを解決できた場合だけ`PassAction`へ
  対応付けます。解決できない`none`は`pass_context_unresolved`として計数します。
- `ryukyoku`はcurrent RiichiEnv MJAIではactorを持ちません。actorの欠落自体をstate machine違反と
  せず、未解決のdecisionが存在する場合だけ、その宣言者をexact actorとして扱います
  （この局面で行動できるseatは宣言者だけであり、推測を含みません）。eventが明示的なactorを持つ
  場合はpending actorとの一致を確認します。
- `KyuushuKyuuhaiAction`へ対応付けるのは、(1) reason semanticsが九種九牌
  （`kyushukyuhai` / `kyuushukyuuhai` / `yao9`）を示し、かつ (2) そのdecision contextが自身の
  tsumo直後のTURNである場合だけです。通常流局はTURN decisionを伴わないため、この経路で
  九種九牌へ分類されることはありません。reasonが確認できない場合は
  `ryukyoku_reason_unresolved`、TURN以外のdecision contextで終局eventが届いた場合は
  `decision_action_not_observed`として計数します。
- 終局時のteacher actionを識別できないことは、そのgameのplayer-safe reconstruction自体を
  無効にしません。同じgameの他のdecisionはそのまま採用します。
- exact対応付けができないdecisionは、silent dropせずreason code付きでunsupportedとして計数します。

## Hidden-state supervision（Surface B）

player-safe snapshotが完成したあと、同じdecision identityへtraining-only truthをjoinします。
truthの正本は全4 seat分のplayer-safe stateが保持する「そのseat自身の手牌」であり、
player-safe channelへは書き戻しません。

derivationは既存contractを再利用します。

```text
phase2_training_anchor.training_labels.expected_counts_for_concealed_hand()
    opponent concealed tile multiset / counts + 赤5 identity

phase2_training_anchor.training_labels.structural_wait_for_hand()
    stable 13-equivalentのときだけexact structural wait mask
```

structural tenpaiは、そのmaskからのみ導出します。maskがunavailableな場合の値は`None`であり、
「非聴牌」とは区別します。次のsemantic boundaryを維持します。

```text
realized hidden hand   != posterior
structural wait        != ron-legal wait != deal-in probability != hand EV
```

tile conservationは、concealed hand / meld / 未鳴きdiscard / 公開dora indicatorに現れる
同一base kindが物理上限の4枚を超えないことを確認します。concealed sizeは、meld調整後の
hand sizeが13 / 14であり、14が高々1 seatであることを確認します。

## Coverage limitation

次はserver logとcurrent Arenaのrules semanticsからexactに再構成できません。推測補完を禁止する
代わりに、report artifactの`coverage_limitations`として明示します。

- exact legal action set。current repositoryにexact legal-action reconstruction seamが存在せず、
  本Issueで新しい麻雀rules engineをArenaへ実装しません。`legal_action_sets_exactly_reconstructed`は
  常に`0`であり、reasonは`no_exact_legal_action_reconstruction_seam`です。
- callしなかった局面のpass機会。明示`none` actionが記録されている場合だけdecisionとして観測できます。
- decision pointはtarget botが座っているseatについてのみ再構成します。

これらはobserved decisionのfailureではないため、surface分類の入力にしません。

## Classification rule

分類は`lisjong_arena.riichilab_downstream_qualification.classification`が唯一の正本です。

Surface A（behavior supervision）:

```text
NOT QUALIFIED
    exact mappingが0件、またはleakage / replay consistency failureが1件以上
QUALIFIED
    上記に該当せず、unsupported gameが0、unsupported actionが0、
    exact mapping件数 == player-safe decision point件数
PARTIAL
    それ以外
```

Surface B（hidden-state supervision）:

```text
NOT QUALIFIED
    exact opponent truthを持つdecisionが0件、またはleakage / replay consistency failureが1件以上
QUALIFIED
    上記に該当せず、unsupported gameが0、tile conservation failureが0、
    concealed-size consistency failureが0、
    exact opponent truth件数 == player-safe decision point件数
PARTIAL
    それ以外
```

`structural_wait`のunsupported（stable 13-equivalentでないstate）はsemantic availability条件で
あり、failureではありません。これを理由にsurfaceを降格しません。

overall outcomeは次の対応で必ずちょうど1つに決まります。

| behavior | hidden-state | overall outcome |
| --- | --- | --- |
| QUALIFIED | QUALIFIED | `BOTH SURFACES TECHNICALLY QUALIFIED` |
| QUALIFIED | NOT QUALIFIED | `BEHAVIOR SUPERVISION ONLY QUALIFIED` |
| NOT QUALIFIED | QUALIFIED | `HIDDEN-STATE SUPERVISION ONLY QUALIFIED` |
| NOT QUALIFIED | NOT QUALIFIED | `NO DOWNSTREAM SURFACE QUALIFIED` |
| 上記以外（いずれかがPARTIAL） | | `DOWNSTREAM RECONSTRUCTION PARTIAL` |

`STOP / INVALID`はsource identity gateだけが返すoutcomeであり、surface分類とは組み合わせません。
このとき報告されるのはstop reasonだけで、measurementsは生成しません。

## Fail closedの粒度

```text
corpus / manifest identity不一致    -> STOP / INVALID（run全体）
cached bytes / seat joinの再検証失敗 -> STOP / INVALID（run全体、replay開始前）
game単位のstate machine違反         -> そのgameをunsupportedとして計上し、
                                      そのgameのdecisionは採用しない
decision単位のmapping不能           -> unsupported reasonとして計上する
```

unsupported gameが1件でもあれば、両surfaceともQUALIFIEDにはなりません。成功分だけを採って
QUALIFIEDへ寄せる経路はありません。

## #647 HB0専用のopt-in

`replay_game(..., record_anchors=..., include_wait_mechanisms=..., include_red_five_counts=...)`と
`join_hidden_state_truth(..., include_wait_mechanisms=..., include_red_five_counts=...)`は、
[HB0 adapter](riichilab-hb0-feasibility.md)だけが使うopt-inです。いずれも既定はFalseです。
既定のままなら、`ObservedDecision.anchor`、`HiddenOpponentRow.wait_mechanisms`、
`HiddenOpponentRow.concealed_red_five_counts`は`None`になり、
本qualificationの挙動・出力・reportは変わりません。

- 回帰testの固定対象：既存fixtureのreplay結果と#203 reportのdigest
- 本qualificationのrunnerはopt-inを使いません

## Operator flow (post-merge only)

以下はPR merge後にoperatorがlocalで実行する想定です。本PR / CIではlive commandを実行せず、
実corpusにも触れません。すべてofflineであり、`snapshot` / `acquire`とHTTP transportは
呼ばれません。

```powershell
$root = "C:\private-research\riichilab-corpus"

# 1. exact #170 corpus identityの確認から開始する。
python -m lisjong_arena.riichilab_corpus validate `
  --snapshot "$root\snapshot.json" `
  --output-dir "$root\cache"
```

`validate`の出力で、`corpus_identity`と`manifest_sha256`がIssue #203の固定値と一致することを
先に目視確認します。一致しない場合はここで停止し、qualificationを実行しません。

```powershell
# 2. offline qualificationを実行する。
python -m lisjong_arena.riichilab_corpus qualify-downstream `
  --snapshot "$root\snapshot.json" `
  --output-dir "$root\cache" `
  --report-output "$root\reports\downstream-qualification.json"
```

- `--output-dir`はlocal cache（read only）です。
- `--report-output`はGit worktree外である必要があります。既存fileは上書きしません。
- exit codeは`STOP / INVALID`のとき`1`、それ以外は`0`です。

### Issueへ転記するcompact summary

report JSONから次の項目をIssue #203へ転記します。raw MJAI event、concealed hand、bot表示名等の
raw third-party contentはreportにもIssueにも載せません。

```text
corpus_identity / manifest_sha256（expected値との一致）
games_processed / games_replayable / games_unsupported (+ reason別件数)
rounds_processed
player_safe_decision_points
target_bot_supervised_decision_points
decision_points_per_target_bot
decision_points_per_decision_kind
action_family_counts
unsupported_actions (+ reason別件数)
open_hand / closed_hand decision points
riichi / non_riichi decision points
shared_games / shared_game_participations
legal_action_sets_exactly_reconstructed (+ unsupported reason)
leakage_check_failures / replay_consistency_failures

decision_points_with_exact_opponent_truth
opponent_rows
concealed_size_consistency_failures
tile_conservation_failures
structural_wait_exact_rows (+ unsupported reason別件数)
structural_tenpai_exact_rows / structural_tenpai_true_rows
red_five_holding_rows

behavior_classification
hidden_state_classification
overall_outcome
coverage_limitations
```

## Parent handoff

技術的qualificationはtrainingのactivationではありません。結果は次へ引き渡すだけです。

```text
#45   Behavior-supervision evidenceを、将来のP8 source実験の判断材料にする
#36   Hidden-state-supervision evidenceを、optionalなfuture source qualificationとして記録する
      （active Stage 3 populationは変更しない）
#37 / #50   それぞれのactivation prerequisiteを満たすまでinformational
```

本Issueでは、Learned PolicyとHandBeliefの優先順位を決めず、downstream training childも作りません。
