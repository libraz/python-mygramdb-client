"""Command validation utilities for MygramDB client."""
import re
from typing import Dict, List, Optional

from .errors import InputValidationError
from .types import FilterCondition, FilterOp, HighlightOptions, QueryMode
from .wire_quoting import is_wire_whitespace, quote_wire_token

# Control characters: 0x00-0x1F and 0x7F
CONTROL_CHAR_PATTERN = re.compile(r'[\x00-\x1f\x7f]')

# Characters that would end an unquoted identifier's token or change the
# tokenizer's quote/escape state, so they cannot appear in a bare identifier
_IDENTIFIER_DELIMITERS = ('"', "'", "\\")

# Maximum byte length for HIGHLIGHT open_tag / close_tag values. Mirrors the
# server-side cap (kMaxHighlightTagLength) introduced to prevent response-size
# amplification from crafted tag values.
MAX_HIGHLIGHT_TAG_BYTES = 256


# Tags the server applies, and counts toward max_query_length, when HIGHLIGHT names none.
_DEFAULT_HIGHLIGHT_OPEN = "<em>"
_DEFAULT_HIGHLIGHT_CLOSE = "</em>"

# Operators that take no value token on the wire.
_PRESENCE_OPS = frozenset({FilterOp.IS_NULL.value, FilterOp.IS_NOT_NULL.value})


def has_control_characters(value: str) -> bool:
    """Check if a string contains control characters."""
    return bool(CONTROL_CHAR_PATTERN.search(value))


def validate_identifier(value: str, field_name: str) -> None:
    """
    Validate an unquoted identifier (table, primary key, sort column, filter key).

    Identifiers are sent on the wire without quoting; embedded whitespace
    (ASCII or Unicode, as the server's tokenizer splits on both) would split
    them into multiple tokens, and a quote or backslash would flip the
    tokenizer's quote/escape state, corrupting the rest of the command.

    Args:
        value: Identifier value.
        field_name: Human-readable field name for error messages.

    Raises:
        InputValidationError: If value is empty or contains whitespace,
            control characters, or a ``"`` / ``'`` / ``\\`` delimiter.
    """
    if value == "":
        raise InputValidationError(f"Input for {field_name} is empty")
    for ch in value:
        code = ord(ch)
        if (0x00 <= code <= 0x1F) or code == 0x7F:
            raise InputValidationError(
                f"Input for {field_name} contains control character "
                f"0x{code:02X}, which is not allowed"
            )
        if is_wire_whitespace(ch):
            raise InputValidationError(
                f"Input for {field_name} contains whitespace, "
                "which is not allowed in identifiers"
            )
        if ch in _IDENTIFIER_DELIMITERS:
            raise InputValidationError(
                f"Input for {field_name} contains protocol delimiter "
                f"'{ch}', which is not allowed in identifiers"
            )


def escape_query_string(value: str) -> str:
    """
    Quote and escape a free-form value for use as a wire token.

    Delegates to the shared :func:`~.wire_quoting.quote_wire_token` decision,
    the single quoting rule every wire-bound string in this client goes
    through: empty, a reserved clause keyword, ASCII/Unicode whitespace, a
    quote, a backslash or a parenthesis forces quoting; a forced-quoted value
    escapes ``\\``/``"``/``\\r``/``\\n``/``\\t`` and any other control byte as
    ``\\xHH``. Matches the C++ client's ``EscapeQueryString``.
    """
    return quote_wire_token(value)


def quote_command_argument(value: str, field_name: str) -> str:
    """
    Quote a free-form command argument (e.g. a ``SET`` value, a
    ``SHOW VARIABLES LIKE`` pattern or a ``DUMP`` filepath). Same quoting
    decision as :func:`escape_query_string` (mirrors the C++ client's
    ``QuoteCommandArgumentIfNeeded``, which now delegates to the same shared
    helper); the value is additionally validated for control characters
    before quoting, which would otherwise be silently escaped away.

    Args:
        value: Argument value.
        field_name: Field name for clearer error messages.

    Returns:
        Wire-safe single token.

    Raises:
        InputValidationError: When the value contains control characters.
    """
    if value != "":
        ensure_safe_command_value(value, field_name)
    return quote_wire_token(value)


def qualify_table_identity(table: str, database: Optional[str] = None) -> str:
    """
    Build a database-qualified table identity (``database.table``) for MygramDB
    v1.7+ multi-database deployments.

    A single-database deployment continues to accept a bare table name, so an
    empty/omitted ``database`` returns just the validated table name. When a
    database is supplied, both parts are validated as identifiers and must not
    themselves contain a ``.`` separator; they are then joined as
    ``database.table``.

    Args:
        table: Bare table name.
        database: Owning database (empty/omitted for single-db).

    Returns:
        ``database.table``, or ``table`` when no database is given.

    Raises:
        InputValidationError: When either part is empty, contains
            whitespace/control characters, or embeds a ``.`` separator.

    Example:
        >>> qualify_table_identity("articles")
        'articles'
        >>> qualify_table_identity("articles", "app_db")
        'app_db.articles'
    """
    validate_identifier(table, "table")
    if database is None or database == "":
        return table
    validate_identifier(database, "database")
    if "." in database:
        raise InputValidationError(
            "Input for database must not contain a '.' separator"
        )
    if "." in table:
        raise InputValidationError(
            "Input for table must not contain a '.' when a database is "
            "supplied separately"
        )
    return f"{database}.{table}"


def parse_table_identity(identity: str) -> "tuple[Optional[str], str]":
    """
    Split a (possibly database-qualified) table identity into its parts.

    Bare names return ``(None, table)``; qualified names are split on the first
    ``.`` so ``app_db.articles`` yields ``("app_db", "articles")``. The identity
    is validated as a protocol identifier first.

    Args:
        identity: ``database.table`` or a bare ``table``.

    Returns:
        A ``(database, table)`` tuple; ``database`` is ``None`` for bare names.

    Raises:
        InputValidationError: When the identity is empty/unsafe or has an empty
            database or table half.
    """
    validate_identifier(identity, "table")
    dot = identity.find(".")
    if dot == -1:
        return (None, identity)
    database = identity[:dot]
    table = identity[dot + 1:]
    if database == "" or table == "":
        raise InputValidationError(
            f'Invalid table identity "{identity}": expected <database>.<table>'
        )
    return (database, table)


def ensure_safe_command_value(value: str, field_name: str) -> None:
    """
    Validate that a value does not contain control characters.

    Args:
        value: The value to validate.
        field_name: Name of the field for error messages.

    Raises:
        InputValidationError: If value contains control characters.
    """
    if has_control_characters(value):
        raise InputValidationError(
            f"{field_name} contains invalid control characters"
        )


def ensure_safe_string_array(values: List[str], field_name: str) -> None:
    """
    Validate that all values in a list do not contain control characters.

    Args:
        values: List of values to validate.
        field_name: Name of the field for error messages.

    Raises:
        InputValidationError: If any value contains control characters.
    """
    for i, value in enumerate(values):
        if has_control_characters(value):
            raise InputValidationError(
                f"{field_name}[{i}] contains invalid control characters"
            )


def ensure_safe_filters(filters: Dict[str, str]) -> None:
    """
    Validate that filter keys and values do not contain control characters.

    Args:
        filters: Dictionary of filter key-value pairs.

    Raises:
        InputValidationError: If any key or value contains control characters.
    """
    for key, value in filters.items():
        if has_control_characters(key):
            raise InputValidationError(
                f"Filter key '{key}' contains invalid control characters"
            )
        if has_control_characters(value):
            raise InputValidationError(
                f"Filter value for '{key}' contains invalid control characters"
            )


def filter_op_takes_value(op: object) -> bool:
    """Whether a FILTER operator is followed by a value token on the wire."""
    return getattr(op, "value", op) not in _PRESENCE_OPS


def is_blank(text: str) -> bool:
    """Whether ``text`` is empty or only whitespace the server's tokenizer splits on."""
    return all(is_wire_whitespace(ch) for ch in text)


def validate_query_text(query: str, query_mode: QueryMode) -> None:
    """
    Validate the search text against its query mode (MygramDB v1.14+).

    ``LITERAL`` and ``BOOLEAN`` need text that is not blank, because a blank
    expression would reach the server as a match-all. ``MATCH_ALL`` sends no
    expression, so the text must be the empty string.

    Args:
        query: Search text.
        query_mode: How the text is interpreted.

    Raises:
        InputValidationError: When the mode is unknown or the text does not
            fit it.
    """
    if query_mode not in tuple(QueryMode):
        raise InputValidationError(
            f"Invalid query_mode {query_mode!r}: "
            f"must be one of {[m.value for m in QueryMode]}"
        )
    if query_mode == QueryMode.MATCH_ALL:
        if query != "":
            raise InputValidationError(
                "Search query must be empty in match-all mode"
            )
    elif is_blank(query):
        raise InputValidationError(
            "Search query must not be empty; use match-all mode to list every row"
        )


def ensure_safe_filter_conditions(conditions: List[FilterCondition]) -> None:
    """
    Validate a list of comparison filters (MygramDB v1.9+).

    The column is sent unquoted on the wire, so it is validated as an
    identifier; the operator must be one the server accepts; the value is
    checked for control characters (it is quoted at send time). ``IS NULL`` and
    ``IS NOT NULL`` take no value.

    Args:
        conditions: Comparison filters to validate.

    Raises:
        InputValidationError: When a column, operator or value is unusable.
    """
    valid_ops = {op.value for op in FilterOp}
    for i, condition in enumerate(conditions):
        validate_identifier(condition.column, f"filter_conditions[{i}].column")
        op_value = getattr(condition.op, "value", condition.op)
        if op_value not in valid_ops:
            raise InputValidationError(
                f"filter_conditions[{i}] has invalid operator {op_value!r}: "
                f"must be one of {sorted(valid_ops)}"
            )
        if not filter_op_takes_value(op_value):
            if condition.value != "":
                raise InputValidationError(
                    f"filter_conditions[{i}]: IS NULL and IS NOT NULL "
                    "filters take no value"
                )
            continue
        ensure_safe_command_value(
            condition.value, f"filter_conditions[{i}].value"
        )


def calculate_query_expression_length(
    query: str,
    and_terms: Optional[List[str]] = None,
    not_terms: Optional[List[str]] = None,
    *,
    filters: Optional[Dict[str, str]] = None,
    filter_conditions: Optional[List[FilterCondition]] = None,
    sort_column: Optional[str] = None,
    highlight: Optional[HighlightOptions] = None,
) -> int:
    """
    Calculate the length the server checks against ``api.max_query_length``.

    The server sums, in code points, the search text, the AND and NOT terms,
    every filter column and value, the sort column and the highlight tags. A
    HIGHLIGHT clause without tags counts the server's default ``<em>`` and
    ``</em>``; an ``IS NULL`` / ``IS NOT NULL`` filter counts its column only.

    Args:
        query: The main query string.
        and_terms: Optional list of AND terms.
        not_terms: Optional list of NOT terms.
        filters: Equality filters, ``column -> value``.
        filter_conditions: Filters with an explicit operator.
        sort_column: The SORT column, if any.
        highlight: The HIGHLIGHT options, if the clause is sent.

    Returns:
        Total character length of the expression.
    """
    total = len(query)
    total += sum(len(term) for term in and_terms or [])
    total += sum(len(term) for term in not_terms or [])
    total += sum(len(key) + len(value) for key, value in (filters or {}).items())
    total += sum(len(c.column) + len(c.value) for c in filter_conditions or [])
    if sort_column:
        total += len(sort_column)
    if highlight is not None:
        if highlight.open_tag:
            total += len(highlight.open_tag) + len(highlight.close_tag)
        else:
            total += len(_DEFAULT_HIGHLIGHT_OPEN) + len(_DEFAULT_HIGHLIGHT_CLOSE)
    return total


def ensure_query_length_within_limit(
    query: str,
    max_length: int,
    and_terms: Optional[List[str]] = None,
    not_terms: Optional[List[str]] = None,
    *,
    filters: Optional[Dict[str, str]] = None,
    filter_conditions: Optional[List[FilterCondition]] = None,
    sort_column: Optional[str] = None,
    highlight: Optional[HighlightOptions] = None,
) -> None:
    """
    Validate that the query expression length is within the limit.

    Args:
        query: The main query string.
        max_length: Maximum allowed length; 0 disables the check, as on the server.
        and_terms: Optional list of AND terms.
        not_terms: Optional list of NOT terms.
        filters: Equality filters, ``column -> value``.
        filter_conditions: Filters with an explicit operator.
        sort_column: The SORT column, if any.
        highlight: The HIGHLIGHT options, if the clause is sent.

    Raises:
        InputValidationError: If total length exceeds maximum.
    """
    if max_length <= 0:
        return
    total_length = calculate_query_expression_length(
        query,
        and_terms,
        not_terms,
        filters=filters,
        filter_conditions=filter_conditions,
        sort_column=sort_column,
        highlight=highlight,
    )

    if total_length > max_length:
        raise InputValidationError(
            f"Query expression length ({total_length}) exceeds "
            f"maximum allowed length ({max_length})"
        )


def validate_table_name(table: str) -> None:
    """
    Validate a table name.

    Table names are sent unquoted on the wire so they must not contain
    whitespace or control characters.

    Args:
        table: The table name to validate.

    Raises:
        InputValidationError: If table name is invalid.
    """
    if not table:
        raise InputValidationError("Table name cannot be empty")

    ensure_safe_command_value(table, "table")
    for ch in table:
        if is_wire_whitespace(ch):
            raise InputValidationError(
                "Table name contains whitespace, which is not allowed"
            )


def validate_sync_table(table: str) -> None:
    """
    Validate the table of a ``SYNC <table>`` command.

    The server reads STATUS and STOP as SYNC subcommands, so ``SYNC STOP``
    would cancel every running sync instead of starting one.

    Args:
        table: The table name to validate.

    Raises:
        InputValidationError: If the name is unsafe or a SYNC subcommand.
    """
    validate_identifier(table, "table name")
    if table.upper() in ("STATUS", "STOP"):
        raise InputValidationError(
            f"Table name {table!r} is a SYNC subcommand; qualify it as database.table"
        )


def sort_column_to_wire(column: str) -> str:
    """
    Quote a column named BY, ASC or DESC, which the server reads as a SORT
    keyword when bare; every other identifier goes bare.
    """
    return f'"{column}"' if column.upper() in ("BY", "ASC", "DESC") else column


def validate_fuzzy(distance: int) -> None:
    """
    Validate a FUZZY edit distance. Accepts 0 (disables), 1 or 2.

    Args:
        distance: Fuzzy edit distance.

    Raises:
        InputValidationError: If distance is outside {0, 1, 2}.
    """
    if distance in (0, 1, 2):
        return
    raise InputValidationError(
        f"Invalid fuzzy distance {distance}: must be 0, 1, or 2"
    )


def validate_highlight(highlight: Optional[HighlightOptions]) -> None:
    """
    Validate HIGHLIGHT clause options.

    ``open_tag``/``close_tag`` must both be empty or both be set, contain no
    control or whitespace characters, and each must be at most
    ``MAX_HIGHLIGHT_TAG_BYTES`` (256) bytes when UTF-8 encoded.
    ``snippet_len``/``max_fragments`` must fall within the documented ranges.

    Args:
        highlight: Highlight options to validate (no-op when ``None``).

    Raises:
        InputValidationError: When options are invalid.
    """
    if highlight is None:
        return

    open_tag = highlight.open_tag or ""
    close_tag = highlight.close_tag or ""
    if (open_tag == "") != (close_tag == ""):
        raise InputValidationError(
            "highlight open_tag and close_tag must be set together"
        )

    for name, value in (("highlight.open_tag", open_tag),
                        ("highlight.close_tag", close_tag)):
        if value == "":
            continue
        ensure_safe_command_value(value, name)
        for ch in value:
            if ch == " " or ch == "\t":
                raise InputValidationError(
                    f"{name} must not contain whitespace: {value!r}"
                )
        encoded_len = len(value.encode("utf-8"))
        if encoded_len > MAX_HIGHLIGHT_TAG_BYTES:
            raise InputValidationError(
                f"{name} must not exceed {MAX_HIGHLIGHT_TAG_BYTES} bytes "
                f"(got {encoded_len})"
            )

    snippet_len = highlight.snippet_len or 0
    if snippet_len < 0 or snippet_len > 10000:
        raise InputValidationError(
            f"highlight.snippet_len out of range (0..10000): {snippet_len}"
        )

    max_fragments = highlight.max_fragments or 0
    if max_fragments < 0 or max_fragments > 100:
        raise InputValidationError(
            f"highlight.max_fragments out of range (0..100): {max_fragments}"
        )


def validate_facet_column(column: str) -> None:
    """
    Validate a FACET column name.

    Same rules as table names: must be non-empty and contain no control
    or whitespace characters.

    Args:
        column: Column name.

    Raises:
        InputValidationError: If column name is invalid.
    """
    if column == "":
        raise InputValidationError("facet column must not be empty")
    for ch in column:
        code = ord(ch)
        if (0x00 <= code <= 0x1F) or code == 0x7F or is_wire_whitespace(ch):
            raise InputValidationError(
                f"facet column contains invalid character: {ch!r}"
            )


def validate_primary_key(primary_key: str) -> None:
    """
    Validate a primary key.

    Primary keys are sent unquoted on the wire so they must not contain
    whitespace or control characters.

    Args:
        primary_key: The primary key to validate.

    Raises:
        InputValidationError: If primary key is invalid.
    """
    if not primary_key:
        raise InputValidationError("Primary key cannot be empty")

    ensure_safe_command_value(primary_key, "primaryKey")
    for ch in primary_key:
        if is_wire_whitespace(ch):
            raise InputValidationError(
                "Primary key contains whitespace, which is not allowed"
            )
