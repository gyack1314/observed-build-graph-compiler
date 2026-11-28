"""构建引擎：依赖解析、运行时环检测、事实链缓存与边界校验。

设计要点：
* 缓存键由「步骤身份 + 操作版本 + 上游制品摘要 + 实际观察事实令牌」组成，
  而不是最外层输入名单；不同配置即使选择同一站点，也会因事实链不同而分流。
* 动态依赖（select 选出的文件、exists 守卫、read 路径）在步骤执行时闭合，
  发布前校验整棵依赖图；动态数据形成的环在此刻才暴露。
* 发布是原子的：构建中途观察事实翻转时，失败配置不能替换完整旧制品。
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .actions import ACTION_VERSIONS, OBSERVATION_FUNCS, Context, validate_recipe
from .errors import (
    BoundaryInvalidatedError,
    DependencyCycleError,
    ObservationUnstableError,
    PublishRefusedError,
)
from .fs import digest_text
from .model import (
    ArtifactDecl,
    ArtifactRef,
    Call,
    Fact,
    Recipe,
)

_MAX_REDO = 3


def _stable_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------- 缓存仓库


class Store:
    """内容寻址缓存 + 作用域命名引用，跨构建共享且写入受锁保护。

    布局：
      blobs/<sha256 前两位>/<sha256>            不可变产物字节
      blobs/.../<sha256>.prov.json             该产物的来源记录
      index/<step-key>.json                    步骤键 -> 内容摘要（缓存命中入口）
      refs/<scope>/<name>                      作用域命名引用 -> 内容摘要
    """

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.refs = self.root / "refs"
        self.index = self.root / "index"
        self.releases = self.root / "releases"
        for folder in (self.blobs, self.refs, self.index, self.releases):
            folder.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def blob_path(self, digest: str) -> Path:
        return self.blobs / digest[:2] / digest

    def get_blob(self, digest: str) -> bytes | None:
        path = self.blob_path(digest)
        if not path.is_file():
            return None
        return path.read_bytes()

    def put_blob(self, data: bytes, record: dict[str, Any]) -> str:
        digest = hashlib.sha256(data).hexdigest()
        with self._lock:
            path = self.blob_path(digest)
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                tmp = path.with_suffix(".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, path)
            rec_path = path.with_name(digest + ".prov.json")
            if not rec_path.exists():
                tmp = rec_path.with_suffix(".tmp")
                tmp.write_text(
                    json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True),
                    encoding="utf-8",
                )
                os.replace(tmp, rec_path)
        return digest

    def put_step_index(self, step_key: str, digest: str) -> None:
        with self._lock:
            target = self.index / f"{step_key}.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"digest": digest}, ensure_ascii=False), encoding="utf-8"
            )
            os.replace(tmp, target)

    def get_step_index(self, step_key: str) -> str | None:
        target = self.index / f"{step_key}.json"
        if not target.is_file():
            return None
        return json.loads(target.read_text(encoding="utf-8"))["digest"]

    def put_release(self, scope: str, name: str, record: dict[str, Any]) -> Path:
        with self._lock:
            folder = self.releases / scope
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / f"{name}.release.json"
            tmp = target.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(tmp, target)
            return target

    def get_release(self, scope: str, name: str) -> dict[str, Any]:
        target = self.releases / scope / f"{name}.release.json"
        return json.loads(target.read_text(encoding="utf-8"))

    def put_ref(self, scope: str, name: str, digest: str) -> Path:
        with self._lock:
            folder = self.refs / scope
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            payload = digest.encode("utf-8")
            tmp = target.with_suffix(".tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, target)
            return target

    def get_ref(self, scope: str, name: str) -> str | None:
        target = self.refs / scope / name
        if not target.is_file():
            return None
        return target.read_text(encoding="utf-8").strip()

    def read_ref(self, scope: str, name: str) -> bytes | None:
        digest = self.get_ref(scope, name)
        if digest is None:
            return None
        return self.get_blob(digest)


# ---------------------------------------------------------------- 执行记录


@dataclass
class StepRecord:
    key: str
    decl: ArtifactDecl
    status: str  # reused | rebuilt | blocked | invalidated
    facts: list[Fact] = field(default_factory=list)
    dynamic_paths: tuple[str, ...] = ()
    input_digests: tuple[str, ...] = ()
    digest: str | None = None
    action_version: str = ""
    attempts: int = 0
    note: str = ""


@dataclass
class BuildReport:
    run_id: str
    site: str
    status: str  # published | refused | failed
    steps: list[StepRecord] = field(default_factory=list)
    ignored_changes: list[dict[str, str]] = field(default_factory=list)
    boundary_invalidations: list[dict[str, Any]] = field(default_factory=list)
    published: list[str] = field(default_factory=list)
    error: str | None = None
    recipe_source: str | None = None
    config_fingerprint: str = ""

    def find_step(self, name: str) -> StepRecord | None:
        for step in self.steps:
            if step.decl.name == name:
                return step
        return None


# ---------------------------------------------------------------- 引擎


class Engine:
    def __init__(self, recipe: Recipe, fs, catalog: dict[str, Any], logical_files: dict[str, str],
                 store: Store):
        validate_recipe(recipe)
        self.recipe = recipe
        self.fs = fs
        self.catalog = catalog
        self.logical_files = logical_files
        self.store = store

    # ------------------------------------------------------ 依赖与计划
    def _decl(self, scope: str, name: str) -> ArtifactDecl:
        decl = self.recipe.find_artifact(scope, name)
        if decl is None:
            raise DependencyCycleError(
                [f"{scope}::{name}"], recipe=self.recipe.source
            )
        return decl

    def static_deps(self, decl: ArtifactDecl) -> list[ArtifactRef]:
        refs: list[ArtifactRef] = []
        for expr in decl.args:
            refs.extend(_collect_refs(expr))
        if decl.by is not None:
            refs.extend(_collect_refs(decl.by))
        for guard in decl.guards:
            refs.extend(_collect_refs(guard.include))
        return refs

    def plan(self, scope: str) -> list[ArtifactDecl]:
        """按静态引用做拓扑排序，给出执行顺序。"""
        order: list[ArtifactDecl] = []
        seen: set[str] = set()
        visiting: list[str] = []

        def visit(decl: ArtifactDecl) -> None:
            key = f"{decl.scope}::{decl.name}"
            if key in seen:
                return
            if key in visiting:
                cycle = visiting[visiting.index(key):] + [key]
                raise DependencyCycleError(cycle, recipe=self.recipe.source, line=decl.line)
            visiting.append(key)
            for ref in self.static_deps(decl):
                ref_scope = ref.scope or decl.scope
                visit(self._decl(ref_scope, ref.name))
            visiting.pop()
            seen.add(key)
            order.append(decl)

        for block in self.recipe.scopes:
            if block.name == scope:
                for decl in block.artifacts:
                    visit(decl)
        return order

    # ------------------------------------------------------ 单步执行
    def _make_context(self, config: dict[str, Any], scope: str,
                      artifacts: dict[str, Any],
                      structured: dict[str, Any] | None = None) -> Context:
        return Context(
            fs=self.fs,
            config=config,
            catalog=self.catalog,
            logical_files=self.logical_files,
            recipe_source=self.recipe.source,
            artifacts=artifacts,
            structured=structured if structured is not None else {},
            current_scope=scope,
        )

    def _step_key(self, decl: ArtifactDecl, ctx: Context,
                  input_digests: list[str], by_value: Any) -> str:
        # 缓存键只包含决定产物的输入：配方、操作版本、上游摘要、实际观察事实、
        # 站点选择与构建配置。run_id 是构建身份，只进来源记录，不进缓存键。
        cache_config = {
            key: value for key, value in ctx.config.items() if key != "run_id"
        }
        payload = {
            "recipe": self.recipe.content_hash,
            "scope": decl.scope,
            "artifact": decl.name,
            "op": decl.op,
            "op_version": ACTION_VERSIONS[decl.op],
            "inputs": sorted(input_digests),
            "by": _stable_json(by_value),
            "facts": sorted(fact.token() for fact in ctx.facts),
            "config_fp": hashlib.sha256(
                _stable_json(cache_config).encode("utf-8")
            ).hexdigest()[:16],
        }
        return hashlib.sha256(_stable_json(payload).encode("utf-8")).hexdigest()

    def run_step(self, decl: ArtifactDecl, config: dict[str, Any], scope: str,
                 artifacts: dict[str, Any], record: StepRecord,
                 structured: dict[str, Any] | None = None) -> str:
        """执行一个步骤，返回步骤缓存键；命中缓存则不重算。"""
        structured = structured if structured is not None else {}
        ctx = self._make_context(config, scope, artifacts, structured)
        if decl.by is not None:
            ctx._by_value = ctx.eval(decl.by)

        # 1) 观察阶段：只触发 read/exists/list_dir 等文件观察与守卫，
        #    parse/select/collect 等合成操作留给第 4 步单次执行，避免事实被覆盖。
        evaluated = [self._eval_observable(ctx, arg) for arg in decl.args]
        included = list(evaluated)
        guard_decisions = []
        for guard in decl.guards:
            before = len(ctx.facts)
            path_value = str(self._eval_observable(ctx, guard.path))
            guard_facts = ctx.facts[before:]
            exists_fact = next(
                (f for f in reversed(guard_facts) if f.path == path_value), None
            )
            taken = bool(exists_fact and exists_fact.kind != "absent")
            guard_decisions.append({"line": guard.line, "path": path_value, "taken": taken})
            if taken:
                included.append(self._eval_observable(ctx, guard.include))

        # 2) 上游制品摘要（活动输入链）
        input_digests = []
        for ref in self.static_deps(decl):
            ref_scope = ref.scope or scope
            data = artifacts[f"{ref_scope}::{ref.name}"]
            input_digests.append(digest_text(data if isinstance(data, str) else _stable_json(data)))

        # 3) 先算一次缓存键（观察阶段事实）；命中即复用等同产物
        record.facts = list(ctx.facts)
        record.dynamic_paths = tuple(sorted(ctx.dynamic_paths))
        key = self._step_key(decl, ctx, input_digests, ctx._by_value)
        record.input_digests = tuple(sorted(input_digests))
        record.action_version = ACTION_VERSIONS[decl.op]
        if self._try_reuse(decl, key, scope, artifacts, structured, record):
            return key

        # 4) 未命中：单次执行白名单合成操作（select 的文件事实在此登记）
        data = self._invoke(decl, ctx, included)
        # 合成操作内部产生的事实合并回步骤记录，并重算包含全部事实的缓存键
        record.facts = list(ctx.facts)
        record.dynamic_paths = tuple(sorted(ctx.dynamic_paths))
        key = self._step_key(decl, ctx, input_digests, ctx._by_value)
        record.key = key
        if self._try_reuse(decl, key, scope, artifacts, structured, record):
            return key

        if isinstance(data, str):
            blob = data.encode("utf-8")
        else:
            blob = _stable_json(data).encode("utf-8")
        provenance = {
            "run_step": {
                "recipe": self.recipe.source,
                "line": decl.line,
                "op": decl.op,
                "op_version": ACTION_VERSIONS[decl.op],
                "scope": decl.scope,
                "artifact": decl.name,
                "input_digests": record.input_digests,
                "facts": [
                    {
                        "kind": fact.kind,
                        "path": fact.path,
                        "sha256": fact.sha256,
                        "line": fact.line,
                    }
                    for fact in ctx.facts
                ],
                "dynamic_paths": record.dynamic_paths,
                "guard_decisions": guard_decisions,
                "by": _stable_json(ctx._by_value),
                "config_fingerprint": _config_fingerprint(config),
            }
        }
        digest = self.store.put_blob(blob, provenance)
        self.store.put_step_index(key, digest)
        record.status = "rebuilt"
        record.digest = digest
        if isinstance(data, str):
            artifacts[f"{scope}::{decl.name}"] = data
        else:
            artifacts[f"{scope}::{decl.name}"] = blob.decode("utf-8")
            structured[f"{scope}::{decl.name}"] = data
        return key

    def _try_reuse(self, decl: ArtifactDecl, key: str, scope: str,
                   artifacts: dict[str, Any], structured: dict[str, Any],
                   record: StepRecord) -> bool:
        """命中步骤缓存则恢复制品（含结构化中间值），返回是否命中。"""
        digest = self.store.get_step_index(key)
        if digest is None:
            return False
        blob = self.store.get_blob(digest)
        if blob is None:
            return False
        record.key = key
        record.status = "reused"
        record.digest = digest
        record.facts = list(record.facts)
        text = blob.decode("utf-8")
        artifacts[f"{scope}::{decl.name}"] = text
        if decl.op in ("parse", "select"):
            structured[f"{scope}::{decl.name}"] = json.loads(text)
        return True

    def _eval_observable(self, ctx: Context, expr) -> Any:
        """只求值文件观察与普通表达式；合成操作调用返回占位符，延迟到 _invoke。"""
        from .model import Call as CallNode, Concat as ConcatNode, FieldAccess as FieldNode, ListLit as ListNode

        if isinstance(expr, CallNode):
            if expr.func in OBSERVATION_FUNCS:
                return ctx.eval_call(expr)
            # 合成操作（parse/select/collect）不在观察阶段执行
            return {"__deferred_op__": expr.func, "line": expr.line}
        if isinstance(expr, (ConcatNode, ListNode)):
            items = expr.parts if isinstance(expr, ConcatNode) else expr.items
            values = [self._eval_observable(ctx, item) for item in items]
            if isinstance(expr, ConcatNode):
                return "".join(str(value) for value in values)
            return values
        if isinstance(expr, FieldNode):
            return ctx.eval(expr)
        return ctx.eval(expr)

    def _invoke(self, decl: ArtifactDecl, ctx: Context, included: list[Any]) -> Any:
        call = Call(line=decl.op_line, func=decl.op, args=decl.args, by=decl.by)
        if decl.op in ("parse", "select"):
            # 统一走白名单调用入口，保证 select 的文件内容事实进入 ctx.facts
            return ctx.eval_call(call)
        if decl.op == "collect":
            from .actions import ReadContent, _flatten

            chunks: list[str] = []
            for value in included:
                value = self._materialize(ctx, value)
                # select 选出的 artefacts 是 ["scope::name"] 形式的命名引用；
                # 在 collect 这一刻沿活动输入链解析，动态环也只在此刻才能暴露。
                if isinstance(value, dict) and "artefacts" in value:
                    for ref_name in value["artefacts"]:
                        chunks.extend(_flatten(self._resolve_named_ref(ctx, ref_name, decl)))
                    continue
                for piece in _flatten(value):
                    if isinstance(piece, ReadContent):
                        # read() 已读出并登记过事实，直接使用文本
                        chunks.append(piece.text)
                    elif isinstance(piece, str) and "::" in piece:
                        # 命名制品引用：沿活动输入链解析（动态环在此暴露）
                        chunks.append(self._resolve_named_ref(ctx, piece, decl))
                    elif isinstance(piece, str) and self._looks_like_path(piece):
                        # select 名单里的裸路径：读取实际内容并闭合内容事实
                        chunks.append(self._read_path(ctx, piece, decl))
                    else:
                        chunks.append(str(piece))
            return "".join(
                chunk if chunk.endswith("\n") else chunk + "\n" for chunk in chunks
            )
        raise ValueError(f"未实现的合成操作：{decl.op}")

    @staticmethod
    def _looks_like_path(piece: str) -> bool:
        text = piece.strip()
        if not text or "\n" in text:
            return False
        return "/" in text or text.endswith((".txt", ".json", ".md", ".cfg"))

    def _read_path(self, ctx: Context, path: str, decl: ArtifactDecl) -> str:
        candidate = path.strip()
        observation = ctx.fs.observe(candidate)
        if not observation.exists:
            ctx._record(Fact(kind="absent", path=candidate, line=decl.line))
            raise FileNotFoundError(f"collect 引用的素材不存在：{candidate}")
        ctx._record(
            Fact(
                kind="content",
                path=candidate,
                sha256=observation.sha256,
                size=observation.size,
                line=decl.line,
            )
        )
        ctx.dynamic_paths.add(candidate)
        return observation.data.decode("utf-8")

    def _materialize(self, ctx: Context, value: Any) -> Any:
        """把观察阶段留下的延迟占位符还原为真实值。"""
        if isinstance(value, dict) and set(value) == {"__deferred_op__", "line"}:
            # 延迟的合成操作实际上已作为上游步骤建制品，正常情况下不会走到这里
            raise ValueError(
                f"行 {value['line']} 的 {value['__deferred_op__']} 未作为独立步骤建立"
            )
        if isinstance(value, list):
            return [self._materialize(ctx, item) for item in value]
        return value

    def _resolve_named_ref(self, ctx: Context, ref_name: str, decl: ArtifactDecl) -> str:
        if "::" in ref_name:
            ref_scope, name = ref_name.split("::", 1)
        else:
            ref_scope, name = decl.scope, ref_name
        key = f"{ref_scope}::{name}"
        if key in ctx.resolution_stack:
            cycle = list(ctx.resolution_stack[ctx.resolution_stack.index(key):]) + [key]
            raise DependencyCycleError(
                cycle, recipe=self.recipe.source, line=decl.line
            )
        # 引用指向当前正在构建的制品：索引生成后才由数据显出来的自依赖环
        if key == f"{decl.scope}::{decl.name}":
            raise DependencyCycleError(
                [key, key], recipe=self.recipe.source, line=decl.line
            )
        if key not in ctx.artifacts:
            from .errors import UnresolvedReferenceError

            raise UnresolvedReferenceError(
                f"动态选择引用了不可用的制品 {key}，活动输入链无法支撑该目标",
                recipe=self.recipe.source,
                line=decl.line,
            )
        ctx.resolution_stack = ctx.resolution_stack + (key,)
        try:
            data = ctx.artifacts[key]
        finally:
            ctx.resolution_stack = ctx.resolution_stack[:-1]
        return data if isinstance(data, str) else _stable_json(data)

    # ------------------------------------------------------ 整次构建
    def build(self, run_id: str, config: dict[str, Any], scope: str,
              publish_dir: Path | str | None = None,
              baseline_snapshot: dict[str, str] | None = None,
              extra_observed: set[str] | None = None) -> BuildReport:
        report = BuildReport(
            run_id=run_id,
            site=config.get("site", ""),
            status="failed",
            recipe_source=self.recipe.source,
            config_fingerprint=_config_fingerprint(config),
        )
        artifacts: dict[str, Any] = {}
        structured: dict[str, Any] = {}
        order = self.plan(scope)
        try:
            for decl in order:
                record = StepRecord(key="", decl=decl, status="blocked")
                report.steps.append(record)
                self.run_step(decl, config, scope, artifacts, record,
                              structured=structured)

            # 动态环在命名引用解析点抛出；这里做发布前的边界校验
            if baseline_snapshot is not None:
                self._check_boundaries(
                    report, baseline_snapshot, order, config, scope,
                    artifacts, extra_observed or set(),
                )

            # 发布资格：所有步骤闭合且边界有效，原子落盘
            self._publish(scope, artifacts, report, config, publish_dir)
            report.status = "published"
        except BoundaryInvalidatedError as exc:
            report.status = "refused"
            report.error = exc.format()
            report.boundary_invalidations.append(
                {"message": exc.message, "facts": [f.token() for f in exc.facts]}
            )
        except (DependencyCycleError, ObservationUnstableError, PublishRefusedError) as exc:
            report.status = "failed"
            report.error = exc.format()
        except (FileNotFoundError, KeyError, ValueError) as exc:
            report.status = "failed"
            report.error = str(exc)
        return report

    # ------------------------------------------------------ 边界与重做
    def _check_boundaries(self, report: BuildReport, baseline: dict[str, str],
                          order: list[ArtifactDecl], config: dict[str, Any],
                          scope: str, artifacts: dict[str, Any],
                          extra_observed: set[str]) -> None:
        current = self.fs.snapshot_paths()
        # 进入过事实链的路径（含显式负观察）；这些路径上的变化构成边界失效
        observed_paths = {
            fact.path for step in report.steps for fact in step.facts
        } | extra_observed
        invalid: list[Fact] = []
        changed_observed: list[dict[str, str]] = []
        for path in sorted(observed_paths):
            old_hash = baseline.get(path)
            new_hash = current.get(path)
            if old_hash == new_hash:
                continue
            changed_observed.append({"path": path, "old": str(old_hash), "new": str(new_hash)})
            if new_hash is None:
                kind = "absent"
            elif old_hash is None:
                kind = "exists"
            else:
                kind = "content"
            invalid.append(Fact(kind=kind, path=path, sha256=new_hash))
        # 其余路径上的变化不影响任何步骤，归类为显式「忽略变化」
        for path in sorted(set(current) | set(baseline)):
            if path in observed_paths:
                continue
            if baseline.get(path) != current.get(path):
                report.ignored_changes.append(
                    {
                        "path": path,
                        "reason": "路径未进入任何步骤的观察事实链，目录读取顺序不参与结果",
                    }
                )
        if invalid:
            existence_flip = any(f.kind in ("exists", "absent") for f in invalid)
            report.boundary_invalidations.append(
                {
                    "message": "构建中途观察事实变化，原条件判断与缓存前提失效",
                    "paths": [item["path"] for item in changed_observed],
                    "existence_flip": existence_flip,
                    "facts": [f.token() for f in invalid],
                }
            )
            raise BoundaryInvalidatedError(
                "边界失效：观察到的文件在构建期间变化，拒绝发布",
                facts=invalid,
                recipe=self.recipe.source,
            )

    # ------------------------------------------------------ 发布
    def _publish(self, scope: str, artifacts: dict[str, Any], report: BuildReport,
                 config: dict[str, Any], publish_dir: Path | str | None) -> None:
        for block in self.recipe.scopes:
            if block.name != scope:
                continue
            for pub in block.publishes:
                key = f"{scope}::{pub.ref.name}"
                data = artifacts[key]
                payload = (
                    data.encode("utf-8")
                    if isinstance(data, str)
                    else _stable_json(data).encode("utf-8")
                )
                digest = hashlib.sha256(payload).hexdigest()
                # blob 不可变；release 记录每次发布的完整来源
                self.store.put_blob(payload, {"note": "immutable artifact blob"})
                release = {
                    "run_id": report.run_id,
                    "recipe": self.recipe.source,
                    "recipe_content_hash": self.recipe.content_hash,
                    "publish_line": pub.line,
                    "scope": scope,
                    "artifact": pub.ref.name,
                    "digest": digest,
                    "site": report.site,
                    "config_fingerprint": report.config_fingerprint,
                    "ignored_changes": report.ignored_changes,
                    "steps": [
                        {
                            "artifact": s.decl.name,
                            "line": s.decl.line,
                            "op": s.decl.op,
                            "op_version": s.action_version,
                            "status": s.status,
                            "key": s.key,
                            "attempts": s.attempts,
                            "facts": [
                                {
                                    "kind": f.kind,
                                    "path": f.path,
                                    "sha256": f.sha256,
                                    "size": f.size,
                                    "line": f.line,
                                }
                                for f in s.facts
                            ],
                            "dynamic_paths": list(s.dynamic_paths),
                        }
                        for s in report.steps
                    ],
                }
                self.store.put_ref(scope, pub.ref.name, digest)
                self.store.put_release(scope, pub.ref.name, release)
                report.published.append(key)
                if publish_dir is not None:
                    folder = Path(publish_dir)
                    folder.mkdir(parents=True, exist_ok=True)
                    target = folder / f"{scope}__{pub.ref.name}.pkg"
                    tmp = target.with_suffix(".tmp")
                    tmp.write_bytes(payload)
                    os.replace(tmp, target)
                    sidecar = target.with_suffix(".prov.json")
                    sidecar.write_text(
                        json.dumps(release, ensure_ascii=False, indent=2, sort_keys=True),
                        encoding="utf-8",
                    )

    def provenance(self, scope: str, name: str) -> dict[str, Any]:
        if self.store.get_ref(scope, name) is None:
            raise KeyError(f"没有已发布的制品 {scope}::{name}")
        return self.store.get_release(scope, name)


def _collect_refs(expr) -> list[ArtifactRef]:
    from .model import Concat as ConcatNode, FieldAccess as FieldNode, ListLit as ListNode

    out: list[ArtifactRef] = []
    if isinstance(expr, ArtifactRef):
        out.append(expr)
    elif isinstance(expr, Call):
        for arg in expr.args:
            out.extend(_collect_refs(arg))
    elif isinstance(expr, (ConcatNode, ListNode)):
        items = expr.parts if isinstance(expr, ConcatNode) else expr.items
        for item in items:
            out.extend(_collect_refs(item))
    elif isinstance(expr, FieldNode):
        out.extend(_collect_refs(expr.value))
    return out


def _config_fingerprint(config: dict[str, Any]) -> str:
    return hashlib.sha256(_stable_json(config).encode("utf-8")).hexdigest()[:16]
