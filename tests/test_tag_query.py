import pytest

from wled_conductor.tag_query import TagQuerySyntaxError, parse_tag_query


def m(expr, tags):
    return parse_tag_query(expr).matches(set(tags))


class TestHappyPath:
    def test_bare_tag_match(self):
        assert m("branch", {"branch", "primary"})
        assert not m("branch", {"trunk", "primary"})

    def test_or(self):
        assert m("trunk | branch", {"branch"})
        assert m("trunk | branch", {"trunk"})
        assert not m("trunk | branch", {"overlay"})

    def test_and(self):
        assert m("branch & even", {"branch", "even"})
        assert not m("branch & even", {"branch", "odd"})

    def test_not(self):
        assert m("!overlay", {"trunk"})
        assert not m("!overlay", {"overlay"})

    def test_precedence_and_binds_tighter_than_or(self):
        # a | b & c  ==  a | (b & c)
        assert m("a | b & c", {"a"})
        assert m("a | b & c", {"b", "c"})
        assert not m("a | b & c", {"b"})
        assert not m("a | b & c", {"c"})

    def test_not_binds_tightest(self):
        # !a & b == (!a) & b
        assert m("!a & b", {"b"})
        assert not m("!a & b", {"a", "b"})

    def test_parens_override_precedence(self):
        assert m("(trunk | branch) & even & !overlay", {"branch", "even"})
        assert not m(
            "(trunk | branch) & even & !overlay", {"branch", "even", "overlay"}
        )
        assert not m("(trunk | branch) & even & !overlay", {"branch", "odd"})

    def test_whitespace_insignificant(self):
        assert m("trunk|branch", {"branch"}) == m("  trunk  |  branch  ", {"branch"})

    def test_double_negation(self):
        assert m("!!overlay", {"overlay"})
        assert not m("!!overlay", {"trunk"})

    def test_unknown_tag_silently_no_match(self):
        assert not m("nonexistent_tag", {"branch", "trunk"})
        assert m("nonexistent_tag | branch", {"branch"})

    def test_ident_allows_hyphen_and_underscore(self):
        assert m("t0_s2-upper", {"t0_s2-upper"})

    def test_repr_and_eq(self):
        q1 = parse_tag_query("a & b")
        q2 = parse_tag_query("a & b")
        q3 = parse_tag_query("a | b")
        assert q1 == q2
        assert q1 != q3
        assert "a & b" in repr(q1)


class TestErrors:
    def test_empty_string(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("")

    def test_whitespace_only(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("   ")

    def test_trailing_and(self):
        with pytest.raises(TagQuerySyntaxError, match="trunk &"):
            parse_tag_query("trunk &")

    def test_trailing_or(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("trunk |")

    def test_unmatched_lparen(self):
        with pytest.raises(TagQuerySyntaxError, match=r"unmatched '\('"):
            parse_tag_query("(trunk | branch")

    def test_unmatched_rparen(self):
        with pytest.raises(TagQuerySyntaxError, match=r"unmatched '\)'"):
            parse_tag_query("trunk | branch)")

    def test_two_idents_no_operator(self):
        with pytest.raises(TagQuerySyntaxError, match="trunk branch"):
            parse_tag_query("trunk branch")

    def test_doubled_and_operator(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("trunk && branch")

    def test_doubled_or_operator(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("trunk || branch")

    def test_lone_not(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("!")

    def test_empty_parens(self):
        with pytest.raises(TagQuerySyntaxError, match="empty parentheses"):
            parse_tag_query("()")

    def test_leading_and(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("& trunk")

    def test_leading_or(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query("| trunk")

    def test_non_string_input(self):
        with pytest.raises(TagQuerySyntaxError):
            parse_tag_query(None)  # type: ignore[arg-type]

    def test_invalid_character(self):
        with pytest.raises(TagQuerySyntaxError, match="unexpected character"):
            parse_tag_query("trunk ^ branch")
