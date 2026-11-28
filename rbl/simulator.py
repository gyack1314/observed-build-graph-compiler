"""虚拟构建场景的模拟器。

事件协议（``virtual-files.json`` 的 jobs）::

    [time, "start", site, run_id]
    [time, "index", run_id]
    [time, "read_absent", run_id, path]
    [time, "file_baseline", run_id, path]
    [time, "finish", run_id]
    [time, "write", path, text]

一次 ``start`` 立即解析整份计划并快照当前观察事实（含负观察），之后的文件
变化会在 ``finish`` 的边界校验中归类为「可继续 / 需重做 / 边界失效」。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .engine import BuildReport, Engine, Store, _MAX_REDO
from .errors import ObservationUnstableError
from .fs import VirtualFS
from .model import Fact


@dataclass
class RunState:
    run_id: str
    site: str
    scope: str
    start_time: int
    baseline: dict[str, str]
    baseline_facts: list[Fact]
    config: dict[str, Any]
    report: BuildReport | None = None
    extra_absent: list[str] = field(default_factory=list)


class Simulator:
    def __init__(self, recipe, scene_path: Path, store: Store, *,
                 publish_dir: Path | str | None = None, scope: str = "station",
                 overlay_root: Path | str | None = None):
        scene = json.loads(Path(scene_path).read_text(encoding="utf-8"))
        self.recipe = recipe
        if overlay_root is None:
            # 场景只叠加设备目录；virtual-files.json 本身是事件脚本，不是素材
            overlay_root = Path(scene_path).parent
        self._overlay_allow = {"catalog.json"}
        self.fs = VirtualFS(scene["initial"], scene.get("jobs", []),
                            overlay_root=overlay_root,
                            overlay_allow=self._overlay_allow)
        self.store = store
        self.publish_dir = publish_dir
        self.scope = scope
        self.jobs = [job for job in scene["jobs"] if job[1] != "write"]
        self.runs: dict[str, RunState] = {}
        self.order: list[str] = []
        self._catalog_cache: dict[str, Any] | None = None

    # ------------------------------------------------------------ 目录装载
    def _catalog(self) -> tuple[dict[str, Any], dict[str, str]]:
        if self._catalog_cache is not None:
            return self._catalog_cache
        # logical vendor_table 固定绑定 catalog.json（合成素材内的设备目录）
        catalog_path = "catalog.json"
        observation = self.fs.observe(catalog_path)
        if not observation.exists:
            raise FileNotFoundError("缺少设备目录 catalog.json")
        catalog = json.loads(observation.data.decode("utf-8"))
        self._catalog_cache = (catalog, {"vendor_table": catalog_path})
        return self._catalog_cache

    def _engine(self) -> Engine:
        catalog, logical = self._catalog()
        return Engine(self.recipe, self.fs, catalog, logical, self.store)

    # ------------------------------------------------------------ 事件派发
    def run(self) -> dict[str, RunState]:
        for job in sorted(self.jobs, key=lambda item: item[0]):
            time = job[0]
            kind = job[1]
            # 只推进到当前时刻；start/read_absent 的基线在推进前的状态上建立
            self.fs.advance_to(time)
            handler = getattr(self, f"_on_{kind}")
            handler(time, *job[2:])
        return self.runs

    def _on_start(self, time: int, site: str, run_id: str) -> None:
        # start 基线必须在“当前时刻之前”的状态上建立：同刻及未来的写入
        # 语义上属于构建开始之后。回放到 time-1 并重建待处理队列。
        engine = self._engine()
        config = {"site": site, "run_id": run_id}
        self.fs.revert_to(time - 1)
        baseline = self.fs.snapshot_paths()
        # 预演计划：在 start 时刻按真实顺序求值每个步骤，登记所有可确定的
        # 观察事实（含负观察），但不读取也不写入缓存，避免污染正式构建。
        plan = engine.plan(self.scope)
        probe = engine._make_context(config, self.scope, {}, {})
        baseline_facts: list[Fact] = []
        for decl in plan:
            probe.facts = []
            probe.dynamic_paths = set()
            probe.resolution_stack = ()
            if decl.by is not None:
                probe._by_value = probe.eval(decl.by)
            evaluated = [engine._eval_observable(probe, arg) for arg in decl.args]
            for guard in decl.guards:
                before = len(probe.facts)
                path_value = str(engine._eval_observable(probe, guard.path))
                guard_facts = probe.facts[before:]
                taken = any(
                    f.path == path_value and f.kind != "absent" for f in guard_facts
                )
                if taken:
                    engine._eval_observable(probe, guard.include)
            # 用与引擎相同的调用语义产出上游值，供后续步骤字段访问
            value = engine._invoke(decl, probe, evaluated)
            key = f"{self.scope}::{decl.name}"
            if isinstance(value, str):
                probe.artifacts[key] = value
            else:
                probe.artifacts[key] = json.dumps(value, ensure_ascii=False, sort_keys=True)
                probe.structured[key] = value
            baseline_facts.extend(probe.facts)
        # 预演结束后恢复虚拟时钟，使后续同刻及未来事件读到正确状态
        self.fs.advance_to(time)
        state = RunState(
            run_id=run_id,
            site=site,
            scope=self.scope,
            start_time=time,
            baseline=baseline,
            baseline_facts=baseline_facts,
            config=config,
        )
        self.runs[run_id] = state
        self.order.append(run_id)

    def _on_index(self, time: int, run_id: str) -> None:
        # 索引在 start 预演与 finish 构建中按配方步骤自然建立；该事件保留为
        # 时间线锚点，表明该运行显式关注索引生成时刻。
        self._require(run_id)

    def _on_read_absent(self, time: int, run_id: str, path: str) -> None:
        state = self._require(run_id)
        observation = self.fs.observe(path)
        if observation.exists:
            raise AssertionError(f"场景约定 {path} 在 t={time} 应不存在")
        state.extra_absent.append(path)
        state.baseline_facts.append(Fact(kind="absent", path=path))
        # 负观察强制基线为 None（即使 start 快照里有占位）：文件后来出现必须失效
        state.baseline[path] = None

    def _on_file_baseline(self, time: int, run_id: str, path: str) -> None:
        state = self._require(run_id)
        observation = self.fs.observe(path)
        if not observation.exists:
            raise AssertionError(f"file_baseline 的文件 {path} 不存在")
        state.baseline[path] = observation.sha256

    def _on_finish(self, time: int, run_id: str) -> None:
        state = self._require(run_id)
        engine = self._engine()
        report = engine.build(
            run_id=run_id,
            config=state.config,
            scope=state.scope,
            publish_dir=self.publish_dir,
            baseline_snapshot=state.baseline,
            extra_observed=set(state.extra_absent),
        )
        # 三段式处置：
        #   存在性翻转（负观察失效）-> 直接拒绝发布，旧制品保持不动；
        #   内容变化 -> 在重试预算内用新事实重做，仍不稳定才失败。
        if report.status == "refused":
            flip = any(
                item.get("existence_flip")
                for item in report.boundary_invalidations
            )
            if flip:
                report.status = "failed"
                report.error = (
                    "条件依赖的存在性事实在构建中途翻转，原判断失效；"
                    "拒绝发布，失败配置未替换任何完整旧制品"
                )
            else:
                report = self._redo_with_fresh_observations(engine, state, report)
        # 忽略变化已由引擎边界校验统一归类，这里不再重复注解
        state.report = report

    # ------------------------------------------------------------ 重做策略
    def _redo_with_fresh_observations(self, engine: Engine, state: RunState,
                                      refused: BuildReport) -> BuildReport:
        attempts = 0
        current = refused
        while current.status == "refused" and attempts < _MAX_REDO:
            attempts += 1
            for step in current.steps:
                if step.status == "reused":
                    step.note = "原缓存命中，但边界事实已变，标记重做"
            # 以当前事实重新建立基线并重跑；已稳定的步骤仍可能命中新事实链缓存
            state.baseline = self.fs.snapshot_paths()
            current = engine.build(
                run_id=state.run_id,
                config=state.config,
                scope=state.scope,
                publish_dir=self.publish_dir,
                baseline_snapshot=state.baseline,
                extra_observed=set(state.extra_absent),
            )
            for step in current.steps:
                step.attempts = attempts
        if current.status == "refused":
            current.status = "failed"
            current.error = (
                "观察事实在重试预算内持续变化，拒绝虚构近似集合；"
                "失败配置未替换任何已发布制品"
            )
            raise ObservationUnstableError(
                current.error, recipe=self.recipe.source
            )
        return current

    def _require(self, run_id: str) -> RunState:
        if run_id not in self.runs:
            raise KeyError(f"事件引用了尚未 start 的运行 {run_id}")
        return self.runs[run_id]
