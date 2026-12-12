"""新規Learning（lisjong-learning discard-v1）の半荘実行入口と開発比較（#630）。

仕様・運用は ``docs/learning-discard-development.md``。

```text
binding  lisjong-learningのclean checkoutをexact commitで束縛し、公開interface
         ``adapters.host`` だけをimportする。worker・モデルはSHA-256で束縛する
runner   AABB 6配置の半荘実行（A = Learning WorkerPolicy、B = 親Heuristic）、
         局単位record・Learning analysis・観測値の保存、保存物だけからのverify
```

局record・副指標・executorは ``heuristic_candidate_engine_aabb`` の部品を再利用し、
その契約・schemaは変更しない。正式評価・強さの判定ではない。
"""
