"""Command construction for the query surface: SEARCH, COUNT and search_raw.

Every test here asserts on what the client puts on the wire — clause presence,
clause order, quoting and the identity passed through. Response parsing lives
in ``test_client.py``; FACET has its own file.
"""
import asyncio

import pytest

from mygramdb_client import (
    ClientConfig,
    CountOptions,
    FacetOptions,
    FilterCondition,
    FilterOp,
    HighlightOptions,
    MygramClient,
    QueryMode,
    SearchOptions,
    SearchRawOptions,
)
from mygramdb_client.errors import InputValidationError

from .command_capture import capture_command, run_capturing, unreachable_client


async def build_search_command(table: str, query: str, opts: SearchOptions) -> str:
    return await capture_command(lambda client: client.search(table, query, opts))


# ---------------------------------------------------------------------------
# Table identity and term quoting
# ---------------------------------------------------------------------------


class TestTableIdentityPassThrough:
    """A database-qualified identity reaches the server unchanged (v1.7+)."""

    def test_search_passes_qualified_identity(self):
        commands, _ = run_capturing(
            lambda c: c.search("app_db.articles", "hello")
        )
        assert "SEARCH app_db.articles hello" in commands[0]

    def test_count_get_facet_pass_qualified_identity(self):
        def respond(command):
            if command.startswith("COUNT"):
                return "OK COUNT 0"
            if command.startswith("GET"):
                return "OK DOC pk1"
            return "OK FACET 0"

        commands, _ = run_capturing(
            lambda c: c.count("app_db.articles", "x"), response=respond
        )
        assert "COUNT app_db.articles x" in commands[0]

        commands, _ = run_capturing(
            lambda c: c.get("app_db.articles", "pk1"), response=respond
        )
        assert "GET app_db.articles pk1" in commands[0]

        commands, _ = run_capturing(
            lambda c: c.facet("app_db.articles", "category"), response=respond
        )
        assert "FACET app_db.articles category" in commands[0]


class TestTermQuoting:
    def test_quotes_multiword_and_not_filter(self):
        commands, _ = run_capturing(
            lambda c: c.search(
                "articles", "hello",
                SearchOptions(
                    and_terms=["machine learning"],
                    not_terms=["old stuff"],
                    filters={"status": "in review"},
                ),
            )
        )
        cmd = commands[0]
        assert 'AND "machine learning"' in cmd
        assert 'NOT "old stuff"' in cmd
        assert 'FILTER status = "in review"' in cmd

    def test_quotes_unicode_whitespace_term(self):
        # Full-width space (U+3000): unquoted, the server's tokenizer would
        # split this into two terms instead of one literal query (v1.10.2).
        commands, _ = run_capturing(
            lambda c: c.search("articles", "東京　タワー")
        )
        assert 'SEARCH articles "東京　タワー"' in commands[0]

    def test_quotes_reserved_keyword_terms_and_filter_value(self):
        # A query, AND/NOT term or FILTER value spelling a clause keyword
        # must be quoted, or the server reads it as the operator instead of
        # text (v1.10.2).
        commands, _ = run_capturing(
            lambda c: c.search(
                "articles", "AND",
                SearchOptions(
                    and_terms=["OR"],
                    not_terms=["LIMIT"],
                    filters={"status": "SORT"},
                ),
            )
        )
        cmd = commands[0]
        assert 'SEARCH articles "AND"' in cmd
        assert 'AND "OR"' in cmd
        assert 'NOT "LIMIT"' in cmd
        assert 'FILTER status = "SORT"' in cmd


class TestGetCommand:
    """GET quotes its primary key as data, not as an identifier (v1.10.2)."""

    def test_bare_primary_key_unquoted(self):
        commands, _ = run_capturing(
            lambda c: c.get("articles", "pk1"), response="OK DOC pk1"
        )
        assert commands[0] == "GET articles pk1"

    def test_primary_key_with_space_is_quoted(self):
        # A primary key returned by search() (e.g. a VARCHAR key containing
        # a space) must be sendable back to get() unchanged.
        commands, _ = run_capturing(
            lambda c: c.get("articles", "New York"),
            response='OK DOC "New York"',
        )
        assert commands[0] == 'GET articles "New York"'

    def test_primary_key_equal_to_reserved_keyword_is_quoted(self):
        commands, _ = run_capturing(
            lambda c: c.get("articles", "AND"), response='OK DOC "AND"'
        )
        assert commands[0] == 'GET articles "AND"'

    def test_empty_primary_key_rejected(self):
        with pytest.raises(InputValidationError, match="is empty"):
            asyncio.run(unreachable_client().get("articles", ""))


# ---------------------------------------------------------------------------
# FILTER clauses
# ---------------------------------------------------------------------------


class TestComparisonFilters:
    """FILTER clauses carrying an operator other than ``=`` (v1.9+)."""

    async def test_search_emits_operator_filters(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filter_conditions=[
                    FilterCondition("views", "100", FilterOp.GTE),
                    FilterCondition("status", "draft", FilterOp.NE),
                ],
            ),
        )
        assert cmd == (
            "SEARCH articles python FILTER views >= 100 "
            "FILTER status != draft LIMIT 5"
        )

    async def test_equality_filters_precede_comparison_filters(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filters={"lang": "ja"},
                filter_conditions=[FilterCondition("views", "100", FilterOp.LT)],
            ),
        )
        assert cmd == (
            "SEARCH articles python FILTER lang = ja "
            "FILTER views < 100 LIMIT 5"
        )

    async def test_count_emits_operator_filters(self):
        cmd = await capture_command(
            lambda client: client.count(
                "articles",
                "python",
                CountOptions(
                    filter_conditions=[FilterCondition("views", "100", FilterOp.GT)]
                ),
            )
        )
        assert cmd == "COUNT articles python FILTER views > 100"

    async def test_value_with_whitespace_is_quoted(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filter_conditions=[FilterCondition("author", "Ada Lovelace")],
            ),
        )
        assert '"Ada Lovelace"' in cmd

    async def test_column_with_whitespace_is_rejected(self):
        client = MygramClient(ClientConfig())
        with pytest.raises(InputValidationError, match="whitespace"):
            await client.search(
                "articles",
                "python",
                SearchOptions(
                    filter_conditions=[FilterCondition("bad column", "1")]
                ),
            )

    async def test_control_character_in_value_is_rejected(self):
        client = MygramClient(ClientConfig())
        with pytest.raises(InputValidationError, match="control characters"):
            await client.search(
                "articles",
                "python",
                SearchOptions(
                    filter_conditions=[FilterCondition("views", "1\n2")]
                ),
            )

    async def test_unknown_operator_is_rejected(self):
        client = MygramClient(ClientConfig())
        with pytest.raises(InputValidationError, match="invalid operator"):
            await client.search(
                "articles",
                "python",
                SearchOptions(
                    filter_conditions=[
                        FilterCondition("views", "1", "LIKE"),  # type: ignore[arg-type]
                    ]
                ),
            )


# ---------------------------------------------------------------------------
# SORT / FUZZY / HIGHLIGHT clauses
# ---------------------------------------------------------------------------


class TestSortClause:
    """SORT emission, including BM25 relevance via the ``_score`` column."""

    @pytest.mark.parametrize("column, wire", [
        ("by", '"by"'), ("ASC", '"ASC"'), ("Desc", '"Desc"'), ("byte", "byte"),
    ])
    async def test_sort_keyword_column_is_quoted(self, column, wire):
        command = await capture_command(lambda c: c.search(
            "articles", "hello", SearchOptions(sort_column=column),
        ))
        assert f" SORT {wire} DESC" in command

    async def test_score_sort_desc(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(sort_column="_score", sort_desc=True),
        )
        assert "SORT _score DESC" in cmd

    async def test_score_sort_asc(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(sort_column="_score", sort_desc=False),
        )
        assert "SORT _score ASC" in cmd

    async def test_ascending_without_a_column_uses_the_shorthand(self):
        # Without a column the server orders by primary key descending, so an
        # ascending request must still emit a clause or it is silently lost.
        cmd = await build_search_command(
            "articles", "hello", SearchOptions(sort_desc=False),
        )
        assert "SORT ASC" in cmd

    async def test_descending_without_a_column_omits_the_clause(self):
        cmd = await build_search_command(
            "articles", "hello", SearchOptions(sort_desc=True),
        )
        assert "SORT" not in cmd


class TestFuzzyClause:
    async def test_fuzzy_zero_omits_clause(self):
        cmd = await build_search_command("articles", "hello", SearchOptions(fuzzy=0))
        assert "FUZZY" not in cmd

    async def test_fuzzy_one(self):
        cmd = await build_search_command("articles", "hello", SearchOptions(fuzzy=1))
        assert "FUZZY 1" in cmd

    async def test_fuzzy_two(self):
        cmd = await build_search_command("articles", "hello", SearchOptions(fuzzy=2))
        assert "FUZZY 2" in cmd

    async def test_fuzzy_appears_after_sort(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(fuzzy=1, sort_column="id"),
        )
        assert cmd.index("SORT") < cmd.index("FUZZY")


class TestHighlightClause:
    async def test_highlight_default(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions()),
        )
        assert "HIGHLIGHT" in cmd
        assert "TAG" not in cmd
        assert "SNIPPET_LEN" not in cmd
        assert "MAX_FRAGMENTS" not in cmd

    async def test_highlight_with_custom_tags(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions(
                open_tag="<b>", close_tag="</b>",
            )),
        )
        assert "HIGHLIGHT TAG <b> </b>" in cmd

    async def test_highlight_with_snippet_len(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions(snippet_len=200)),
        )
        assert "SNIPPET_LEN 200" in cmd

    async def test_highlight_with_max_fragments(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions(max_fragments=5)),
        )
        assert "MAX_FRAGMENTS 5" in cmd

    async def test_highlight_full_options(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions(
                open_tag="<mark>",
                close_tag="</mark>",
                snippet_len=150,
                max_fragments=3,
            )),
        )
        assert "HIGHLIGHT TAG <mark> </mark> SNIPPET_LEN 150 MAX_FRAGMENTS 3" in cmd

    async def test_highlight_appears_after_fuzzy(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(fuzzy=1, highlight=HighlightOptions()),
        )
        assert cmd.index("FUZZY") < cmd.index("HIGHLIGHT")

    async def test_highlight_before_limit(self):
        cmd = await build_search_command(
            "articles", "hello",
            SearchOptions(highlight=HighlightOptions()),
        )
        assert cmd.index("HIGHLIGHT") < cmd.index("LIMIT")

    def test_search_with_highlights_enables_the_clause(self):
        commands, result = run_capturing(
            lambda c: c.search_with_highlights("articles", "hello"),
            response="OK RESULTS 1\npk1\t<em>hello</em>\n",
        )
        assert "HIGHLIGHT" in commands[0]
        assert result.results[0].primary_key == "pk1"
        assert result.results[0].snippet == "<em>hello</em>"


# ---------------------------------------------------------------------------
# Query modes: literal, boolean, and the pre-built search_raw expression
# ---------------------------------------------------------------------------


class TestBooleanQueryMode:
    """``QueryMode.BOOLEAN`` on the typed search surface (v1.10+)."""

    async def test_boolean_mode_sends_the_expression_verbatim(self):
        cmd = await build_search_command(
            "articles",
            "alpha AND (beta OR gamma)",
            SearchOptions(limit=5, query_mode=QueryMode.BOOLEAN),
        )
        assert cmd == "SEARCH articles alpha AND (beta OR gamma) LIMIT 5"

    async def test_boolean_mode_combines_with_typed_options(self):
        # This is the capability search_raw cannot express: an expression plus
        # filters, sorting, fuzzy matching and highlighting in one command.
        cmd = await build_search_command(
            "articles",
            "alpha OR beta",
            SearchOptions(
                limit=5,
                query_mode=QueryMode.BOOLEAN,
                filters={"lang": "ja"},
                sort_column="views",
                fuzzy=1,
            ),
        )
        assert cmd == (
            "SEARCH articles alpha OR beta FILTER lang = ja "
            "SORT views DESC FUZZY 1 LIMIT 5"
        )

    async def test_literal_mode_remains_the_default(self):
        cmd = await capture_command(
            lambda client: client.search("articles", "alpha AND beta")
        )
        assert '"alpha AND beta"' in cmd

    async def test_boolean_mode_rejects_an_empty_expression(self):
        client = MygramClient(ClientConfig())
        with pytest.raises(InputValidationError, match="must not be empty"):
            await client.search(
                "articles", "", SearchOptions(query_mode=QueryMode.BOOLEAN)
            )

    async def test_unknown_query_mode_is_rejected(self):
        client = MygramClient(ClientConfig())
        with pytest.raises(InputValidationError, match="Invalid query_mode"):
            await client.search(
                "articles",
                "alpha",
                SearchOptions(query_mode="fuzzy-ish"),  # type: ignore[arg-type]
            )


class TestSearchRaw:
    """A pre-built expression is sent unquoted so the server parses it (v1.8+)."""

    def test_sends_boolean_expression_verbatim(self):
        commands, _ = run_capturing(
            lambda c: c.search_raw(
                "articles", "python OR (ruby AND rails)", SearchRawOptions(limit=50)
            )
        )
        cmd = commands[0]
        assert "SEARCH articles python OR (ruby AND rails)" in cmd
        assert '"python OR (ruby AND rails)"' not in cmd
        assert cmd.rstrip().endswith("LIMIT 50")

    async def test_grouped_expression_reaches_the_server_verbatim(self):
        cmd = await capture_command(
            lambda client: client.search_raw(
                "articles",
                "(ruby OR python) AND machine",
                SearchRawOptions(limit=5),
            )
        )
        assert cmd == "SEARCH articles (ruby OR python) AND machine LIMIT 5"

    async def test_plain_search_still_quotes_its_query(self):
        # search() keeps auto-quoting literal text; only search_raw is verbatim.
        cmd = await capture_command(
            lambda client: client.search("articles", "hello world")
        )
        assert '"hello world"' in cmd

    def test_emits_bare_offset_when_only_offset_set(self):
        commands, _ = run_capturing(
            lambda c: c.search_raw("articles", "a OR b", SearchRawOptions(offset=20))
        )
        assert commands[0].rstrip().endswith("OFFSET 20")

    def test_rejects_empty_raw_query(self):
        async def issue():
            await unreachable_client().search_raw("articles", "")

        with pytest.raises(InputValidationError):
            asyncio.run(issue())

    def test_with_highlights_appends_clause_and_parses_snippet(self):
        commands, result = run_capturing(
            lambda c: c.search_raw_with_highlights("articles", "a OR b"),
            response="OK RESULTS 1\npk1\tthe <em>a</em> snippet\n",
        )
        assert "HIGHLIGHT" in commands[0]
        assert result.results[0].primary_key == "pk1"
        assert result.results[0].snippet == "the <em>a</em> snippet"


# ---------------------------------------------------------------------------
# Match-all queries, presence filters and count query mode (v1.14+)
# ---------------------------------------------------------------------------


class TestMatchAllQueries:
    """Match-all sends no search expression at all, never ``""`` (v1.14+)."""

    async def test_search_has_no_expression_token(self):
        cmd = await build_search_command(
            "articles", "", SearchOptions(query_mode=QueryMode.MATCH_ALL, limit=5)
        )
        assert cmd == "SEARCH articles LIMIT 5"

    async def test_search_without_any_clause(self):
        cmd = await build_search_command(
            "articles", "", SearchOptions(query_mode=QueryMode.MATCH_ALL, limit=0)
        )
        assert cmd == "SEARCH articles"

    async def test_search_with_not_filter_and_limit(self):
        cmd = await build_search_command(
            "articles",
            "",
            SearchOptions(
                query_mode=QueryMode.MATCH_ALL,
                not_terms=["spam"],
                filters={"lang": "ja"},
                filter_conditions=[FilterCondition("views", "100", FilterOp.GTE)],
                limit=10,
                offset=20,
            ),
        )
        assert cmd == (
            "SEARCH articles NOT spam FILTER lang = ja "
            "FILTER views >= 100 LIMIT 20,10"
        )

    async def test_search_with_sort_other_than_score(self):
        cmd = await build_search_command(
            "articles",
            "",
            SearchOptions(
                query_mode=QueryMode.MATCH_ALL, sort_column="views", limit=5
            ),
        )
        assert cmd == "SEARCH articles SORT views DESC LIMIT 5"

    async def test_count_has_no_expression_token(self):
        cmd = await capture_command(
            lambda client: client.count(
                "articles", "", CountOptions(query_mode=QueryMode.MATCH_ALL)
            )
        )
        assert cmd == "COUNT articles"

    async def test_count_with_not_and_filter(self):
        cmd = await capture_command(
            lambda client: client.count(
                "articles",
                "",
                CountOptions(
                    query_mode=QueryMode.MATCH_ALL,
                    not_terms=["spam"],
                    filters={"lang": "ja"},
                ),
            )
        )
        assert cmd == "COUNT articles NOT spam FILTER lang = ja"

    async def test_facet_without_query_is_unchanged(self):
        cmd = await capture_command(
            lambda client: client.facet(
                "articles", "category", FacetOptions(limit=0)
            )
        )
        assert cmd == "FACET articles category"


class TestBlankQueryRefusal:
    """A blank query is refused before anything is sent (v1.14+)."""

    BLANKS = ["", " ", "  ", "\u3000", "\u0085", "\u00a0", " \u3000\u0085 "]

    @pytest.mark.parametrize("mode", [QueryMode.LITERAL, QueryMode.BOOLEAN])
    @pytest.mark.parametrize("query", BLANKS)
    def test_search_refuses_blank_query(self, mode, query):
        with pytest.raises(InputValidationError, match="must not be empty"):
            asyncio.run(
                unreachable_client().search(
                    "articles", query, SearchOptions(query_mode=mode)
                )
            )

    @pytest.mark.parametrize("mode", [QueryMode.LITERAL, QueryMode.BOOLEAN])
    @pytest.mark.parametrize("query", BLANKS)
    def test_count_refuses_blank_query(self, mode, query):
        with pytest.raises(InputValidationError, match="must not be empty"):
            asyncio.run(
                unreachable_client().count(
                    "articles", query, CountOptions(query_mode=mode)
                )
            )

    def test_message_points_at_match_all(self):
        with pytest.raises(InputValidationError, match="use match-all mode"):
            asyncio.run(unreachable_client().search("articles", ""))

    @pytest.mark.parametrize("query", ["　", "\u0085", "  "])
    def test_search_raw_refuses_blank_expression(self, query):
        with pytest.raises(InputValidationError, match="must not be empty"):
            asyncio.run(unreachable_client().search_raw("articles", query))

    def test_search_raw_is_not_length_checked(self):
        # The server enforces max_query_length on raw expressions (3005).
        raw = "(alpha OR beta) AND " + "x" * 200

        def run(client):
            client.config.max_query_length = 10
            return client.search_raw("articles", raw)

        commands, _ = run_capturing(run)
        assert commands and raw in commands[0]

    def test_zero_width_space_is_not_blank(self):
        # U+200B is not White_Space, so it is search text.
        commands, _ = run_capturing(lambda c: c.search("articles", "\u200b"))
        assert commands

    @pytest.mark.parametrize("query", [" ", "　", "x", "\u0085"])
    def test_match_all_refuses_any_query_text(self, query):
        with pytest.raises(InputValidationError, match="must be empty in match-all"):
            asyncio.run(
                unreachable_client().search(
                    "articles", query, SearchOptions(query_mode=QueryMode.MATCH_ALL)
                )
            )

    @pytest.mark.parametrize("query", [" ", "x"])
    def test_count_match_all_refuses_any_query_text(self, query):
        with pytest.raises(InputValidationError, match="must be empty in match-all"):
            asyncio.run(
                unreachable_client().count(
                    "articles", query, CountOptions(query_mode=QueryMode.MATCH_ALL)
                )
            )


class TestMatchAllRefusesTextClauses:
    """HIGHLIGHT, FUZZY and SORT ``_score`` need search text (v1.14+)."""

    @pytest.mark.parametrize(
        "options",
        [
            SearchOptions(query_mode=QueryMode.MATCH_ALL, highlight=HighlightOptions()),
            SearchOptions(query_mode=QueryMode.MATCH_ALL, fuzzy=1),
            SearchOptions(query_mode=QueryMode.MATCH_ALL, sort_column="_score"),
        ],
    )
    def test_search_refuses(self, options):
        with pytest.raises(InputValidationError, match="require search text"):
            asyncio.run(unreachable_client().search("articles", "", options))

    def test_search_with_highlights_refuses(self):
        with pytest.raises(InputValidationError, match="require search text"):
            asyncio.run(
                unreachable_client().search_with_highlights(
                    "articles", "", SearchOptions(query_mode=QueryMode.MATCH_ALL)
                )
            )


class TestPresenceFilters:
    """``IS NULL`` / ``IS NOT NULL`` put no value token on the wire (v1.14+)."""

    async def test_is_null(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filter_conditions=[FilterCondition("deleted_at", op=FilterOp.IS_NULL)],
            ),
        )
        assert cmd == "SEARCH articles python FILTER deleted_at IS NULL LIMIT 5"

    async def test_is_not_null(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filter_conditions=[
                    FilterCondition("deleted_at", op=FilterOp.IS_NOT_NULL)
                ],
            ),
        )
        assert cmd == "SEARCH articles python FILTER deleted_at IS NOT NULL LIMIT 5"

    async def test_followed_by_another_clause(self):
        cmd = await build_search_command(
            "articles",
            "python",
            SearchOptions(
                limit=5,
                filter_conditions=[
                    FilterCondition("a", op=FilterOp.IS_NULL),
                    FilterCondition("b", "1", FilterOp.GT),
                ],
            ),
        )
        assert cmd == (
            "SEARCH articles python FILTER a IS NULL FILTER b > 1 LIMIT 5"
        )

    async def test_count_and_match_all(self):
        cmd = await capture_command(
            lambda client: client.count(
                "articles",
                "",
                CountOptions(
                    query_mode=QueryMode.MATCH_ALL,
                    filter_conditions=[FilterCondition("a", op=FilterOp.IS_NOT_NULL)],
                ),
            )
        )
        assert cmd == "COUNT articles FILTER a IS NOT NULL"

    async def test_facet(self):
        cmd = await capture_command(
            lambda client: client.facet(
                "articles",
                "category",
                FacetOptions(
                    limit=0,
                    filter_conditions=[FilterCondition("a", op=FilterOp.IS_NULL)],
                ),
            )
        )
        assert cmd == "FACET articles category FILTER a IS NULL"

    def test_positional_construction_still_works(self):
        condition = FilterCondition("views", "100", FilterOp.GTE)
        assert (condition.column, condition.value, condition.op) == (
            "views", "100", FilterOp.GTE,
        )
        assert FilterCondition("a", op=FilterOp.IS_NULL).value == ""

    @pytest.mark.parametrize("op", [FilterOp.IS_NULL, FilterOp.IS_NOT_NULL])
    def test_value_is_refused(self, op):
        options = SearchOptions(filter_conditions=[FilterCondition("a", "x", op)])
        with pytest.raises(InputValidationError, match="take no value"):
            asyncio.run(unreachable_client().search("articles", "python", options))

    def test_value_is_refused_by_count(self):
        options = CountOptions(
            filter_conditions=[FilterCondition("a", "x", FilterOp.IS_NULL)]
        )
        with pytest.raises(InputValidationError, match="take no value"):
            asyncio.run(unreachable_client().count("articles", "python", options))

    def test_comparison_operator_still_sends_an_empty_value_quoted(self):
        commands, _ = run_capturing(
            lambda c: c.search(
                "articles",
                "python",
                SearchOptions(limit=0, filter_conditions=[FilterCondition("a")]),
            )
        )
        assert commands[0] == 'SEARCH articles python FILTER a = ""'


class TestCountQueryMode:
    """COUNT honours ``query_mode`` exactly as SEARCH does (v1.14+)."""

    async def test_boolean_is_unquoted(self):
        cmd = await capture_command(
            lambda client: client.count(
                "articles",
                "alpha OR beta",
                CountOptions(query_mode=QueryMode.BOOLEAN),
            )
        )
        assert cmd == "COUNT articles alpha OR beta"

    async def test_literal_is_quoted(self):
        cmd = await capture_command(
            lambda client: client.count("articles", "alpha AND beta")
        )
        assert cmd == 'COUNT articles "alpha AND beta"'

    async def test_unknown_mode_is_rejected(self):
        with pytest.raises(InputValidationError, match="Invalid query_mode"):
            await unreachable_client().count(
                "articles",
                "alpha",
                CountOptions(query_mode="nope"),  # type: ignore[arg-type]
            )


class TestQueryLengthBudget:
    """
    The client applies ``max_query_length`` the way the server counts it: search
    text, AND / NOT terms, filter columns and values, the sort column and the
    highlight tags, in code points.
    """

    @staticmethod
    def limited_client(max_length: int) -> MygramClient:
        client = unreachable_client()
        client.config.max_query_length = max_length
        return client

    async def test_search_counts_equality_filters(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).search(
                "articles", "q", SearchOptions(filters={"category": "abcdef"})
            )

    async def test_search_counts_filter_conditions(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).search(
                "articles",
                "q",
                SearchOptions(
                    filter_conditions=[FilterCondition("views", "123456", FilterOp.GTE)]
                ),
            )

    async def test_search_counts_presence_filter_column(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).search(
                "articles",
                "q",
                SearchOptions(
                    filter_conditions=[FilterCondition("deleted_at", op=FilterOp.IS_NULL)]
                ),
            )

    async def test_search_counts_sort_column(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).search(
                "articles", "q", SearchOptions(sort_column="created_at")
            )

    async def test_search_counts_default_highlight_tags(self):
        # The server counts its default <em></em> (9 code points) when no TAG is sent.
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).search(
                "articles", "ab", SearchOptions(highlight=HighlightOptions())
            )

    async def test_count_counts_filters(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).count(
                "articles",
                "",
                CountOptions(
                    query_mode=QueryMode.MATCH_ALL, filters={"category": "abcdef"}
                ),
            )

    async def test_facet_counts_filters(self):
        with pytest.raises(InputValidationError, match="exceeds maximum"):
            await self.limited_client(10).facet(
                "articles", "status", FacetOptions(filters={"category": "abcdef"})
            )

    def test_zero_disables_the_limit(self):
        client = MygramClient(ClientConfig(max_query_length=0))
        commands: list = []

        async def capture(command):
            commands.append(command)
            return "OK RESULTS 0"

        client._connected = True
        client.send_command = capture  # type: ignore[assignment]
        asyncio.run(client.search("articles", "x" * 300))
        assert commands
