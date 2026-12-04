# 評価artifactのbinding確認表

lisbun/lisjong-project#137（C1）。評価artifactを生成・保存・結合・検証するコードで、
**期待値や照合対象を検証対象自身から作る循環検証**を防ぐための短い確認表。
新しいframeworkや汎用のmutation testingは導入しない。

## いつ使うか

評価artifactのwrite / read / join / verify / lockの経路を**新しく作る、または変更する**PRで使う。
実装時に確認し、self-review・独立レビューでも同じ表で確認する。
それ以外のPR（文書、無関係なrefactor等）では使わない。

## 確認項目

該当する項目について、それを検出するnegative fixtureを用意する。既存fixtureで足りる場合は再利用し、
新しく書かない。該当しない項目は、PR本文に理由を一言書けば十分とする。

| # | 確認すること | 典型的な見逃し | 参考fixture |
|---|---|---|---|
| 1 | **事前固定した独立の期待値と照合している**（実行前に決めたplan、lock、ledger等）。manifestやdigestを、渡された成果物から作ってそれと照合するだけになっていない | 成果物の一部だけを渡しても、自己申告と一致するので正常公開される（#597） | `test_missing_planned_hanchan_is_rejected` |
| 2 | 期待値に対する**欠落・余剰・重複・順序違い**を拒否する | 計画外の追加、同じidentityの重複を受け入れる | `test_unplanned_hanchan_is_rejected`、`test_plan_order_and_uniqueness_are_enforced`、`test_duplicate_hanchan_identity_is_rejected`、`test_extra_file_is_rejected` |
| 3 | **同じseed・keyを持つ別runの混入**を拒否する（結合する両側が同じ実行から来たことをbindしている） | seed・配置・局進行が偶然一致した別run・別Policyの結果を結合する（#599） | `test_results_from_another_run_with_the_same_seeds_are_rejected`、`test_capture_from_another_run_with_the_same_seeds_is_rejected` |
| 4 | **participant・factory・model artifact・実行環境**を、labelの転記ではなく、実際にloadしたもの・測定したものと照合している | 同じplanのままfactoryやweightを差し替えても通る（#599の残存P1） | `test_swapped_factories_under_the_same_plan_are_rejected_before_running`、`test_another_execution_environment_is_rejected_before_running`、`test_consistent_artifact_with_another_participant_is_rejected` |
| 5 | **改ざん**（payload、manifestのfield、件数）を読込時に拒否する。hashの一致だけで真正性を証明したことにしない | 署名のないhashを、内容と一緒に差し替えられる | `test_tampered_payload_is_rejected`、`test_tampered_manifest_field_is_rejected`、`test_manifest_plan_mismatch_is_rejected_on_read` |
| 6 | **STOP・失敗時に成果物を公開しない**（staging、部分出力、既存出力の上書きを含む） | 失敗後に部分的な出力が正規の保存先に残る | `test_missing_planned_hanchan_is_rejected`（保存先・一時directoryが残らない）、`test_swapped_factories_under_the_same_plan_are_rejected_before_running`（実行前に止まり保存先を作らない）、`test_existing_destination_is_not_overwritten` |

参考fixtureは`tests/test_lisjong_engine_live_draw_capture.py`（#597）と
`tests/test_draw_correction.py`（#599）にある。

## 記録

PR本文に、適用した項目の番号と、該当しない項目の理由を短く書く。
独立レビューのbinding関連の指摘は、該当PRで観察する（lisbun/lisjong-project#137）。
この表への適合は、独立semantic reviewを省略する根拠にはならない。
