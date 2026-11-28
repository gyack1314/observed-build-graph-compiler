"""配方构建的诊断类型。

每个错误都尽量携带配方文件与行号，便于从诊断结果追回到配方对应行。
"""
from __future__ import annotations


class RBLError(Exception):
    """所有 rbl 诊断的基类。"""

    def __init__(self, message: str, *, recipe: str | None = None, line: int | None = None):
        self.message = message
        self.recipe = recipe
        self.line = line
        super().__init__(self.format())

    def format(self) -> str:
        location = ""
        if self.recipe:
            location = self.recipe
            if self.line is not None:
                location = f"{self.recipe}:{self.line}"
            location = f"{location}: "
        return f"{location}{self.message}"


class RecipeSyntaxError(RBLError):
    """配方词法/语法不合法。"""


class RecipeValidationError(RBLError):
    """配方通过了解析但违反静态语义（未知操作、引用无法解析等）。"""


class UnknownOperationError(RecipeValidationError):
    """配方引用了不在合成操作白名单内的操作。"""


class UnresolvedReferenceError(RecipeValidationError):
    """命名制品或逻辑输入在可见作用域内无法解析。"""


class DependencyCycleError(RBLError):
    """索引生成后才由数据显出来的动态依赖环。"""

    def __init__(self, chain, *, recipe=None, line=None):
        self.chain = list(chain)
        arrow = " -> ".join(self.chain)
        super().__init__(f"检测到运行时依赖环：{arrow}", recipe=recipe, line=line)


class BoundaryInvalidatedError(RBLError):
    """条件判断所依据的存在性事实在构建中途翻转，原判断失效。"""

    def __init__(self, message, *, facts, recipe=None, line=None):
        self.facts = list(facts)
        super().__init__(message, recipe=recipe, line=line)


class ObservationUnstableError(RBLError):
    """重试预算耗尽后观察事实仍在变化，拒绝虚构稳定集合。"""


class PublishRefusedError(RBLError):
    """构建未通过边界校验，拒绝发布，旧制品保持不动。"""
