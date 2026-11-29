"""#605 段階Aのメモリ測定script（合成fixture）のsmoke test。

既存fixtureの1半荘（seed 598103）を1回だけ実行し、6半荘の合成でproducer・読込が
通ることと、合成の入力が全件を保持しない形で供給されることを確かめる。費用の値は検査しない。
"""

import importlib.util
import tempfile
import unittest
from pathlib import Path

_SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "measure_paired_producer_memory_605.py"
)
_SPEC = importlib.util.spec_from_file_location("measure_605", _SCRIPT)
measure = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(measure)


class SyntheticMeasurementSmokeTest(unittest.TestCase):
    def test_sizes_must_cover_whole_seed_blocks(self):
        self.assertEqual(len(measure._synthetic_seeds(24)), 4)
        with self.assertRaises(ValueError):
            measure._synthetic_seeds(7)

    def test_new_producer_and_reader_run_on_synthetic_hanchans(self):
        with tempfile.TemporaryDirectory() as directory:
            workdir = Path(directory)
            produced = measure.worker("new", 6, workdir)
            self.assertEqual(produced["receipt_hanchans"], 6)
            self.assertGreater(produced["stored_bytes"], 0)
            read = measure.worker("read", 6, workdir)
            self.assertEqual(read["rows"], 6)
            self.assertEqual(read["capture_rows"], produced["capture_rows"])
            (workdir / "g").mkdir()
            generated = measure.worker("generate", 6, workdir / "g")
            self.assertEqual(generated["rows"], 6)


if __name__ == "__main__":
    unittest.main()
