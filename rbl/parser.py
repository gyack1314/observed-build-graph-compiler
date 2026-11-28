"""buildspec 配方词法与语法分析。

语法（行导向，所有声明必须独占一行，前导空白仅用于排版）：

    scope <name>
    artifact <name> = <op>(<args...>) [by <expr>]
        when exists(<path expr>) include <expr>
    publish <scope>::<name>

表达式支持：字符串、字符串拼接 (+)、列表、config.<field>、logical <name>、
白名单函数调用、制品引用与字段访问。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from .errors import RecipeSyntaxError
from .model import (
    ArtifactDecl,
    ArtifactRef,
    Call,
    Concat,
    ConfigRef,
    FieldAccess,
    Guard,
    ListLit,
    LogicalRef,
    PublishDecl,
    Recipe,
    ScopeBlock,
    StringLit,
)

_TOKEN_RE = re.compile(
    r"""
      \s*(?:
        (?P<string>"(?:[^"\\]|\\.)*")
      | (?P<ident>[A-Za-z_][A-Za-z0-9_]*)
      | (?P<number>[0-9]+)
      | (?P<punct>[(){}\[\],:+*=.<>])
      )
    """,
    re.VERBOSE,
)


@dataclass
class Token:
    kind: str
    value: str
    line: int
    col: int


def _tokenize(text: str, source: str) -> list[Token]:
    tokens: list[Token] = []
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0]
        pos = 0
        while pos < len(line):
            if line[pos].isspace():
                pos += 1
                continue
            match = _TOKEN_RE.match(line, pos)
            if not match or match.end() == pos:
                raise RecipeSyntaxError(
                    f"无法识别的字符 {line[pos]!r}", recipe=source, line=lineno
                )
            kind = match.lastgroup
            value = match.group(kind)
            tokens.append(Token(kind, value, lineno, pos + 1))
            pos = match.end()
    tokens.append(Token("eof", "", len(text.splitlines()) + 1, 0))
    return tokens


class _Parser:
    def __init__(self, text: str, source: str):
        self.source = source
        self.tokens = _tokenize(text, source)
        self.pos = 0

    # ------------------------------------------------------------ 基础工具
    @property
    def cur(self) -> Token:
        return self.tokens[self.pos]

    def advance(self) -> Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def expect(self, kind: str, value: str | None = None) -> Token:
        tok = self.cur
        if tok.kind != kind or (value is not None and tok.value != value):
            wanted = value if value is not None else kind
            raise RecipeSyntaxError(
                f"期望 {wanted!r}，得到 {tok.value!r}",
                recipe=self.source,
                line=tok.line,
            )
        return self.advance()

    def accept(self, kind: str, value: str) -> bool:
        if self.cur.kind == kind and self.cur.value == value:
            self.advance()
            return True
        return False

    def expect_ident(self, what: str) -> Token:
        tok = self.cur
        if tok.kind != "ident":
            raise RecipeSyntaxError(
                f"期望{what}名称，得到 {tok.value!r}",
                recipe=self.source,
                line=tok.line,
            )
        return self.advance()

    # ------------------------------------------------------------ 表达式
    def parse_expr(self) -> "object":
        expr = self.parse_concat()
        return expr

    def parse_concat(self):
        first = self.parse_postfix()
        if not self.accept("punct", "+"):
            return first
        parts = [first]
        while True:
            parts.append(self.parse_postfix())
            if not self.accept("punct", "+"):
                break
        return Concat(line=first.line, parts=tuple(parts))

    def parse_postfix(self):
        expr = self.parse_primary()
        while self.accept("punct", "."):
            field_tok = self.expect_ident("字段")
            expr = FieldAccess(line=expr.line, value=expr, field=field_tok.value)
        return expr

    def parse_primary(self):
        tok = self.cur
        if tok.kind == "string":
            self.advance()
            value = _unquote(tok.value)
            return StringLit(line=tok.line, value=value)
        if tok.kind == "punct" and tok.value == "[":
            return self.parse_list()
        if tok.kind == "ident":
            # logical <name>
            if tok.value == "logical":
                self.advance()
                name = self.expect_ident("逻辑输入")
                return LogicalRef(line=tok.line, name=name.value)
            # config.field
            if tok.value == "config":
                self.advance()
                self.expect("punct", ".")
                field = self.expect_ident("配置字段")
                return ConfigRef(line=tok.line, field=field.value)
            # 函数调用或制品名
            self.advance()
            if self.cur.kind == "punct" and self.cur.value == "(":
                return self.parse_call(tok)
            # scope::name
            if self.cur.kind == "punct" and self.cur.value == ":":
                self.expect("punct", ":")
                self.expect("punct", ":")
                name_tok = self.expect_ident("制品名")
                return ArtifactRef(line=tok.line, scope=tok.value, name=name_tok.value)
            return ArtifactRef(line=tok.line, name=tok.value, scope=None)
        raise RecipeSyntaxError(
            f"无法解析的表达式起始 {tok.value!r}",
            recipe=self.source,
            line=tok.line,
        )

    def parse_list(self) -> ListLit:
        open_tok = self.expect("punct", "[")
        items = []
        if not (self.cur.kind == "punct" and self.cur.value == "]"):
            items.append(self.parse_expr())
            while self.accept("punct", ","):
                if self.cur.kind == "punct" and self.cur.value == "]":
                    break
                items.append(self.parse_expr())
        self.expect("punct", "]")
        return ListLit(line=open_tok.line, items=tuple(items))

    def parse_call(self, name_tok: Token) -> Call:
        self.expect("punct", "(")
        args = []
        by_expr = None
        if not (self.cur.kind == "punct" and self.cur.value == ")"):
            args.append(self.parse_expr())
            while self.accept("punct", ","):
                if self.cur.kind == "punct" and self.cur.value == ")":
                    break
                args.append(self.parse_expr())
        # select(index by config.site)：函数级 by 子句
        if self.cur.kind == "ident" and self.cur.value == "by":
            self.advance()
            by_expr = self.parse_expr()
        self.expect("punct", ")")
        return Call(
            line=name_tok.line, func=name_tok.value,
            args=tuple(args), by=by_expr,
        )

    # ------------------------------------------------------------ 声明
    def parse(self) -> Recipe:
        scopes: list[ScopeBlock] = []
        current: ScopeBlock | None = None
        while self.cur.kind != "eof":
            tok = self.cur
            if tok.kind != "ident":
                raise RecipeSyntaxError(
                    f"期望声明关键字，得到 {tok.value!r}",
                    recipe=self.source,
                    line=tok.line,
                )
            if tok.value == "scope":
                self.advance()
                name = self.expect_ident("作用域")
                current = ScopeBlock(name=name.value, line=tok.line)
                scopes.append(current)
            elif tok.value == "artifact":
                if current is None:
                    raise RecipeSyntaxError(
                        "artifact 声明必须位于某个 scope 之内",
                        recipe=self.source,
                        line=tok.line,
                    )
                decl = self.parse_artifact(current.name)
                current.artifacts = current.artifacts + (decl,)
            elif tok.value == "publish":
                if current is None:
                    raise RecipeSyntaxError(
                        "publish 声明必须位于某个 scope 之内",
                        recipe=self.source,
                        line=tok.line,
                    )
                pub = self.parse_publish()
                current.publishes = current.publishes + (pub,)
            elif tok.value == "when":
                raise RecipeSyntaxError(
                    "when 守卫必须紧跟在某个 artifact 声明之后",
                    recipe=self.source,
                    line=tok.line,
                )
            else:
                raise RecipeSyntaxError(
                    f"未知声明关键字 {tok.value!r}",
                    recipe=self.source,
                    line=tok.line,
                )
        if not scopes:
            raise RecipeSyntaxError("配方至少需要一个 scope 声明", recipe=self.source)
        text = self._raw_text
        return Recipe(
            source=self.source,
            text=text,
            content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            scopes=tuple(scopes),
        )

    def parse_artifact(self, scope: str) -> ArtifactDecl:
        head = self.expect("ident", "artifact")
        name = self.expect_ident("制品")
        self.expect("punct", "=")
        op_tok = self.expect_ident("合成操作")
        call = self.parse_call(op_tok)
        by_expr = call.by
        if self.cur.kind == "ident" and self.cur.value == "by":
            self.advance()
            by_expr = self.parse_expr()
        guards = []
        while self.cur.kind == "ident" and self.cur.value == "when":
            guards.append(self.parse_guard())
        return ArtifactDecl(
            name=name.value,
            scope=scope,
            op=call.func,
            args=call.args,
            by=by_expr,
            guards=tuple(guards),
            line=head.line,
            op_line=op_tok.line,
        )

    def parse_guard(self) -> Guard:
        when_tok = self.expect("ident", "when")
        exists_tok = self.expect_ident("exists")
        if exists_tok.value != "exists":
            raise RecipeSyntaxError(
                "when 守卫只支持 exists(...) 条件",
                recipe=self.source,
                line=exists_tok.line,
            )
        self.expect("punct", "(")
        path_expr = self.parse_expr()
        self.expect("punct", ")")
        self.expect("ident", "include")
        include_expr = self.parse_expr()
        return Guard(path=path_expr, include=include_expr, line=when_tok.line)

    def parse_publish(self) -> PublishDecl:
        tok = self.expect("ident", "publish")
        expr = self.parse_expr()
        if not isinstance(expr, ArtifactRef):
            raise RecipeSyntaxError(
                "publish 后必须是 <scope>::<artifact> 引用",
                recipe=self.source,
                line=tok.line,
            )
        return PublishDecl(ref=expr, line=tok.line)


def _unquote(literal: str) -> str:
    body = literal[1:-1]
    out = []
    i = 0
    escapes = {"n": "\n", "t": "\t", '"': '"', "\\": "\\"}
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append(escapes.get(nxt, nxt))
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def parse_recipe(text: str, source: str = "<recipe>") -> Recipe:
    parser = _Parser(text, source)
    parser._raw_text = text
    return parser.parse()


def parse_recipe_file(path) -> Recipe:
    from pathlib import Path

    path = Path(path)
    text = path.read_text(encoding="utf-8")
    return parse_recipe(text, source=str(path))
