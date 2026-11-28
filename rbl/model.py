"""配方的语法树与观察事实模型。"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Expr:
    """表达式基类；line 指向配方中的声明行。"""

    line: int


@dataclass(frozen=True)
class LogicalRef(Expr):
    """logical <name>：由设备目录提供的逻辑输入。"""

    name: str


@dataclass(frozen=True)
class ConfigRef(Expr):
    """config.<field>：构建配置字段。"""

    field: str


@dataclass(frozen=True)
class ArtifactRef(Expr):
    """<scope>::<name> 或同作用域内的 <name>。"""

    name: str
    scope: str | None = None


@dataclass(frozen=True)
class StringLit(Expr):
    value: str


@dataclass(frozen=True)
class ListLit(Expr):
    items: tuple[Expr, ...]


@dataclass(frozen=True)
class Call(Expr):
    """白名单函数调用，如 read(...)、exists(...)、collect(...)。"""

    func: str
    args: tuple[Expr, ...]
    by: "Expr | None" = None


@dataclass(frozen=True)
class Concat(Expr):
    """a + b 形式的路径拼接。"""

    parts: tuple[Expr, ...]


@dataclass(frozen=True)
class FieldAccess(Expr):
    """selected.files 形式的字段访问。"""

    value: Expr
    field: str


@dataclass(frozen=True)
class Guard:
    """when exists(path) include <expr>：负观察也会被记录。"""

    path: Expr
    include: Expr
    line: int


@dataclass(frozen=True)
class ArtifactDecl:
    name: str
    scope: str
    op: str
    args: tuple[Expr, ...]
    by: Expr | None
    guards: tuple[Guard, ...]
    line: int
    op_line: int


@dataclass(frozen=True)
class PublishDecl:
    ref: ArtifactRef
    line: int


class ScopeBlock:
    """解析期间可变，解析完成后以 tuple 形式暴露。"""

    def __init__(self, name: str, line: int):
        self.name = name
        self.line = line
        self.artifacts: tuple[ArtifactDecl, ...] = ()
        self.publishes: tuple[PublishDecl, ...] = ()


@dataclass(frozen=True)
class Recipe:
    source: str
    text: str
    content_hash: str
    scopes: tuple[ScopeBlock, ...]

    def all_artifacts(self):
        for block in self.scopes:
            for decl in block.artifacts:
                yield decl

    def find_artifact(self, scope: str, name: str) -> ArtifactDecl | None:
        for block in self.scopes:
            if block.name == scope:
                for decl in block.artifacts:
                    if decl.name == name:
                        return decl
        return None


# ---------------------------------------------------------------- 观察事实


@dataclass(frozen=True)
class Fact:
    """一次实际文件观察的确定性记录。

    kind:
      content   读取或构建时纳入产物的文件（含 sha256）
      exists    存在性判断为真
      absent    存在性判断为假（负观察，同样入链）
      listing   目录清单观察（仅当配方真正消费清单时才记录）
    """

    kind: str
    path: str
    sha256: str | None = None
    size: int | None = None
    line: int | None = None

    def token(self) -> str:
        if self.kind == "content":
            return f"content:{self.path}:{self.sha256}"
        if self.kind == "absent":
            return f"absent:{self.path}"
        if self.kind == "exists":
            return f"exists:{self.path}:{self.sha256}"
        if self.kind == "listing":
            return f"listing:{self.path}:{self.sha256}"
        raise ValueError(f"未知观察类型：{self.kind}")
