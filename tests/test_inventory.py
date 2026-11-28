"""检查源资料、校验失败及命令入口。"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest

from inventory import inspect


ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"


class InventoryTest(unittest.TestCase):
    def test_all_local_files_have_current_manifest(self):
        listed = set(inspect(INPUTS))
        actual = {file.relative_to(INPUTS).as_posix() for file in INPUTS.rglob("*") if file.is_file()}
        self.assertEqual(listed, actual - {"manifest.json"})

    def test_inventory_is_callable(self):
        run = subprocess.run([sys.executable, str(ROOT / "inventory.py"), str(INPUTS)],
                             encoding="utf-8", capture_output=True, check=True)
        self.assertEqual(run.stdout.splitlines(), list(inspect(INPUTS)))

    def test_modified_source_is_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "manifest.json").write_text(json.dumps({"files":{"scene":"0"*64}}), encoding="utf-8")
            (folder / "scene").write_text("different", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "scene"):
                list(inspect(folder))
