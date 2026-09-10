"""``where_tags`` boolean query DSL over a segment's tag set.

Grammar (tightest to loosest precedence, matching Python's own
``not``/``and``/``or``)::

    expr    := or_expr
    or_expr := and_expr ( "|" and_expr )*
    and_expr:= not_expr ( "&" not_expr )*
    not_expr:= "!" not_expr | atom
    atom    := IDENT | "(" expr ")"
    IDENT   := one or more of [A-Za-z0-9_-]

Whitespace between tokens is insignificant. An unknown tag name is not
an error -- it just never matches, same convention ``seg_tags`` uses
today.

Public API: ``parse_tag_query(expr: str) -> TagQuery``, whose result
exposes ``.matches(tags: set[str]) -> bool``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Union


class TagQuerySyntaxError(ValueError):
    """A ``where_tags`` expression failed to parse."""


# ---------------------------------------------------------------------------
# AST
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tag:
    name: str


@dataclass(frozen=True)
class Not:
    expr: "Node"


@dataclass(frozen=True)
class And:
    left: "Node"
    right: "Node"


@dataclass(frozen=True)
class Or:
    left: "Node"
    right: "Node"


Node = Union[Tag, Not, And, Or]


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    kind: str  # "IDENT" | "AND" | "OR" | "NOT" | "LPAREN" | "RPAREN" | "EOF"
    text: str
    pos: int  # 0-indexed offset into the original expression


_IDENT_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
)

_SINGLE_CHAR_TOKENS = {
    "&": "AND",
    "|": "OR",
    "!": "NOT",
    "(": "LPAREN",
    ")": "RPAREN",
}


def _tokenize(expr: str) -> list[Token]:
    tokens: list[Token] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch.isspace():
            i += 1
            continue
        if ch in _SINGLE_CHAR_TOKENS:
            tokens.append(Token(_SINGLE_CHAR_TOKENS[ch], ch, i))
            i += 1
            continue
        if ch in _IDENT_CHARS:
            start = i
            while i < n and expr[i] in _IDENT_CHARS:
                i += 1
            tokens.append(Token("IDENT", expr[start:i], start))
            continue
        raise TagQuerySyntaxError(
            f"unexpected character {ch!r} at position {i} in {expr!r}"
        )
    tokens.append(Token("EOF", "", n))
    return tokens


# ---------------------------------------------------------------------------
# Parser (recursive descent)
# ---------------------------------------------------------------------------


class _Parser:
    def __init__(self, expr: str, tokens: list[Token]):
        self._expr = expr
        self._tokens = tokens
        self._i = 0

    def _peek(self) -> Token:
        return self._tokens[self._i]

    def _advance(self) -> Token:
        tok = self._tokens[self._i]
        self._i += 1
        return tok

    def _error(self, message: str) -> "TagQuerySyntaxError":
        return TagQuerySyntaxError(f"{message} in {self._expr!r}")

    def parse(self) -> Node:
        if self._peek().kind == "EOF":
            raise self._error("empty expression")
        node = self._parse_or()
        if self._peek().kind != "EOF":
            tok = self._peek()
            if tok.kind == "RPAREN":
                raise self._error(f"unmatched ')' at position {tok.pos}")
            raise self._error(
                f"expected an operator or end of expression, got {tok.text!r}"
                f" at position {tok.pos}"
            )
        return node

    def _parse_or(self) -> Node:
        left = self._parse_and()
        while self._peek().kind == "OR":
            self._advance()
            right = self._parse_and()
            left = Or(left, right)
        return left

    def _parse_and(self) -> Node:
        left = self._parse_not()
        while self._peek().kind == "AND":
            self._advance()
            right = self._parse_not()
            left = And(left, right)
        return left

    def _parse_not(self) -> Node:
        if self._peek().kind == "NOT":
            self._advance()
            return Not(self._parse_not())
        return self._parse_atom()

    def _parse_atom(self) -> Node:
        tok = self._peek()
        if tok.kind == "IDENT":
            self._advance()
            return Tag(tok.text)
        if tok.kind == "LPAREN":
            self._advance()
            if self._peek().kind == "RPAREN":
                raise self._error("empty parentheses")
            node = self._parse_or()
            if self._peek().kind != "RPAREN":
                raise self._error("unmatched '('")
            self._advance()
            return node
        if tok.kind == "RPAREN":
            raise self._error(f"unmatched ')' at position {tok.pos}")
        if tok.kind == "EOF":
            raise self._error("unexpected end of expression")
        raise self._error(f"unexpected token {tok.text!r} at position {tok.pos}")


def _parse_not_trailing(expr: str, tokens: list[Token]) -> None:
    # Friendlier message for a dangling operator at end-of-input, e.g.
    # "trunk &" or a lone "!" -- caught generically by _parse_atom's EOF
    # branch above, but detected here first so the message names the
    # operator rather than just "unexpected end of expression".
    if len(tokens) >= 2 and tokens[-2].kind in ("AND", "OR", "NOT"):
        op_tok = tokens[-2]
        raise TagQuerySyntaxError(
            f"unexpected end of expression after {op_tok.text!r} in {expr!r}"
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class TagQuery:
    """A parsed ``where_tags`` expression. Call ``.matches(tags)`` to
    evaluate it against a segment's tag set."""

    __slots__ = ("_root", "_source")

    def __init__(self, root: Node, source: str):
        self._root = root
        self._source = source

    def matches(self, tags: set[str]) -> bool:
        return _eval(self._root, tags)

    def __repr__(self) -> str:
        return f"TagQuery({self._source!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, TagQuery) and self._root == other._root


def _eval(node: Node, tags: set[str]) -> bool:
    if isinstance(node, Tag):
        return node.name in tags
    if isinstance(node, Not):
        return not _eval(node.expr, tags)
    if isinstance(node, And):
        return _eval(node.left, tags) and _eval(node.right, tags)
    if isinstance(node, Or):
        return _eval(node.left, tags) or _eval(node.right, tags)
    raise TypeError(f"unknown tag_query AST node: {node!r}")  # pragma: no cover


def parse_tag_query(expr: str) -> TagQuery:
    """Parse a ``where_tags`` boolean expression string into a
    ``TagQuery``. Raises ``TagQuerySyntaxError`` on malformed input."""
    if not isinstance(expr, str):
        raise TagQuerySyntaxError(f"expression must be a string, got {expr!r}")
    stripped = expr.strip()
    if not stripped:
        raise TagQuerySyntaxError("empty expression")
    tokens = _tokenize(expr)
    _parse_not_trailing(expr, tokens)
    root = _Parser(expr, tokens).parse()
    return TagQuery(root, expr)
