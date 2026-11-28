"""虚拟时间线场景与来源追溯测试。"""
import json
import tempfile
import unittest
from pathlib import Path

from rbl.engine import Store
from rbl.parser import parse_recipe_file
from rbl.simulator import Simulator
from rbl.trace import render_provenance, render_report

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"
SCENE = json.loads((INPUTS / "virtual-files.json").read_text(encoding="utf-8"))


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.recipe = parse_recipe_file(INPUTS / "recipes" / "package.buildspec")
        self.scene = INPUTS / "virtual-files.json"

    def _run(self, publish=False):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out = Path(tmp.name) / "pub" if publish else None
        sim = Simulator(self.recipe, self.scene, Store(Path(tmp.name) / "cache"),
                        publish_dir=out)
        runs = sim.run()
        return sim, runs, out

    def test_full_timeline_statuses(self):
        _, runs, _ = self._run()
        self.assertEqual(runs["N0"].report.status, "published")
        self.assertEqual(runs["N1"].report.status, "failed")
        self.assertEqual(runs["S1"].report.status, "published")
        self.assertEqual(runs["N2"].report.status, "published")
        self.assertEqual(runs["N3"].report.status, "published")

    def test_n1_failure_keeps_n0_artifact(self):
        _, runs, out = self._run(publish=True)
        # N1 因存在性翻转被拒绝发布，没有任何发布动作
        self.assertEqual(runs["N1"].report.published, [])
        # 发布目录里的包来自成功运行，且来源记录可追溯到运行 id
        sidecar = json.loads((out / "station__package.prov.json").read_text(encoding="utf-8"))
        self.assertIn(sidecar["run_id"], {"N0", "S1", "N2", "N3"})
        self.assertNotEqual(sidecar["run_id"], "N1")

    def test_n2_content_change_redo_then_n3_reuses(self):
        _, runs, _ = self._run()
        n2 = runs["N2"].report
        # N2 经历了重做（attempts 记录），最终成功
        self.assertTrue(any(step.attempts > 0 for step in n2.steps))
        n3 = runs["N3"].report
        # N3 与 N2 事实链等同，全部命中缓存
        self.assertTrue(all(step.status == "reused" for step in n3.steps))
        n2_keys = {s.decl.name: s.key for s in n2.steps}
        n3_keys = {s.decl.name: s.key for s in n3.steps}
        self.assertEqual(n2_keys, n3_keys)

    def test_irrelevant_write_is_classified_ignored(self):
        _, runs, _ = self._run()
        ignored = {item["path"] for item in runs["S1"].report.ignored_changes}
        self.assertIn("boards/unused.txt", ignored)

    def test_provenance_traces_reads_absent_and_versions(self):
        sim, runs, _ = self._run()
        release = sim.store.get_release("station", "package")
        text = render_provenance(sim.store, "station", "package")
        self.assertIn("station::package", text)
        self.assertIn("package.buildspec", text)  # 配方来源
        # 步骤版本与配方行
        self.assertTrue(all(step["op_version"] for step in release["steps"]))
        self.assertTrue(all(step["line"] for step in release["steps"]))
        # 实际读取的文件进入来源
        all_paths = {f["path"] for s in release["steps"] for f in s["facts"]}
        self.assertIn("catalog.json", all_paths)
        self.assertIn("common/readme.txt", all_paths)
        # 负观察可追溯：N1 的 read_absent 登记在该运行的边界诊断里
        n1_invalidations = runs["N1"].report.boundary_invalidations
        self.assertTrue(
            any("overrides/north" in (item.get("paths") or [])
                for item in n1_invalidations)
        )

    def test_report_render_mentions_recipe_lines(self):
        _, runs, _ = self._run()
        text = render_report(runs["N0"])
        self.assertIn("行 2", text)
        self.assertIn("行 3", text)
        self.assertIn("行 4", text)


class UnstableObservationTest(unittest.TestCase):
    def test_retry_budget_exhausted_raises_instead_of_fabricating(self):
        from rbl.errors import ObservationUnstableError
        from rbl.fs import VirtualFS

        recipe = parse_recipe_file(INPUTS / "recipes" / "package.buildspec")
        scene = INPUTS / "virtual-files.json"

        class FlappingFS(VirtualFS):
            """每次快照都让被观察文件变化，模拟构建期间事实持续不稳定。"""

            def __init__(self):
                super().__init__(
                    SCENE["initial"], [],
                    overlay_root=INPUTS, overlay_allow={"catalog.json"},
                )
                self._flap = 0

            def snapshot_paths(self):
                self._flap += 1
                self._files["boards/n-1.txt"] = f"flap-{self._flap}".encode("utf-8")
                return super().snapshot_paths()

        with tempfile.TemporaryDirectory() as cache:
            sim = Simulator(recipe, scene, Store(cache))
            sim.fs = FlappingFS()
            with self.assertRaises(ObservationUnstableError):
                sim.run()


if __name__ == "__main__":
    unittest.main()
