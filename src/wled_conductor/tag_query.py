"""The `where_tags` boolean query language over a segment's tag set.

Operators, from loosest to tightest binding (matching Python's
`or`/`and`/`not`):

```text
expr     := or_expr
or_expr  := and_expr ( "|" and_expr )*
and_expr := not_expr ( "&" not_expr )*
not_expr := "!" not_expr | atom
atom     := IDENT | "(" expr ")"
IDENT    := one or more of [A-Za-z0-9_-]
```

Whitespace between tokens is ignored. An unknown tag name isn't an
error; it just never matches, like `seg_tags`.

Example:
    ```python
    query = parse_tag_query("(trunk | branch) & even & !overlay")
    query.matches({"trunk", "even"})  # True
    ```
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Union


class TagQuerySyntaxError(ValueError):
    """A `where_tags` expression failed to parse."""


# ---------------------------------------------------------------------------
# AST
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tag:
    """A tag name: matches a segment that carries it."""

    name: str
    """The tag name."""


@dataclass(frozen=True)
class Not:
    """Negation: `!expr`."""

    expr: "Node"
    """The negated expression."""


@dataclass(frozen=True)
class And:
    """Conjunction: `left & right`."""

    left: "Node"
    """The left operand."""
    right: "Node"
    """The right operand."""


@dataclass(frozen=True)
class Or:
    """Disjunction: `left | right`."""

    left: "Node"
    """The left operand."""
    right: "Node"
    """The right operand."""


Node = Union[Tag, Not, And, Or]
"""Any parsed query node."""


# ---------------------------------------------------------------------------
# Tokenizer
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Token:
    """One lexical token of a query expression."""

    kind: str
    """The token type.

    One of `"IDENT"`, `"AND"`, `"OR"`, `"NOT"`, `"LPAREN"`, `"RPAREN"`,
    `"EOF"`.
    """
    text: str
    """The token's source text."""
    pos: int
    """0-indexed offset into the original expression."""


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
    """Split an expression into tokens, ending with an `EOF` token.

    Raises:
        TagQuerySyntaxError: On a character outside the grammar.
    """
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
    """Recursive-descent parser over a token list."""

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
        """Parse the whole expression.

        Returns:
            The expression tree.

        Raises:
            TagQuerySyntaxError: If the tokens don't form an expression.
        """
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
    """Raise a clearer error for a dangling trailing operator (`"trunk &"`)."""
    if len(tokens) >= 2 and tokens[-2].kind in ("AND", "OR", "NOT"):
        op_tok = tokens[-2]
        raise TagQuerySyntaxError(
            f"unexpected end of expression after {op_tok.text!r} in {expr!r}"
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


class TagQuery:
    """A parsed `where_tags` expression; build one with `parse_tag_query()`."""

    __slots__ = ("_root", "_source")

    def __init__(self, root: Node, source: str):
        """Wrap a parsed tree.

        Args:
            root: The parsed expression tree.
            source: The original expression text.
        """
        self._root = root
        self._source = source

    def matches(self, tags: set[str]) -> bool:
        """Evaluate the query against a segment's tags.

        Args:
            tags: The segment's tag set.

        Returns:
            Whether the tags satisfy the expression.
        """
        return _eval(self._root, tags)

    def __repr__(self) -> str:
        return f"TagQuery({self._source!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, TagQuery) and self._root == other._root


def _eval(node: Node, tags: set[str]) -> bool:
    """Evaluate a query node against a tag set."""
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
    """Parse a `where_tags` expression.

    Args:
        expr: The expression, e.g. `"(trunk | branch) & !overlay"`.

    Returns:
        The parsed query.

    Raises:
        TagQuerySyntaxError: If `expr` isn't a string, is empty, or
            doesn't parse (the message says where).
    """
    if not isinstance(expr, str):
        raise TagQuerySyntaxError(f"expression must be a string, got {expr!r}")
    stripped = expr.strip()
    if not stripped:
        raise TagQuerySyntaxError("empty expression")
    tokens = _tokenize(expr)
    _parse_not_trailing(expr, tokens)
    root = _Parser(expr, tokens).parse()
    return TagQuery(root, expr)
