"""実RiichiEnvを使うserial / spawned-parallel comparison integration test。

ここではPolicyの強さを評価しない。Arenaが実際に

    lisjong-arena -> lisjong -> RiichiEnv

の経路で異なる2 Policyを比較でき、fixed seedとseat rotationのもとでserialと
spawned parallel executionが同じraw result / metricsを再現することを確認する。

1 seedは4 rotations = 4半荘なので、real-boundary coverageはserial 1回と
parallel 1回へ集約する。same-seed execution substrate自体の再現性は
``test_lisjong_engine_hanchan_integration.DeterminismTest``、worker-count forwardingや
spawn semantics / canonical orderingはfocused lower-level testsが独立に固定する。
``UkeirePolicy``はdiscard候補ごとに多数の向聴数計算を行い実行時間が大きいため、
ここには含めない。環境差でflakyになる厳密なwall-clock thresholdも設けない。
"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from lisjong.policies import MinimalPolicy, ShantenPolicy

from lisjong_arena import (
    ComparisonPlan,
    PolicySpec,
    load_comparison_artifact,
    run_comparison,
    run_comparison_parallel,
    save_comparison_artifact,
)
from lisjong_arena.comparison import ROTATION_COUNT

_SEED = 12345


class ComparisonIntegrationTest(unittest.TestCase):
    def test_real_serial_and_spawned_parallel_comparison_agree(self) -> None:
        plan = ComparisonPlan(
            policy_a=PolicySpec(identity="minimal", factory=MinimalPolicy),
            policy_b=PolicySpec(identity="shanten", factory=ShantenPolicy),
            seeds=(_SEED,),
        )

        serial = run_comparison(plan)
        parallel = run_comparison_parallel(plan, max_workers=4)

        self.assertEqual(serial.seat_results, parallel.seat_results)
        self.assertEqual(serial.metrics_a, parallel.metrics_a)
        self.assertEqual(serial.metrics_b, parallel.metrics_b)

        for result in (serial, parallel):
            self.assertEqual(len(result.seat_results), 4 * ROTATION_COUNT)
            self.assertEqual(
                [seat_result.rotation for seat_result in result.seat_results],
                [rotation for rotation in range(ROTATION_COUNT) for _ in range(4)],
            )
            self.assertTrue(
                all(seat_result.seed == _SEED for seat_result in result.seat_results)
            )
            self.assertTrue(
                all(
                    seat_result.game_mode == "4p-red-half"
                    for seat_result in result.seat_results
                )
            )

        for metrics in (serial.metrics_a, serial.metrics_b):
            with self.subTest(identity=metrics.policy_identity):
                self.assertEqual(metrics.game_count, ROTATION_COUNT)
                self.assertEqual(metrics.seat_result_count, 2 * ROTATION_COUNT)
                self.assertEqual(
                    metrics.first_count
                    + metrics.second_count
                    + metrics.third_count
                    + metrics.fourth_count,
                    metrics.seat_result_count,
                )

        self.assertEqual(serial.metrics_a.policy_identity, "minimal")
        self.assertEqual(serial.metrics_b.policy_identity, "shanten")
        self.assertEqual(
            serial.metrics_a.average_rank + serial.metrics_b.average_rank,
            5.0,
        )
        self.assertEqual(
            serial.metrics_a.average_score + serial.metrics_b.average_score,
            50_000.0,
        )

        with TemporaryDirectory() as directory:
            path = Path(directory) / "comparison.json"
            save_comparison_artifact(serial, path)
            artifact = load_comparison_artifact(path)

        self.assertEqual(artifact.seat_results, serial.seat_results)
        self.assertEqual(artifact.metrics_a, serial.metrics_a)
        self.assertEqual(artifact.metrics_b, serial.metrics_b)
        self.assertEqual(artifact.provenance.execution_environment, "riichienv")
        # `pyproject.toml`のcurrent lisjong pinをそのまま固定する。Arena #219で
        # MechanismRiichiDefenseYakuhaiCallPolicyを含むrevisionへ、Arena #252で
        # exact #169/#170 progression generationへ、Arena #256でlisjong #172の
        # supported offensive-efficiency diagnostic seamを含むrevisionへ、Arena #263で
        # lisjong #174 targeted honor-release generationを含むrevisionへ、Arena #297で
        # exact Champion + HandValue-v2 compositionを含むrevisionへ、Arena #359で
        # L0.3 focal exploration selector / outcome source consumerを含む
        # revisionへ、Arena #375でlisjong #199 PlacementAwareSpeedCallPolicyを
        # 含むrevisionへ、Arena #400でlisjong #217 Rust shanten wheel build元の
        # revisionへ、Arena #409でlisjong #225（0004構造評価の一括native化）の
        # revisionへ、Arena #423でlisjong #231（最新Belief-paijia統合候補）の
        # revisionへ、Arena #476でlisjong #288（聴牌PUSH/FOLDの対比較source契約）の
        # revisionへ、Arena #493でlisjong #305（PolicyInputの保存形式v2）の
        # revisionへ、さらにlisjong #307/#309（source readerと派生sourceのv2）の
        # revisionへ、Arena #503でlisjong #312（確定安全牌の候補Policy）の
        # revisionへ、Arena #507でlisjong #316/#317（L2aの合成Policy）の
        # revisionへ、Arena #520でlisjong #330（同点数牌paijia候補）の
        # revisionへ、Arena #524でlisjong #343（単独副露者genbutsu候補）の
        # revisionへ、Arena #531でlisjong #346（Rust必須化）のrevisionへ、
        # Arena #534でlisjong #350（鳴き採用・直後打牌の解析API）のrevisionへ、
        # Arena #540でlisjong #352（リーチ判断の特徴API）のrevisionへ、
        # Arena #542でlisjong #354（特徴API v2）のrevisionへ、
        # Arena #544でlisjong #357（R1 wrapper）のrevisionへ、
        # Arena #548でlisjong #360（R1学習）のrevisionへ、
        # Arena #553でlisjong #363（P1 wrapper）のrevisionへ、
        # Arena #556でlisjong #366（P1学習）のrevisionへ、
        # Arena #591でlisjong #377（リーチ下1向聴の押し引き候補）を含むrevisionへ、
        # Arena #598でlisjong #391（通常ツモ補正のV1・p・単位補正）を含むrevisionへ、
        # Arena #621でlisjong #387（オーラスの着順変化による押し引き候補）を含むrevisionへ更新した。
        # Issue #196のdiagnosticsが固定する
        # `OPEN_HAND_DIAGNOSTIC_LISJONG_REVISION`はcurrent pinではなく完了済み
        # runのlocked evidence boundaryであり、ここでは追随しない。
        self.assertEqual(
            artifact.provenance.lisjong_revision,
            "c0bf758d30696296839d67bad9ad4b95b4385651",
        )


if __name__ == "__main__":
    unittest.main()
