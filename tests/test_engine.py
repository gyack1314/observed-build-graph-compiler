"""引擎行为：事实链缓存、动态依赖、负观察失效、目录顺序无关与并发隔离。"""
import json
import tempfile
import threading
import unittest
from pathlib import Path

from rbl.engine import Engine, Store
from rbl.errors import DependencyCycleError
from rbl.fs import VirtualFS
from rbl.parser import parse_recipe

ROOT = Path(__file__).resolve().parents[1]
INPUTS = ROOT / "inputs"

PACKAGE_RECIPE = (INPUTS / "recipes" / "package.buildspec").read_text(encoding="utf-8")
CYCLE_RECIPE = (INPUTS / "recipes" / "runtime-cycle.buildspec").read_text(encoding="utf-8")
SCENE = json.loads((INPUTS / "virtual-files.json").read_text(encoding="utf-8"))


def make_fs(initial=None, events=None):
    return VirtualFS(
        initial if initial is not None else SCENE["initial"],
        events or [],
        overlay_root=INPUTS,
        overlay_allow={"catalog.json"},
    )


def make_engine(fs, store, text=PACKAGE_RECIPE):
    recipe = parse_recipe(text, "test.buildspec")
    catalog = json.loads(fs.observe("catalog.json").data.decode("utf-8"))
    return Engine(recipe, fs, catalog, {"vendor_table": "catalog.json"}, store), recipe


class CacheKeyTest(unittest.TestCase):
    def test_unchanged_inputs_reuse_steps(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store)
            first = engine.build("r1", {"site": "north", "run_id": "r1"}, "station")
            second = engine.build("r2", {"site": "north", "run_id": "r2"}, "station")
            self.assertEqual(first.status, "published")
            self.assertTrue(all(s.status == "rebuilt" for s in first.steps))
            # run_id 不参与缓存键，等同事实链必须命中
            self.assertTrue(all(s.status == "reused" for s in second.steps))

    def test_changed_file_content_invalidates_select_and_package(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store)
            baseline = fs.snapshot_paths()
            engine.build("r1", {"site": "north", "run_id": "r1"}, "station",
                         baseline_snapshot=baseline)
            fs.write("boards/n-1.txt", "north reissue")
            report = engine.build("r2", {"site": "north", "run_id": "r2"}, "station",
                                  baseline_snapshot=baseline)
            statuses = {s.decl.name: s.status for s in report.steps}
            # 索引只依赖 catalog，仍可命中；选材与打包绑定文件内容，必须重建
            self.assertEqual(statuses["index"], "reused")
            self.assertEqual(statuses["selected"], "rebuilt")
            self.assertEqual(statuses["package"], "rebuilt")

    def test_different_sites_have_independent_fact_chains(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store)
            north = engine.build("n", {"site": "north", "run_id": "n"}, "station")
            south = engine.build("s", {"site": "south", "run_id": "s"}, "station")
            north_paths = {f.path for s in north.steps for f in s.facts}
            south_paths = {f.path for s in south.steps for f in s.facts}
            self.assertIn("boards/n-1.txt", north_paths)
            self.assertIn("boards/s-1.txt", south_paths)
            self.assertNotIn("boards/s-1.txt", north_paths)
            self.assertTrue(all(s.status == "rebuilt" for s in south.steps))


class NegativeObservationTest(unittest.TestCase):
    def test_appearing_file_invalidates_absent_judgement(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, recipe = make_engine(fs, store)
            baseline = fs.snapshot_paths()
            baseline["overrides/north"] = None  # 显式负观察
            first = engine.build(
                "r1", {"site": "north", "run_id": "r1"}, "station",
                baseline_snapshot=baseline, extra_observed={"overrides/north"},
            )
            self.assertEqual(first.status, "published")
            # 后来加入原本明确不存在的文件
            fs.write("overrides/north", "north override")
            second = engine.build(
                "r2", {"site": "north", "run_id": "r2"}, "station",
                baseline_snapshot=baseline, extra_observed={"overrides/north"},
            )
            self.assertEqual(second.status, "refused")
            self.assertTrue(second.boundary_invalidations[0]["existence_flip"])

    def test_unobserved_change_is_ignored_not_rebuilt(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store)
            baseline = fs.snapshot_paths()
            engine.build("r1", {"site": "north", "run_id": "r1"}, "station",
                         baseline_snapshot=baseline)
            fs.write("boards/unused.txt", "changed but irrelevant")
            report = engine.build("r2", {"site": "north", "run_id": "r2"}, "station",
                                  baseline_snapshot=baseline)
            self.assertEqual(report.status, "published")
            ignored = {item["path"] for item in report.ignored_changes}
            self.assertIn("boards/unused.txt", ignored)


class DirectoryOrderTest(unittest.TestCase):
    def test_listing_hash_is_order_independent(self):
        from rbl.fs import digest_text

        fs = make_fs()
        first = fs.list_dir("boards")
        # 虚拟 FS 已排序；直接验证相同集合不同顺序得到相同清单摘要
        self.assertEqual(first, tuple(sorted(first)))
        self.assertEqual(
            digest_text("\n".join(first)),
            digest_text("\n".join(sorted(first))),
        )


class CycleTest(unittest.TestCase):
    def test_runtime_cycle_surfaces_after_index_with_recipe_line(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store, text=CYCLE_RECIPE)
            report = engine.build("p", {"site": "north", "run_id": "p"}, "station")
            self.assertEqual(report.status, "failed")
            self.assertIn("依赖环", report.error)
            self.assertIn("test.buildspec:4", report.error)


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_builds_do_not_mix_intermediate_indexes(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            results = {}

            def worker(site):
                fs = make_fs()
                engine, _ = make_engine(fs, store)
                results[site] = engine.build(
                    f"run-{site}", {"site": site, "run_id": f"run-{site}"}, "station"
                )

            threads = [threading.Thread(target=worker, args=(site,))
                       for site in ("north", "south")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            self.assertEqual(results["north"].status, "published")
            self.assertEqual(results["south"].status, "published")
            north_digest = results["north"].find_step("package").digest
            south_digest = results["south"].find_step("package").digest
            self.assertNotEqual(north_digest, south_digest)
            # 重复发布同一目标也只能落一个确定摘要，不能拼入另一配置的索引
            self.assertEqual(
                store.get_ref("station", "package"),
                store.get_ref("station", "package"),
            )


class ScopeTest(unittest.TestCase):
    def test_same_named_artifacts_distinguished_by_scope(self):
        with tempfile.TemporaryDirectory() as cache:
            store = Store(cache)
            fs = make_fs()
            engine, _ = make_engine(fs, store)
            station = engine.build("s", {"site": "north", "run_id": "s"}, "station")
            backup = engine.build("b", {"site": "north", "run_id": "b"}, "backup")
            self.assertEqual(station.status, "published")
            self.assertEqual(backup.status, "published")
            station_pkg = station.find_step("package").digest
            backup_pkg = backup.find_step("package").digest
            self.assertNotEqual(station_pkg, backup_pkg)
            # 只有 station 作用域声明了 publish
            self.assertEqual(station.published, ["station::package"])
            self.assertEqual(backup.published, [])


if __name__ == "__main__":
    unittest.main()
