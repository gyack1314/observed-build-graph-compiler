"""配方允许执行的合成操作与表达式求值。

操作全部是纯函数式合成：读素材、读命名制品、组合文本，不存在 shell 或
任意进程入口。每个操作带显式版本号；版本升级会自动改变步骤缓存键。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .errors import RecipeValidationError, UnresolvedReferenceError
from .fs import digest_text
from .model import (
    ArtifactRef,
    Call,
    Concat,
    ConfigRef,
    Expr,
    Fact,
    FieldAccess,
    ListLit,
    LogicalRef,
    StringLit,
)

# 白名单：函数名 -> 版本。read/exists/list_dir 是观察函数，parse/select/
# collect 是合成操作；版本变化会进入缓存键，保证步骤版本可追溯。
ACTION_VERSIONS: dict[str, str] = {
    "parse": "1.0",
    "select": "1.0",
    "collect": "1.1",
    "read": "1.0",
    "exists": "1.0",
    "list_dir": "1.0",
}

OBSERVATION_FUNCS = frozenset({"read", "exists", "list_dir"})


@dataclass(frozen=True)
class ReadContent:
    """read() 已读出的文本，collect 不再把它当作路径重复解析。"""

    text: str

    def __str__(self) -> str:
        return self.text


@dataclass
class Context:
    """一次步骤求值的上下文。"""

    fs: Any
    config: dict[str, Any]
    catalog: dict[str, Any]
    logical_files: dict[str, str]
    recipe_source: str
    artifacts: dict[str, Any]  # "scope::name" -> 已建制品数据（文本）
    current_scope: str
    structured: dict[str, Any] = field(default_factory=dict)  # 结构化中间值
    facts: list[Fact] = field(default_factory=list)
    # 动态解析出的额外文件依赖（路径集合），用于在发布前闭合依赖
    dynamic_paths: set[str] = field(default_factory=set)
    # select 步骤的 by 表达式由引擎求值后注入
    _by_value: Any = None
    # 动态命名引用的解析链，用于检测索引生成后才显出来的依赖环
    resolution_stack: tuple[str, ...] = ()

    # ---------------------------------------------------------- 引用解析
    def resolve_artifact(self, ref: ArtifactRef) -> Any:
        scope = ref.scope or self.current_scope
        key = f"{scope}::{ref.name}"
        if key not in self.artifacts:
            raise UnresolvedReferenceError(
                f"制品 {key} 尚未建立或在可见作用域中不存在",
                recipe=self.recipe_source,
                line=ref.line,
            )
        return self.artifacts[key]

    def _record(self, fact: Fact) -> None:
        self.facts.append(fact)

    def observe_content(self, path: str, line: int | None) -> str:
        observation = self.fs.observe(path)
        if not observation.exists:
            # 配方把该路径当作必需输入，缺失即显式负观察后报错
            self._record(Fact(kind="absent", path=path, line=line))
            raise FileNotFoundError(f"配方输入不存在：{path}")
        text = observation.data.decode("utf-8")
        self._record(
            Fact(
                kind="content",
                path=path,
                sha256=observation.sha256,
                size=observation.size,
                line=line,
            )
        )
        self.dynamic_paths.add(path)
        return text

    # ---------------------------------------------------------- 表达式
    def eval(self, expr: Expr) -> Any:
        if isinstance(expr, StringLit):
            return expr.value
        if isinstance(expr, ConfigRef):
            if expr.field not in self.config:
                raise RecipeValidationError(
                    f"配置缺少字段 config.{expr.field}",
                    recipe=self.recipe_source,
                    line=expr.line,
                )
            return self.config[expr.field]
        if isinstance(expr, LogicalRef):
            if expr.name not in self.logical_files:
                raise UnresolvedReferenceError(
                    f"逻辑输入 {expr.name!r} 未在设备目录中登记",
                    recipe=self.recipe_source,
                    line=expr.line,
                )
            return {"__logical__": expr.name}
        if isinstance(expr, ArtifactRef):
            key = f"{expr.scope or self.current_scope}::{expr.name}"
            if key in self.structured:
                return self.structured[key]
            return self.resolve_artifact(expr)
        if isinstance(expr, ListLit):
            return [self.eval(item) for item in expr.items]
        if isinstance(expr, Concat):
            return "".join(str(self.eval(part)) for part in expr.parts)
        if isinstance(expr, FieldAccess):
            value = self.eval(expr.value)
            if isinstance(value, dict) and expr.field in value:
                return value[expr.field]
            # 结构化中间制品（parse/select 结果）保留在独立通道中
            if isinstance(expr.value, ArtifactRef):
                key = f"{expr.value.scope or self.current_scope}::{expr.value.name}"
                structured = self.structured.get(key)
                if isinstance(structured, dict) and expr.field in structured:
                    return structured[expr.field]
            raise RecipeValidationError(
                f"值上不存在字段 .{expr.field}",
                recipe=self.recipe_source,
                line=expr.line,
            )
        if isinstance(expr, Call):
            return self.eval_call(expr)
        raise RecipeValidationError(
            f"无法求值的表达式类型 {type(expr).__name__}",
            recipe=self.recipe_source,
            line=getattr(expr, "line", None),
        )

    def eval_call(self, call: Call) -> Any:
        func = call.func
        if func not in ACTION_VERSIONS:
            raise RecipeValidationError(
                f"操作 {func!r} 不在允许的合成操作白名单内",
                recipe=self.recipe_source,
                line=call.line,
            )
        if func == "read":
            (path,) = (self.eval(arg) for arg in call.args)
            return ReadContent(self.observe_content(str(path), call.line))
        if func == "exists":
            (path,) = (self.eval(arg) for arg in call.args)
            return self._eval_exists(str(path), call.line)
        if func == "list_dir":
            (path,) = (self.eval(arg) for arg in call.args)
            return self._eval_listing(str(path), call.line)
        if func == "parse":
            return self._op_parse(call)
        if func == "select":
            return self._op_select(call, by_value=self._by_value)
        if func == "collect":
            return self._op_collect(call)
        raise RecipeValidationError(
            f"操作 {func!r} 不能在此位置使用",
            recipe=self.recipe_source,
            line=call.line,
        )

    def _eval_exists(self, path: str, line: int) -> bool:
        observation = self.fs.observe(path)
        if observation.exists:
            self._record(
                Fact(
                    kind="exists",
                    path=path,
                    sha256=observation.sha256,
                    size=observation.size,
                    line=line,
                )
            )
            self.dynamic_paths.add(path)
        else:
            # 明确的负观察：文件后来出现必须使该判断失效
            self._record(Fact(kind="absent", path=path, line=line))
        return observation.exists

    def _eval_listing(self, path: str, line: int) -> list[str]:
        names = list(self.fs.list_dir(path))
        joined = "\n".join(names)
        self._record(
            Fact(
                kind="listing",
                path=path.rstrip("/") or ".",
                sha256=digest_text(joined),
                size=len(names),
                line=line,
            )
        )
        return names

    # ---------------------------------------------------------- 合成操作
    def _op_parse(self, call: Call) -> dict[str, Any]:
        # parse(logical vendor_table)：读取设备目录并绑定逻辑输入
        if len(call.args) != 1 or not isinstance(call.args[0], LogicalRef):
            raise RecipeValidationError(
                "parse 只接受单个 logical 输入",
                recipe=self.recipe_source,
                line=call.line,
            )
        logical = call.args[0]
        if logical.name not in self.logical_files:
            raise UnresolvedReferenceError(
                f"逻辑输入 {logical.name!r} 未在设备目录中登记",
                recipe=self.recipe_source,
                line=call.line,
            )
        catalog_path = self.logical_files[logical.name]
        text = self.observe_content(catalog_path, call.line)
        catalog = json.loads(text)
        stations = catalog.get("stations", {})
        return {
            "stations": stations,
            "catalog_path": catalog_path,
            "operations": catalog.get("operations", {}),
        }

    def _op_select(self, call: Call, by_value: Any = None) -> dict[str, Any]:
        if len(call.args) != 1:
            raise RecipeValidationError(
                "select 需要一个上游制品参数",
                recipe=self.recipe_source,
                line=call.line,
            )
        index = self.eval(call.args[0])
        if not isinstance(index, dict) or "stations" not in index:
            raise RecipeValidationError(
                "select 的上游必须是 parse 产生的索引",
                recipe=self.recipe_source,
                line=call.line,
            )
        site = self.config["site"] if by_value is None else by_value
        if not isinstance(site, str):
            raise RecipeValidationError(
                "select 的 by 表达式必须解析为站点名字符串",
                recipe=self.recipe_source,
                line=call.line,
            )
        return self._select_with(index, site, call.line)

    def _select_with(self, index: dict[str, Any], site: str, line: int) -> dict[str, Any]:
        stations = index["stations"]
        if site not in stations:
            raise RecipeValidationError(
                f"设备目录中没有站点 {site!r}", recipe=self.recipe_source, line=line
            )
        entry = stations[site]
        files = list(entry.get("files", []))
        # 前置清单决定下一组输入：在 select 这一刻读取并闭合每个被选文件的
        # 内容事实，缓存键因此绑定实际文件，而不只是目录里最外层的名单。
        for path in files:
            self.observe_content(path, line)
        return {
            "site": site,
            "files": files,
            "artefacts": list(entry.get("artefacts", [])),
        }

    def _op_collect(self, call: Call) -> str:
        chunks: list[str] = []
        for arg in call.args:
            value = self.eval(arg)
            chunks.extend(_flatten(value))
        return "".join(chunk if chunk.endswith("\n") else chunk + "\n" for chunk in chunks)


def _flatten(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            out.extend(_flatten(item))
        return out
    if isinstance(value, dict):
        # 制品引用型字段（artefacts）可能指向命名制品，由 Context 提前解析为字符串
        return [json.dumps(value, ensure_ascii=False, sort_keys=True)]
    return [str(value)]


# ------------------------------------------------------------ 静态校验


def validate_recipe(recipe) -> None:
    """发布前的静态语义检查；动态数据环在执行期才能暴露。"""
    declared: set[str] = set()
    for block in recipe.scopes:
        for decl in block.artifacts:
            key = f"{block.name}::{decl.name}"
            if key in declared:
                raise RecipeValidationError(
                    f"作用域 {block.name} 中制品 {decl.name} 重复声明",
                    recipe=recipe.source,
                    line=decl.line,
                )
            declared.add(key)
            if decl.op not in ACTION_VERSIONS:
                raise RecipeValidationError(
                    f"操作 {decl.op!r} 不在允许的合成操作白名单内",
                    recipe=recipe.source,
                    line=decl.op_line,
                )
            for expr in decl.args:
                _validate_expr(recipe, expr, declared)
            if decl.by is not None:
                _validate_expr(recipe, decl.by, declared)
            for guard in decl.guards:
                _validate_expr(recipe, guard.path, declared)
                _validate_expr(recipe, guard.include, declared)
    for block in recipe.scopes:
        for pub in block.publishes:
            key = f"{pub.ref.scope or block.name}::{pub.ref.name}"
            if key not in declared:
                raise RecipeValidationError(
                    f"publish 引用了未声明的制品 {key}",
                    recipe=recipe.source,
                    line=pub.line,
                )


def _validate_expr(recipe, expr: Expr, declared: set[str]) -> None:
    if isinstance(expr, Call):
        if expr.func not in ACTION_VERSIONS:
            raise RecipeValidationError(
                f"函数 {expr.func!r} 不在允许的合成操作白名单内",
                recipe=recipe.source,
                line=expr.line,
            )
        for arg in expr.args:
            _validate_expr(recipe, arg, declared)
    elif isinstance(expr, ArtifactRef):
        if expr.scope is not None:
            key = f"{expr.scope}::{expr.name}"
            if key not in declared:
                raise UnresolvedReferenceError(
                    f"引用了尚未声明的制品 {key}",
                    recipe=recipe.source,
                    line=expr.line,
                )
    elif isinstance(expr, (ListLit, Concat)):
        items = expr.parts if isinstance(expr, Concat) else expr.items
        for item in items:
            _validate_expr(recipe, item, declared)
    elif isinstance(expr, FieldAccess):
        _validate_expr(recipe, expr.value, declared)
