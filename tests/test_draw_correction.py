"""通常ツモ補正のplan・paired producer・射影・join・κの推定と凍結・分析（#598）。

実engineで、fixture用のplan（TRAIN 2 seed block、EVAL 1 seed block、A = ShantenPolicy、
B = MinimalPolicy）をpaired producerで実行し、同じseedを別のparticipantで実行した
paired artifactを「別の実行」として使う。κの規則と分析の算術は手計算できる合成値で固定する。
"""

import copy
import dataclasses
import hashlib
import json
import shutil
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from lisjong.draw_correction import draw_probabilities, unit_draw_corrections
from lisjong.policies import MinimalPolicy, ShantenPolicy

import lisjong_arena.draw_correction.join as join_module
from lisjong_arena.draw_correction import paired_run
from lisjong_arena.draw_correction import participants as participant_binding
from lisjong_arena.draw_correction.analysis import (
    CI_ESTABLISHED,
    CI_NOT_ESTABLISHED,
    R_ESTABLISHED,
    R_NOT_ESTABLISHED,
    analyze_correction,
    summarize_blocks,
)
from lisjong_arena.draw_correction.join import (
    BlockContrast,
    DrawCorrectionJoinError,
    join_paired,
)
from lisjong_arena.draw_correction.kappa import (
    BRANCH_INSUFFICIENT,
    BRANCH_NON_POSITIVE,
    BRANCH_RATIO,
    BRANCH_ZERO_VARIANCE,
    ESTABLISHED,
    NOT_ESTABLISHED,
    DrawCorrectionKappaError,
    estimate_kappa,
    freeze_kappa,
    kappa_rule,
    read_frozen_kappa,
    sample_covariance,
)
from lisjong_arena.draw_correction.paired_run import (
    RESULTS_FILENAME,
    PairedRunError,
    PairedSplitReceipt,
    produce_paired_split,
    read_paired_split,
    verify_paired_split,
)
from lisjong_arena.draw_correction.participants import (
    KIND_CONSTRUCTOR,
    KIND_LOADER,
    ParticipantBindingError,
    ParticipantSource,
    binding_from_source,
    require_participants,
)
from lisjong_arena.draw_correction.plan import (
    EVAL,
    TRAIN,
    DrawCorrectionPlanError,
    read_plan,
    write_plan,
)
from lisjong_arena.draw_correction.projection import (
    DrawProjectionError,
    project_pre_draw,
    project_record,
    tile_category,
)
from lisjong_arena.learning_candidate_engine_aabb.statistics import block_rank_totals

_TRAIN_SEEDS = (598101, 598102)
_EVAL_SEEDS = (598103,)
_REVISIONS = {"arena": "a" * 40, "engine": "e" * 40, "lisjong": "1" * 40}


def _constructor(policy_class, identity):
    return {
        "artifacts": {},
        "factory": f"{policy_class.__module__}:{policy_class.__qualname__}",
        "kind": KIND_CONSTRUCTOR,
        "policy_identity": identity,
    }


_SHANTEN = _constructor(ShantenPolicy, "shanten-policy@test")
_MINIMAL = _constructor(MinimalPolicy, "minimal-policy@test")
_PARTICIPANTS = {"candidate": _SHANTEN, "incumbent": _MINIMAL}
_SWAPPED = {"candidate": _MINIMAL, "incumbent": _SHANTEN}
_SOURCES = {
    "candidate": ParticipantSource(ShantenPolicy),
    "incumbent": ParticipantSource(MinimalPolicy),
}
_SWAPPED_SOURCES = {
    "candidate": ParticipantSource(MinimalPolicy),
    "incumbent": ParticipantSource(ShantenPolicy),
}


def load_weighted_minimal(weights):
    """fixture用のloader（artifactのbytesはbindingのSHA-256にだけ使う）。"""
    Path(weights).read_bytes()
    return MinimalPolicy


def _measured(revisions=_REVISIONS):
    return patch.object(
        participant_binding, "measure_environment", return_value=dict(revisions)
    )


_ROOT = None
_STATE = {}


def setUpModule():
    """fixture planの全splitを1回だけ実行する（module内の全testで共有する）。"""
    global _ROOT
    _ROOT = tempfile.TemporaryDirectory()
    root = Path(_ROOT.name)
    plan = write_plan(
        root / "plan.json",
        participants=_PARTICIPANTS,
        revisions=_REVISIONS,
        minimum_blocks=2,
        train_seeds=_TRAIN_SEEDS,
        evaluation_seeds=_EVAL_SEEDS,
    )
    other = write_plan(
        root / "other-plan.json",
        participants=_SWAPPED,
        revisions=_REVISIONS,
        minimum_blocks=2,
        train_seeds=(598901,),
        evaluation_seeds=_EVAL_SEEDS,
    )
    _STATE["plan"] = plan
    _STATE["other_plan"] = other
    real_capture = paired_run.capture_live_draw_hanchan
    recorded = {}

    def record(policies, *, seed, placement, on_selector_call):
        seats = []

        def selector_call(seat):
            seats.append(seat)
            on_selector_call(seat)

        result = real_capture(
            policies, seed=seed, placement=placement, on_selector_call=selector_call
        )
        recorded[(seed, placement)] = (result, tuple(seats))
        return result

    for name, target_plan, role, sources in (
        ("train", plan, TRAIN, _SOURCES),
        ("eval", plan, EVAL, _SOURCES),
        ("other_eval", other, EVAL, _SWAPPED_SOURCES),
    ):
        # fixtureの実行環境は、planのダミーrevisionを測ったことにする（testだけのpatch）
        # EVALの半荘は、後のtestで対局せずに再生するため記録する
        capture = record if name == "eval" else real_capture
        with (
            _measured(),
            patch.object(paired_run, "capture_live_draw_hanchan", capture),
        ):
            _STATE[f"receipt_{name}"] = produce_paired_split(
                root / name,
                target_plan,
                role,
                participants=sources,
                access="test-only",
                retention="test-only",
            )
        # producerは受領記録だけを返す。中身は明示的に読み戻す
        _STATE[name] = read_paired_split(root / name, target_plan)
    _STATE["recorded_eval"] = recorded
    _STATE["frozen"] = freeze_kappa(
        root / "kappa.json", plan_path=root / "plan.json", train_path=root / "train"
    )


def tearDownModule():
    _ROOT.cleanup()


def _root() -> Path:
    return Path(_ROOT.name)


def _copy(name: str) -> Path:
    target = Path(tempfile.mkdtemp(dir=_root())) / name
    shutil.copytree(_root() / name, target)
    return target


def _assert_rejected(target, plan, regex=None):
    """materializeする読込とstream検査の両方が拒否することを確かめる。"""
    for read in (read_paired_split, verify_paired_split):
        with unittest.TestCase().assertRaisesRegex(PairedRunError, regex or ""):
            read(target, plan)


class PlanTest(unittest.TestCase):
    def test_round_trip_and_identity(self):
        plan = read_plan(_root() / "plan.json")
        self.assertEqual(plan, _STATE["plan"])
        self.assertEqual(plan.train_seeds, _TRAIN_SEEDS)
        self.assertEqual(plan.evaluation_seeds, _EVAL_SEEDS)
        self.assertNotEqual(plan.sha256, _STATE["other_plan"].sha256)

    def test_write_once(self):
        with self.assertRaises(FileExistsError):
            write_plan(
                _root() / "plan.json",
                participants=_PARTICIPANTS,
                revisions=_REVISIONS,
                minimum_blocks=2,
                train_seeds=_TRAIN_SEEDS,
                evaluation_seeds=_EVAL_SEEDS,
            )

    def test_invalid_plans_are_rejected(self):
        base = dict(
            participants=_PARTICIPANTS,
            revisions=_REVISIONS,
            minimum_blocks=2,
            train_seeds=[1, 2],
            evaluation_seeds=[3],
        )
        cases = {
            "overlap": {"evaluation_seeds": [2, 3]},
            "duplicate": {"train_seeds": [1, 1]},
            "empty": {"evaluation_seeds": []},
            "same_participants": {
                "participants": {"candidate": _SHANTEN, "incumbent": _SHANTEN}
            },
            "label_only_participant": {
                "participants": {"candidate": "shanten", "incumbent": _MINIMAL}
            },
            "constructor_with_artifacts": {
                "participants": {
                    "candidate": {**_SHANTEN, "artifacts": {"w": "0" * 64}},
                    "incumbent": _MINIMAL,
                }
            },
            "bad_revision": {"revisions": {**_REVISIONS, "engine": "short"}},
            "minimum": {"minimum_blocks": 1},
        }
        for name, change in cases.items():
            with self.subTest(case=name), tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(DrawCorrectionPlanError):
                    write_plan(Path(directory) / "plan.json", **{**base, **change})

    def test_non_canonical_plan_bytes_are_rejected(self):
        path = _root() / "crlf-plan.json"
        text = (_root() / "plan.json").read_bytes().replace(b"\n", b"\r\n")
        path.write_bytes(text)
        with self.assertRaises(DrawCorrectionPlanError):
            read_plan(path)


class PairedRunTest(unittest.TestCase):
    def test_read_back_matches_the_plan(self):
        split = read_paired_split(_root() / "train", _STATE["plan"])
        self.assertEqual(split.role, TRAIN)
        self.assertEqual(split.seeds, _TRAIN_SEEDS)
        self.assertEqual(len(split.rows), 12)

    def test_write_once(self):
        with self.assertRaises(FileExistsError):
            produce_paired_split(
                _root() / "train",
                _STATE["plan"],
                TRAIN,
                participants=_SOURCES,
                access="test-only",
                retention="test-only",
            )

    def test_results_from_another_run_with_the_same_seeds_are_rejected(self):
        # 同じseed・全6配置・同じ局identityでも、別のparticipantで実行した有効な結果row
        target = _copy("eval")
        shutil.copyfile(
            _root() / "other_eval" / RESULTS_FILENAME, target / RESULTS_FILENAME
        )
        _assert_rejected(target, _STATE["plan"])

    def test_capture_from_another_run_with_the_same_seeds_is_rejected(self):
        target = _copy("eval")
        shutil.rmtree(target / "capture")
        shutil.copytree(_root() / "other_eval" / "capture", target / "capture")
        _assert_rejected(target, _STATE["plan"])

    def test_consistent_artifact_with_another_participant_is_rejected(self):
        # manifestのdigestまで書き直した「内部では整合した」artifactでも、
        # 結果rowのparticipantがplanと違えば拒否する
        target = _copy("eval")
        manifest_path = target / paired_run.PAIRED_MANIFEST_FILENAME
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        rows = [
            json.loads(line)
            for line in (target / RESULTS_FILENAME)
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        for row in rows:
            for seat in row["seats"]:
                if seat["role"] == "B":
                    seat["policy_identity"] = "another-policy@test"
        text = "".join(paired_run._line(row) for row in rows)
        (target / RESULTS_FILENAME).write_text(text, encoding="utf-8", newline="\n")
        data = text.encode("utf-8")
        manifest["results"].update(
            bytes=len(data), sha256=paired_run.sha256_bytes(data)
        )
        for entry, row in zip(manifest["hanchans"], rows, strict=True):
            entry["result_row_sha256"] = paired_run._digest_lines([row])
        manifest_path.write_text(
            paired_run.canonical_json_text(manifest), encoding="utf-8", newline="\n"
        )
        _assert_rejected(target, _STATE["plan"], "participant")

    def test_artifact_of_another_plan_is_rejected(self):
        _assert_rejected(_root() / "other_eval", _STATE["plan"])

    def test_tampered_manifest_field_is_rejected(self):
        for field, value in (
            ("role", TRAIN),
            ("seeds", list(_TRAIN_SEEDS)),
            ("revisions", {**_REVISIONS, "engine": "f" * 40}),
        ):
            with self.subTest(field=field):
                target = _copy("eval")
                path = target / paired_run.PAIRED_MANIFEST_FILENAME
                manifest = json.loads(path.read_text(encoding="utf-8"))
                manifest[field] = value
                path.write_text(
                    paired_run.canonical_json_text(manifest),
                    encoding="utf-8",
                    newline="\n",
                )
                _assert_rejected(target, _STATE["plan"])


# `231319e`の一括producer（逐次化の前）が同じfixtureから出したbytesのSHA-256（#605）
_PRE_STREAMING_SHA256 = {
    "train": {
        "paired-manifest.json": "1f839bceee1bc5895c13fb374c80b9e2a1e138b06db8b96c0c58878827e7b350",
        "results.jsonl": "1756f28cb014d674f677f702599097eaa26f23e84fb3ec5aff0995489f563f51",
        "capture/manifest.json": "6a1fa2a02dca4fd7fd4fa9d75343302488d71c8de8bff4cd2e9aa23e501f7b18",
        "capture/live-draws.jsonl": "6f5755119d619a1284ee80ffb19dcfdb11f63805a49eb0876a1ab5529c0f51b0",
    },
    "eval": {
        "paired-manifest.json": "a10fc24eacf50ea614f371498544e2532eacb7cad7a600d47aadff9bb922c0d3",
        "results.jsonl": "dfd76df421b41db27914e44373df5d69ea9ea825921053cbdf3f364760d69c65",
        "capture/manifest.json": "466aa3ee5ae0031291430747b01010f5ebd3b0dcb748a9d76d8b32f1d2079f16",
        "capture/live-draws.jsonl": "54e613397c8da10bd5ff74300da5c096c71cd339c8d20c5ca793137679315946",
    },
    "other_eval": {
        "paired-manifest.json": "763a5e1ac004fec14ab246aac9c789e3baefadf028239971b40e719a3a1ada51",
        "results.jsonl": "b70ec9c9be62b794ece478a6597f8383d096be81151277e5c35d08aa00484a28",
        "capture/manifest.json": "93246e5092e93d668fb4e66ecc20cdc8e2e7fc5bf8c7b9376efe08e4f0679fbc",
        "capture/live-draws.jsonl": "f23a6894620ba2421d407e0353e933fb8c7e8f5500547745acd059d70a9ddc4d",
    },
}
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
_ARTIFACT_FILES = tuple(_PRE_STREAMING_SHA256["eval"])


def _plan_of(name):
    return _STATE["other_plan"] if name == "other_eval" else _STATE["plan"]


def _replay_eval(destination, on_call=None):
    """記録したEVALの半荘を対局せずに再生して、producerを実行する。"""
    calls = []

    def replay(policies, *, seed, placement, on_selector_call):
        calls.append((seed, placement))
        if on_call is not None:
            on_call(len(calls), destination)
        result, seats = _STATE["recorded_eval"][(seed, placement)]
        for seat in seats:
            on_selector_call(seat)
        return result

    with _measured(), patch.object(paired_run, "capture_live_draw_hanchan", replay):
        return produce_paired_split(
            destination,
            _STATE["plan"],
            EVAL,
            participants=_SOURCES,
            access="test-only",
            retention="test-only",
        )


def _drop_capture_rows(target, index):
    """index番目の半荘のcapture行を全て除き、件数・digestを整合させる（0行の半荘）。"""
    capture_dir = target / "capture"
    capture_manifest = json.loads(
        (capture_dir / "manifest.json").read_text(encoding="utf-8")
    )
    entry = capture_manifest["hanchans"][index]
    key = (entry["seed"], entry["placement"])
    for item in entry["rounds"]:
        item["live_draw_count"] = 0
    lines = (capture_dir / "live-draws.jsonl").read_bytes().splitlines(keepends=True)
    kept = [
        line
        for line in lines
        if (
            json.loads(line)["identity"]["seed"],
            json.loads(line)["identity"]["placement"],
        )
        != key
    ]
    data = b"".join(kept)
    (capture_dir / "live-draws.jsonl").write_bytes(data)
    capture_manifest["payload"].update(
        bytes=len(data), rows=len(kept), sha256=paired_run.sha256_bytes(data)
    )
    capture_bytes = paired_run.canonical_json_text(capture_manifest).encode("utf-8")
    (capture_dir / "manifest.json").write_bytes(capture_bytes)
    path = target / paired_run.PAIRED_MANIFEST_FILENAME
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["capture"].update(
        manifest_sha256=paired_run.sha256_bytes(capture_bytes),
        payload_sha256=capture_manifest["payload"]["sha256"],
    )
    return path, manifest


class StreamingProducerTest(unittest.TestCase):
    """半荘ごとの逐次書き出し（#605）: 保存bytes・受領記録・失敗時の非公開・競合。"""

    def test_artifact_bytes_match_the_pre_streaming_producer(self):
        for name, files in _PRE_STREAMING_SHA256.items():
            for relative, expected in files.items():
                with self.subTest(split=name, file=relative):
                    data = (_root() / name / relative).read_bytes()
                    self.assertEqual(hashlib.sha256(data).hexdigest(), expected)

    def test_receipt_is_the_stream_verification_of_the_published_artifact(self):
        for name in ("train", "eval", "other_eval"):
            with self.subTest(split=name):
                receipt = _STATE[f"receipt_{name}"]
                split = _STATE[name]
                source = _root() / name
                self.assertIsInstance(receipt, PairedSplitReceipt)
                self.assertEqual(receipt, verify_paired_split(source, _plan_of(name)))
                self.assertEqual(receipt.manifest_sha256, split.manifest_sha256)
                self.assertEqual(receipt.capture_rows, len(split.capture.records))
                self.assertEqual(receipt.hanchans, len(split.rows))
                self.assertEqual(
                    receipt.results_sha256,
                    hashlib.sha256(
                        (source / RESULTS_FILENAME).read_bytes()
                    ).hexdigest(),
                )

    def test_replayed_run_writes_the_same_bytes(self):
        destination = Path(tempfile.mkdtemp(dir=_root())) / "replay"
        receipt = _replay_eval(destination)
        self.assertEqual(receipt, _STATE["receipt_eval"])
        for relative in _ARTIFACT_FILES:
            with self.subTest(file=relative):
                self.assertEqual(
                    (destination / relative).read_bytes(),
                    (_root() / "eval" / relative).read_bytes(),
                )

    def test_failure_during_the_run_publishes_nothing(self):
        parent = Path(tempfile.mkdtemp(dir=_root()))

        def fail(call, destination):
            if call == 4:
                raise RuntimeError("hanchan failed")

        with self.assertRaisesRegex(RuntimeError, "hanchan failed"):
            _replay_eval(parent / "run", fail)
        self.assertEqual(list(parent.iterdir()), [])

    def test_results_open_failure_closes_the_capture_before_cleanup(self):
        parent = Path(tempfile.mkdtemp(dir=_root()))
        seen = []

        class Stream(paired_run.LiveDrawCaptureStream):
            def close(self):
                super().close()
                # (payloadが閉じたか, stagingがまだcleanupされていないか)
                seen.append((self._payload._stream.closed, self._directory.is_dir()))

        def refuse(path):
            raise OSError(28, "No space left on device")

        with (
            patch.object(paired_run, "LiveDrawCaptureStream", Stream),
            patch.object(paired_run, "_ResultsWriter", refuse),
        ):
            with self.assertRaises(OSError) as raised:
                _replay_eval(parent / "run")
        self.assertEqual(raised.exception.errno, 28)
        self.assertEqual(seen, [(True, True)])
        self.assertEqual(list(parent.iterdir()), [])

    def test_a_close_failure_still_closes_the_other_file_and_publishes_nothing(self):
        for failing in ("stream", "results"):
            for during_run in (False, True):
                with self.subTest(failing=failing, during_run=during_run):
                    parent = Path(tempfile.mkdtemp(dir=_root()))
                    closed = {}

                    class Stream(paired_run.LiveDrawCaptureStream):
                        def close(self, failing=failing):
                            super().close()
                            closed["stream"] = (
                                self._payload._stream.closed,
                                self._directory.is_dir(),
                            )
                            if failing == "stream":
                                raise OSError("simulated close failure")

                    class Results(paired_run._ResultsWriter):
                        def __init__(self, path):
                            super().__init__(path)
                            self._path = path

                        def close(self, failing=failing):
                            super().close()
                            closed["results"] = (
                                self._stream.closed,
                                self._path.parent.is_dir(),
                            )
                            if failing == "results":
                                raise OSError("simulated close failure")

                    def fail(call, destination, during_run=during_run):
                        if during_run and call == 4:
                            raise RuntimeError("hanchan failed")

                    with (
                        patch.object(paired_run, "LiveDrawCaptureStream", Stream),
                        patch.object(paired_run, "_ResultsWriter", Results),
                    ):
                        with self.assertRaisesRegex(
                            OSError, "simulated close failure"
                        ) as raised:
                            _replay_eval(parent / "run", fail)
                    self.assertEqual(
                        closed, {"stream": (True, True), "results": (True, True)}
                    )
                    if during_run:
                        # 元の失敗は隠さず、例外の連鎖に残る。
                        self.assertIsInstance(
                            raised.exception.__context__, RuntimeError
                        )
                    self.assertEqual(list(parent.iterdir()), [])

    def test_destination_created_during_the_run_is_not_replaced(self):
        for name, contents in (("empty", None), ("non_empty", b"existing")):
            with self.subTest(case=name):
                parent = Path(tempfile.mkdtemp(dir=_root()))

                def appear(call, destination, contents=contents):
                    if call == 3:
                        destination.mkdir()
                        if contents is not None:
                            (destination / "keep.txt").write_bytes(contents)

                with self.assertRaises(FileExistsError):
                    _replay_eval(parent / "run", appear)
                self.assertEqual([p.name for p in parent.iterdir()], ["run"])
                files = sorted(p.name for p in (parent / "run").iterdir())
                if contents is None:
                    self.assertEqual(files, [])
                else:
                    self.assertEqual(files, ["keep.txt"])
                    self.assertEqual(
                        (parent / "run" / "keep.txt").read_bytes(), contents
                    )

    def test_published_artifact_failing_verification_is_reported_and_kept(self):
        destination = Path(tempfile.mkdtemp(dir=_root())) / "run"
        real = paired_run.verify_paired_split
        calls = []

        def verify(source, plan):
            calls.append(Path(source))
            if Path(source) == destination:
                raise PairedRunError("simulated corruption")
            return real(source, plan)

        with patch.object(paired_run, "verify_paired_split", verify):
            with self.assertRaisesRegex(
                PairedRunError, "published paired artifact failed verification"
            ):
                _replay_eval(destination)
        self.assertEqual(len(calls), 2)
        self.assertNotEqual(calls[0], destination)
        self.assertTrue((destination / paired_run.PAIRED_MANIFEST_FILENAME).exists())

    def test_zero_row_hanchans_are_accepted_like_the_old_reader(self):
        for index in (0, 2, 5):
            with self.subTest(hanchan=index):
                target = _copy("eval")
                path, manifest = _drop_capture_rows(target, index)
                manifest["hanchans"][index]["capture_rows_sha256"] = _EMPTY_SHA256
                path.write_text(
                    paired_run.canonical_json_text(manifest),
                    encoding="utf-8",
                    newline="\n",
                )
                split = read_paired_split(target, _STATE["plan"])
                receipt = verify_paired_split(target, _STATE["plan"])
                self.assertEqual(receipt.manifest_sha256, split.manifest_sha256)
                self.assertEqual(receipt.capture_rows, len(split.capture.records))

    def test_zero_row_hanchan_with_a_stale_digest_is_rejected(self):
        target = _copy("eval")
        path, manifest = _drop_capture_rows(target, 2)
        path.write_text(
            paired_run.canonical_json_text(manifest), encoding="utf-8", newline="\n"
        )
        _assert_rejected(target, _STATE["plan"], "capture rows are not the paired run")

    def test_non_canonical_or_split_result_lines_are_rejected(self):
        for name, edit in (
            ("carriage_return", lambda line: line[:-1] + "\r\n"),
            ("line_separator", lambda line: line[:30] + "\u2028" + line[30:]),
            ("spaces", lambda line: json.dumps(json.loads(line)) + "\n"),
        ):
            with self.subTest(case=name):
                target = _copy("eval")
                lines = (
                    (target / RESULTS_FILENAME)
                    .read_text(encoding="utf-8")
                    .splitlines(keepends=True)
                )
                lines[1] = edit(lines[1])
                data = "".join(lines).encode("utf-8")
                (target / RESULTS_FILENAME).write_bytes(data)
                path = target / paired_run.PAIRED_MANIFEST_FILENAME
                manifest = json.loads(path.read_text(encoding="utf-8"))
                manifest["results"].update(
                    bytes=len(data), sha256=paired_run.sha256_bytes(data)
                )
                path.write_text(
                    paired_run.canonical_json_text(manifest),
                    encoding="utf-8",
                    newline="\n",
                )
                _assert_rejected(target, _STATE["plan"])


class ProjectionTest(unittest.TestCase):
    def test_tile_category_folds_copies_and_separates_red_fives(self):
        self.assertEqual(tile_category(16), 34)  # 赤5m（5mのcopy 0）
        self.assertEqual(tile_category(52), 35)  # 赤5p
        self.assertEqual(tile_category(88), 36)  # 赤5s
        self.assertEqual([tile_category(i) for i in (17, 18, 19)], [4, 4, 4])
        self.assertEqual(tile_category(0), 0)
        self.assertEqual(tile_category(135), 33)
        for bad in (-1, 136, True, 1.0):
            with self.subTest(bad=bad), self.assertRaises(DrawProjectionError):
                tile_category(bad)

    def test_projection_matches_board_and_realized_tile_is_in_support(self):
        called_seen = False
        for record in _STATE["train"].capture.records:
            projected = project_record(record)
            checkpoint = record.pre_draw["checkpoint"]
            drawer = record.pre_draw["current_seat"]
            self.assertEqual(projected.value.drawer_seat, drawer)
            self.assertEqual(
                projected.value.drawer_hand_counts,
                projected.probability.hand_counts[drawer],
            )
            # 鳴かれた河の牌は河から除き、副露の側で数える
            for seat_index, seat in enumerate(checkpoint["seats"]):
                uncalled = [
                    d["tile"] for d in seat["discards"] if d["called_by"] is None
                ]
                called_seen |= len(uncalled) != len(seat["discards"])
                self.assertEqual(
                    sum(projected.probability.uncalled_discard_counts[seat_index]),
                    len(uncalled),
                )
            support = draw_probabilities(projected.probability)
            self.assertIn(projected.realized_category, support)
        self.assertTrue(called_seen, "the fixture should contain a called discard")

    def test_projection_uses_pre_draw_only(self):
        record = _STATE["train"].capture.records[0]
        probability, value = project_pre_draw(record.pre_draw)
        self.assertEqual(project_record(record).probability, probability)
        self.assertEqual(project_record(record).value, value)
        with self.assertRaises(DrawProjectionError):
            project_record({"pre_draw": record.pre_draw})


class JoinTest(unittest.TestCase):
    def test_rank_contrast_and_correction_contrast_use_the_same_weights(self):
        split = _STATE["train"]
        joined = join_paired(split)
        self.assertEqual(
            (joined.role, joined.plan_sha256), (TRAIN, _STATE["plan"].sha256)
        )
        self.assertEqual(joined.seeds, _TRAIN_SEEDS)
        ranks = block_rank_totals(list(split.rows))
        for block, rank in zip(joined.blocks, ranks, strict=True):
            self.assertEqual(block.d, Fraction(rank["difference_ranks"], 12))

        # 手で再計算（最初のblock）: 席ごとの Σ_t c_t を role へ割り当て、(X_B − X_A) / 12
        seed = _TRAIN_SEEDS[0]
        totals = {"A": Fraction(0), "B": Fraction(0)}
        for row in split.rows[:6]:
            seat_sums = [Fraction(0)] * 4
            for record in split.capture.records:
                if (record.identity["seed"], record.identity["placement"]) != (
                    seed,
                    row["placement"],
                ):
                    continue
                projected = project_record(record)
                c = unit_draw_corrections(
                    projected.probability, projected.value, projected.realized_category
                )
                seat_sums = [a + b for a, b in zip(seat_sums, c, strict=True)]
            for seat, assignment in enumerate(row["seats"]):
                totals[assignment["role"]] += seat_sums[seat]
        self.assertEqual(joined.blocks[0].x, (totals["B"] - totals["A"]) / 12)
        self.assertNotEqual(joined.blocks[0].x, 0)

    def test_placement_weights_and_sign(self):
        # 全ツモで seat 0 にだけ +1 の補正 -> seat 0 の role は A,A,A,B,B,B
        split = _STATE["eval"]
        with patch.object(
            join_module, "unit_draw_corrections", return_value=(1, 0, 0, 0)
        ):
            (block,) = join_paired(split).blocks
        draws = [0] * 6
        for record in split.capture.records:
            draws[record.identity["placement"]] += 1
        self.assertEqual(block.x, Fraction(sum(draws[3:]) - sum(draws[:3]), 12))

    def test_zero_value_gives_zero_contrast(self):
        with patch.object(
            join_module, "unit_draw_corrections", return_value=(0, 0, 0, 0)
        ):
            (block,) = join_paired(_STATE["eval"]).blocks
        self.assertEqual(block.x, 0)

    def test_join_requires_a_paired_split(self):
        with self.assertRaises(DrawCorrectionJoinError):
            join_paired(_STATE["eval"].capture)

    def test_incomplete_or_mismatched_inputs_are_rejected(self):
        # 公開入口の手前の内部照合（paired artifactの読込を通った後の防御）
        split = _STATE["eval"]
        artifact, rows = split.capture, list(split.rows)
        partial = json.loads(json.dumps(artifact.manifest))
        partial["plan"] = partial["plan"][:5]
        records = list(artifact.records)
        pre_draw = json.loads(json.dumps(records[0].pre_draw))
        pre_draw["checkpoint"]["dealer_seat"] = (
            pre_draw["checkpoint"]["dealer_seat"] + 1
        ) % 4
        records[0] = dataclasses.replace(records[0], pre_draw=pre_draw)
        extra_round = json.loads(json.dumps(artifact.manifest))
        extra_round["hanchans"][0]["rounds"].append(
            {"live_draw_count": 0, "rinshan_draw_count": 0, "round_ordinal": 99}
        )
        cases = {
            "missing_placement": (
                dataclasses.replace(artifact, manifest=partial),
                rows,
            ),
            "extra_row": (artifact, [*rows, rows[0]]),
            "reordered": (artifact, [rows[1], rows[0], *rows[2:]]),
            "dealer": (dataclasses.replace(artifact, records=tuple(records)), rows),
            "round_count": (dataclasses.replace(artifact, manifest=extra_round), rows),
        }
        for name, (case_artifact, case_rows) in cases.items():
            with self.subTest(case=name), self.assertRaises(DrawCorrectionJoinError):
                join_module._join_blocks(case_artifact, case_rows)


class ParticipantGateTest(unittest.TestCase):
    """実際に使うfactory・artifact・実行環境がplanと一致しなければ1半荘も実行しない。"""

    def _produce(self, role=EVAL, sources=_SOURCES, revisions=_REVISIONS):
        destination = Path(tempfile.mkdtemp(dir=_root())) / "run"
        with (
            _measured(revisions),
            patch.object(
                paired_run,
                "capture_live_draw_hanchan",
                side_effect=AssertionError("no hanchan may run"),
            ) as runner,
        ):
            with self.assertRaises(ParticipantBindingError):
                produce_paired_split(
                    destination,
                    _STATE["plan"],
                    role,
                    participants=sources,
                    access="test-only",
                    retention="test-only",
                )
        runner.assert_not_called()
        self.assertFalse(destination.exists())

    def test_swapped_factories_under_the_same_plan_are_rejected_before_running(self):
        # 同じplan・同じrole / seedで、factoryだけを取り違えた場合（TRAINは正しく実行済み）
        self._produce(EVAL, _SWAPPED_SOURCES)
        self._produce(TRAIN, _SWAPPED_SOURCES)

    def test_another_execution_environment_is_rejected_before_running(self):
        for name in ("arena", "engine", "lisjong"):
            with self.subTest(revision=name):
                self._produce(revisions={**_REVISIONS, name: "f" * 40})

    def test_other_factory_shapes_are_rejected(self):
        for sources in (
            {
                "candidate": ParticipantSource(lambda: ShantenPolicy()),
                "incumbent": _SOURCES["incumbent"],
            },
            {"candidate": _SOURCES["candidate"]},
            {"candidate": ShantenPolicy, "incumbent": MinimalPolicy},
        ):
            with self.assertRaises(ParticipantBindingError):
                require_participants(_PARTICIPANTS, sources)

    def test_measure_environment_reads_installed_revisions(self):
        import _lisjong_native

        with patch(
            "lisjong_arena._execution_safety.require_clean_arena_head",
            return_value="b" * 40,
        ):
            measured = participant_binding.measure_environment()
        self.assertEqual(set(measured), {"arena", "engine", "lisjong"})
        self.assertEqual(measured["arena"], "b" * 40)
        self.assertEqual(measured["lisjong"], _lisjong_native.SOURCE_REVISION)
        self.assertRegex(measured["engine"], r"^[0-9a-f]{40}$")

    def test_loader_artifacts_are_bound_by_their_bytes(self):
        directory = Path(tempfile.mkdtemp(dir=_root()))
        (directory / "w1.bin").write_bytes(b"weights-1")
        (directory / "w2.bin").write_bytes(b"weights-2")
        source = ParticipantSource(
            load_weighted_minimal, {"weights": directory / "w1.bin"}
        )
        binding = binding_from_source(
            source, policy_identity="loaded@test", kind=KIND_LOADER
        )
        self.assertEqual(binding["factory"], f"{__name__}:load_weighted_minimal")
        plan_bindings = {"candidate": binding, "incumbent": _MINIMAL}
        makers = require_participants(
            plan_bindings, {"candidate": source, "incumbent": _SOURCES["incumbent"]}
        )
        self.assertIsInstance(makers["candidate"](), MinimalPolicy)
        # 同じloaderで別のweightsを渡した場合（モデル重みの取り違え）
        wrong = ParticipantSource(
            load_weighted_minimal, {"weights": directory / "w2.bin"}
        )
        with self.assertRaisesRegex(ParticipantBindingError, "artifacts"):
            require_participants(
                plan_bindings, {"candidate": wrong, "incumbent": _SOURCES["incumbent"]}
            )


class KappaRuleTest(unittest.TestCase):
    def test_rule_branches(self):
        # D = (1, 2, 3)、X = (1, 1, 4): Cov = 3/2、Var(X) = 3 -> κ = 1/2
        ds = [Fraction(v) for v in (1, 2, 3)]
        xs = [Fraction(v) for v in (1, 1, 4)]
        covariance, variance = sample_covariance(ds, xs), sample_covariance(xs, xs)
        self.assertEqual((covariance, variance), (Fraction(3, 2), 3))
        self.assertEqual(
            kappa_rule(3, 2, covariance, variance),
            (Fraction(1, 2), ESTABLISHED, BRANCH_RATIO),
        )
        self.assertEqual(
            kappa_rule(3, 2, Fraction(-1), Fraction(1)),
            (0, ESTABLISHED, BRANCH_NON_POSITIVE),
        )
        self.assertEqual(
            kappa_rule(3, 2, Fraction(0), Fraction(0)),
            (0, NOT_ESTABLISHED, BRANCH_ZERO_VARIANCE),
        )
        self.assertEqual(
            kappa_rule(3, 4, covariance, variance),
            (0, NOT_ESTABLISHED, BRANCH_INSUFFICIENT),
        )
        self.assertEqual(
            kappa_rule(1, 2, None, None), (0, NOT_ESTABLISHED, BRANCH_INSUFFICIENT)
        )


class KappaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._joined_train = join_paired(_STATE["train"])

    def setUp(self):
        self.plan = _STATE["plan"]
        # JoinedBlocks は frozen でも value_definition は可変なので各 test に複製する。
        self.train = copy.deepcopy(self._joined_train)
        self.directory = Path(tempfile.mkdtemp(dir=_root()))

    def test_estimate_uses_plan_minimum_and_train_blocks(self):
        estimate = estimate_kappa(self.plan, self.train)
        self.assertEqual((estimate.k, estimate.minimum_blocks), (2, 2))
        ds = [block.d for block in self.train.blocks]
        xs = [block.x for block in self.train.blocks]
        self.assertEqual(
            (estimate.kappa, estimate.status, estimate.branch),
            kappa_rule(2, 2, sample_covariance(ds, xs), sample_covariance(xs, xs)),
        )

    def test_role_plan_and_seed_mismatches_are_rejected(self):
        evaluation = join_paired(_STATE["eval"])
        other = join_paired(_STATE["other_eval"])
        cases = {
            "evaluation_as_train": (self.plan, evaluation),
            "another_plan": (self.plan, other),
            "seed_subset": (
                self.plan,
                dataclasses.replace(self.train, blocks=self.train.blocks[:1]),
            ),
            "plan_of_other": (_STATE["other_plan"], self.train),
        }
        for name, (plan, blocks) in cases.items():
            with self.subTest(case=name), self.assertRaises(DrawCorrectionKappaError):
                estimate_kappa(plan, blocks)

    def test_non_finite_or_inexact_values_are_rejected(self):
        for bad in (float("nan"), float("inf"), 0.5):
            blocks = (
                dataclasses.replace(self.train.blocks[0], x=bad),
                self.train.blocks[1],
            )
            with self.subTest(bad=bad), self.assertRaises(DrawCorrectionKappaError):
                estimate_kappa(
                    self.plan, dataclasses.replace(self.train, blocks=blocks)
                )

    def test_freeze_reads_plan_and_train_files(self):
        frozen = _STATE["frozen"]
        # 凍結値は、TRAINのpaired filesを読み戻してjoin・推定した値と一致する
        expected = estimate_kappa(
            self.plan, join_paired(read_paired_split(_root() / "train", self.plan))
        )
        self.assertEqual(frozen.estimate, expected)
        self.assertEqual(frozen.train_seeds, _TRAIN_SEEDS)
        self.assertEqual(
            frozen.train_paired_manifest_sha256, _STATE["train"].manifest_sha256
        )
        again = read_frozen_kappa(
            _root() / "kappa.json", self.plan, expected_sha256=frozen.sha256
        )
        self.assertEqual(again, frozen)
        with self.assertRaises(DrawCorrectionKappaError):
            read_frozen_kappa(
                _root() / "kappa.json", self.plan, expected_sha256="0" * 64
            )
        with self.assertRaises(DrawCorrectionKappaError):
            read_frozen_kappa(_root() / "kappa.json", _STATE["other_plan"])

    def test_freeze_is_write_once(self):
        with self.assertRaises(FileExistsError):
            freeze_kappa(
                _root() / "kappa.json",
                plan_path=_root() / "plan.json",
                train_path=_root() / "train",
            )

    def test_freeze_rejects_files_outside_the_plan_train_split(self):
        cases = {
            "evaluation_as_train": (_root() / "plan.json", _root() / "eval"),
            "another_plan_artifact": (_root() / "plan.json", _root() / "other_eval"),
            "train_under_another_plan": (
                _root() / "other-plan.json",
                _root() / "train",
            ),
        }
        for name, (plan_path, train_path) in cases.items():
            with self.subTest(case=name):
                path = self.directory / f"{name}.json"
                with self.assertRaises(
                    (DrawCorrectionPlanError, DrawCorrectionKappaError)
                ):
                    freeze_kappa(path, plan_path=plan_path, train_path=train_path)
                self.assertFalse(path.exists())

    def test_tampered_frozen_artifacts_are_rejected(self):
        original = json.loads((_root() / "kappa.json").read_text(encoding="utf-8"))
        tamperings = {
            "kappa": lambda d: d.update(kappa={"denominator": 1, "numerator": 99}),
            "status": lambda d: d.update(
                status=ESTABLISHED if d["status"] != ESTABLISHED else NOT_ESTABLISHED
            ),
            "train_seeds": lambda d: d.update(train_seeds=[598101]),
            "participants": lambda d: d.update(participants=_SWAPPED),
            "revisions": lambda d: d["revisions"].update(engine="f" * 40),
            "plan": lambda d: d.update(plan_sha256="0" * 64),
            "value_definition": lambda d: d["value_definition"].update(version=2),
            "unknown_field": lambda d: d.update(extra=1),
            "train_manifest": lambda d: d.update(train_paired_manifest_sha256="X" * 64),
            "not_lowest_terms": lambda d: d.update(
                kappa={"denominator": 4, "numerator": 2}
            ),
        }
        for name, tamper in tamperings.items():
            with self.subTest(case=name):
                document = json.loads(json.dumps(original))
                tamper(document)
                path = self.directory / f"{name}.json"
                path.write_text(
                    paired_run.canonical_json_text(document),
                    encoding="utf-8",
                    newline="\n",
                )
                with self.assertRaises(DrawCorrectionKappaError):
                    read_frozen_kappa(path, self.plan)

    def test_non_canonical_bytes_are_rejected(self):
        path = self.directory / "crlf.json"
        path.write_bytes((_root() / "kappa.json").read_bytes().replace(b"\n", b"\r\n"))
        with self.assertRaises(DrawCorrectionKappaError):
            read_frozen_kappa(path, self.plan)


class AnalysisEntryTest(unittest.TestCase):
    """評価の入口: plan・凍結κ（記録したdigest）・EVALを自分で読み戻して照合する。"""

    @classmethod
    def setUpClass(cls):
        cls.frozen = _STATE["frozen"]

    def _analyze(self, **overrides):
        arguments = dict(
            plan_path=_root() / "plan.json",
            frozen_path=_root() / "kappa.json",
            frozen_sha256=self.frozen.sha256,
            evaluation_path=_root() / "eval",
            bootstrap_resamples=20,
            bootstrap_seed=1,
        )
        arguments.update(overrides)
        return analyze_correction(**arguments)

    def test_evaluation_of_the_plan_eval_split(self):
        result = self._analyze()
        self.assertEqual(result["plan_sha256"], _STATE["plan"].sha256)
        self.assertEqual(result["frozen_kappa_sha256"], self.frozen.sha256)
        self.assertEqual(result["evaluation_seeds"], list(_EVAL_SEEDS))
        # EVALは1 block（fixture）-> r は定義されない（正常な退化）
        self.assertEqual(result["ratio"]["status"], R_NOT_ESTABLISHED)
        json.dumps(result, allow_nan=False)

    def test_wrong_inputs_are_rejected(self):
        cases = {
            "frozen_digest": {"frozen_sha256": "0" * 64},
            "train_as_evaluation": {"evaluation_path": _root() / "train"},
            "evaluation_of_another_plan": {"evaluation_path": _root() / "other_eval"},
            "another_plan": {"plan_path": _root() / "other-plan.json"},
        }
        for name, change in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(
                    (DrawCorrectionPlanError, DrawCorrectionKappaError)
                ):
                    self._analyze(**change)


def _synthetic(pairs, *, first_seed=2000):
    return tuple(
        BlockContrast(
            seed=first_seed + index,
            d=Fraction(d),
            x=Fraction(x),
            rank_sum_a=30,
            rank_sum_b=30,
            draw_count=1,
            drawer_corrections=(Fraction(x),),
        )
        for index, (d, x) in enumerate(pairs)
    )


class SummaryArithmeticTest(unittest.TestCase):
    def test_kappa_zero_leaves_d_unchanged(self):
        blocks = _synthetic([(1, 5), (-2, 7), (Fraction(1, 12), -3)])
        result = summarize_blocks(
            Fraction(0), blocks, bootstrap_resamples=50, bootstrap_seed=1
        )
        self.assertEqual(result["ratio"]["r_exact"], "1/1")
        self.assertEqual(result["mean_d"], result["mean_d_adjusted"])

    def test_ratio_is_exact_and_bootstrap_is_deterministic(self):
        blocks = _synthetic([(1, 2), (-1, -2), (2, 2), (0, 0), (1, 0), (-2, -2)])
        kappa = Fraction(1, 2)
        first = summarize_blocks(
            kappa, blocks, bootstrap_resamples=200, bootstrap_seed=7
        )
        again = summarize_blocks(
            kappa, blocks, bootstrap_resamples=200, bootstrap_seed=7
        )
        self.assertEqual(first, again)
        ds = [Fraction(v) for v in (1, -1, 2, 0, 1, -2)]
        adjusted = [Fraction(v) for v in (0, 0, 1, 0, 1, -1)]
        mean, mean_a = sum(ds) / 6, sum(adjusted) / 6
        expected = sum((a - mean_a) ** 2 for a in adjusted) / sum(
            (d - mean) ** 2 for d in ds
        )
        self.assertEqual(first["ratio"]["status"], R_ESTABLISHED)
        self.assertEqual(
            first["ratio"]["r_exact"], f"{expected.numerator}/{expected.denominator}"
        )
        if first["bootstrap"]["status"] == CI_ESTABLISHED:
            self.assertLessEqual(
                first["bootstrap"]["lower"], first["bootstrap"]["upper"]
            )
        json.dumps(first, allow_nan=False)

    def test_degenerate_cases_are_reported_without_nan(self):
        kappa = Fraction(1, 2)
        flat = summarize_blocks(
            kappa,
            _synthetic([(1, 1), (1, 2), (1, 3)]),
            bootstrap_resamples=20,
            bootstrap_seed=1,
        )
        self.assertEqual(flat["ratio"]["status"], R_NOT_ESTABLISHED)
        self.assertIsNone(flat["ratio"]["r"])
        self.assertEqual(flat["bootstrap"]["status"], CI_NOT_ESTABLISHED)
        single = summarize_blocks(
            kappa, _synthetic([(1, 1)]), bootstrap_resamples=20, bootstrap_seed=1
        )
        self.assertEqual(single["ratio"]["status"], R_NOT_ESTABLISHED)
        two = summarize_blocks(
            kappa,
            _synthetic([(1, 1), (2, 1)]),
            bootstrap_resamples=200,
            bootstrap_seed=1,
        )
        self.assertEqual(two["ratio"]["status"], R_ESTABLISHED)
        self.assertEqual(two["bootstrap"]["status"], CI_NOT_ESTABLISHED)
        for result in (flat, single, two):
            json.dumps(result, allow_nan=False)

    def test_extremes_and_correction_summary(self):
        result = summarize_blocks(
            Fraction(1, 2),
            _synthetic([(0, 4), (0, -6), (1, 2)]),
            bootstrap_resamples=10,
            bootstrap_seed=1,
            extreme_count=2,
        )
        self.assertEqual(
            result["corrections"]["extreme_blocks"],
            [{"kappa_x": "-3/1", "seed": 2001}, {"kappa_x": "2/1", "seed": 2000}],
        )
        self.assertEqual(result["corrections"]["block_kappa_x_mean"], "0/1")

    def test_inexact_or_negative_inputs_are_rejected(self):
        blocks = _synthetic([(1, 1), (2, 2)])
        bad_block = (dataclasses.replace(blocks[0], d=float("nan")), blocks[1])
        for kappa, case_blocks in (
            (0.5, blocks),
            (Fraction(-1), blocks),
            (Fraction(1), bad_block),
            (Fraction(1), ()),
        ):
            with self.subTest(kappa=kappa), self.assertRaises(DrawCorrectionKappaError):
                summarize_blocks(
                    kappa, case_blocks, bootstrap_resamples=10, bootstrap_seed=1
                )


if __name__ == "__main__":
    unittest.main()
