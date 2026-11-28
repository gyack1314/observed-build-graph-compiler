"""rbl 命令行入口。

子命令：
  scenario  按 virtual-files.json 时间线演练一份配方
  check     静态校验配方，并在提供目录时试跑一次以暴露运行时依赖环
  trace     从已发布资料包追到实际读取、负观察与步骤版本
  build     在真实素材目录上执行一次构建
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .engine import Engine, Store
from .errors import RBLError
from .fs import RealFS
from .parser import parse_recipe_file
from .simulator import Simulator
from .trace import render_provenance, render_report


def _cmd_scenario(args) -> int:
    recipe = parse_recipe_file(args.recipe)
    with tempfile.TemporaryDirectory() as cache_dir:
        store = Store(cache_dir)
        publish_dir = Path(args.out) if args.out else None
        sim = Simulator(recipe, args.scene, store, publish_dir=publish_dir,
                        scope=args.scope)
        runs = sim.run()
        for run_id in sim.order:
            print(render_report(runs[run_id]))
            print("-" * 72)
        if publish_dir:
            for run_id in sim.order:
                state = runs[run_id]
                if state.report and state.report.published:
                    for key in state.report.published:
                        scope, name = key.split("::", 1)
                        print(render_provenance(store, scope, name))
                        print("-" * 72)
        failed = [r for r in runs.values() if r.report and r.report.status == "failed"]
        return 1 if failed else 0


def _cmd_check(args) -> int:
    recipe = parse_recipe_file(args.recipe)
    print(f"配方语法与白名单校验通过：{args.recipe}")
    for block in recipe.scopes:
        print(f"  scope {block.name} (行 {block.line})")
        for decl in block.artifacts:
            print(
                f"    行 {decl.line}: artifact {decl.name} = {decl.op}"
                f"  守卫 {len(decl.guards)} 个"
            )
        for pub in block.publishes:
            print(f"    行 {pub.line}: publish {pub.ref.scope}::{pub.ref.name}")
    if args.probe_dir:
        from .fs import VirtualFS

        root = Path(args.probe_dir)
        scene_path = root / "virtual-files.json"
        if scene_path.is_file():
            scene = json.loads(scene_path.read_text(encoding="utf-8"))
            fs = VirtualFS(
                scene["initial"], scene.get("jobs", []),
                overlay_root=root, overlay_allow={"catalog.json"},
            )
        else:
            fs = RealFS(root)
        catalog = json.loads(fs.observe("catalog.json").data.decode("utf-8"))
        with tempfile.TemporaryDirectory() as cache_dir:
            engine = Engine(
                recipe, fs, catalog, {"vendor_table": "catalog.json"}, Store(cache_dir)
            )
            config = {"site": args.site, "run_id": "probe"}
            report = engine.build("probe", config, args.scope)
            if report.status == "failed" and report.error:
                print(f"试跑诊断：{report.error}", file=sys.stderr)
                return 3
            print(f"试跑通过，状态 {report.status}")
    return 0


def _cmd_trace(args) -> int:
    recipe = parse_recipe_file(args.recipe)
    store = Store(args.cache)
    print(render_provenance(store, args.scope, args.artifact))
    return 0


def _cmd_build(args) -> int:
    recipe = parse_recipe_file(args.recipe)
    root = Path(args.source)
    fs = RealFS(root)
    catalog = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    store = Store(args.cache)
    engine = Engine(recipe, fs, catalog, {"vendor_table": "catalog.json"}, store)
    config = {"site": args.site, "run_id": args.run_id}
    baseline = fs.snapshot_paths()
    report = engine.build(
        args.run_id, config, args.scope,
        publish_dir=args.out, baseline_snapshot=baseline,
    )
    print(render_report(_LiteRun(report)))
    if report.status != "published":
        return 1
    if args.out:
        print(render_provenance(store, args.scope, _published_name(report)))
    return 0


class _LiteRun:
    def __init__(self, report):
        self.run_id = report.run_id
        self.site = report.site
        self.report = report


def _published_name(report) -> str:
    return report.published[0].split("::", 1)[1]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="rbl", description="本地构建配方语言工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("scenario", help="按虚拟时间线演练配方")
    p.add_argument("recipe", type=Path)
    p.add_argument("scene", type=Path)
    p.add_argument("--scope", default="station")
    p.add_argument("--out", help="发布目录（可选）")
    p.set_defaults(func=_cmd_scenario)

    p = sub.add_parser("check", help="静态校验配方")
    p.add_argument("recipe", type=Path)
    p.add_argument("--probe-dir", type=Path, help="提供素材目录试跑以暴露运行时环")
    p.add_argument("--scope", default="station")
    p.add_argument("--site", default="north")
    p.set_defaults(func=_cmd_check)

    p = sub.add_parser("trace", help="追溯已发布制品")
    p.add_argument("recipe", type=Path)
    p.add_argument("cache", type=Path)
    p.add_argument("--scope", default="station")
    p.add_argument("--artifact", default="package")
    p.set_defaults(func=_cmd_trace)

    p = sub.add_parser("build", help="在真实素材目录上构建")
    p.add_argument("recipe", type=Path)
    p.add_argument("source", type=Path)
    p.add_argument("cache", type=Path)
    p.add_argument("--scope", default="station")
    p.add_argument("--site", default="north")
    p.add_argument("--run-id", default="cli")
    p.add_argument("--out", type=Path)
    p.set_defaults(func=_cmd_build)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except RBLError as exc:
        print(f"rbl: {exc.format()}", file=sys.stderr)
        return 2
    except (FileNotFoundError, KeyError, ValueError) as exc:
        print(f"rbl: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
