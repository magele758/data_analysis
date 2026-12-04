from fractions import Fraction
from decimal import Context, Decimal, DecimalException, InvalidOperation, localcontext
from typing import Dict, List, Any, Optional, Tuple
import math
import re
import duckdb
import time

from app.engine.sql_guard import safe_ident, safe_table_ref

MAX_IN_SET_VALUES = 200
MAX_REGEX_PATTERN_LEN = 500
_SUPPORTED_RULES = "not_null, unique, between, row_count, in_set, regex"

_NUMERIC_TYPES = frozenset({
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT", "UHUGEINT",
    "FLOAT", "DOUBLE", "DECIMAL", "REAL", "INT", "NUMERIC",
})
# Inclusive bounds. A whitelist entry outside these can never equal a cell.
_INTEGER_BOUNDS = {
    "TINYINT": (-(2 ** 7), 2 ** 7 - 1),
    "SMALLINT": (-(2 ** 15), 2 ** 15 - 1),
    "INTEGER": (-(2 ** 31), 2 ** 31 - 1),
    "INT": (-(2 ** 31), 2 ** 31 - 1),
    "BIGINT": (-(2 ** 63), 2 ** 63 - 1),
    "HUGEINT": (-(2 ** 127), 2 ** 127 - 1),
    "UTINYINT": (0, 2 ** 8 - 1),
    "USMALLINT": (0, 2 ** 16 - 1),
    "UINTEGER": (0, 2 ** 32 - 1),
    "UBIGINT": (0, 2 ** 64 - 1),
    "UHUGEINT": (0, 2 ** 128 - 1),
}
_INTEGER_CAST = {
    "TINYINT": "TINYINT",
    "SMALLINT": "SMALLINT",
    "INTEGER": "INTEGER",
    "INT": "INTEGER",
    "BIGINT": "BIGINT",
    "HUGEINT": "HUGEINT",
    "UTINYINT": "UTINYINT",
    "USMALLINT": "USMALLINT",
    "UINTEGER": "UINTEGER",
    "UBIGINT": "UBIGINT",
    "UHUGEINT": "UHUGEINT",
}
_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_DECIMAL_TYPE_RE = re.compile(r"^(DECIMAL|NUMERIC)\(\s*(\d+)\s*,\s*(\d+)\s*\)$")
_DECIMAL_CTX = Context(prec=80)

# IEEE-754 round-to-nearest-even boundaries as exact rationals.
# binary32: 2^-150 is the tie between 0 and 2^-149 (0 is even -> rounds to 0);
# (2^25-1)*2^103 is the tie between FLT_MAX and 2^128 (FLT_MAX odd -> rounds to inf).
_F32_UNDERFLOW_TIE = Fraction(1, 2**150)
_F32_OVERFLOW_TIE = Fraction((2**25 - 1) * (2**103))
_F64_UNDERFLOW_TIE = Fraction(1, 2**1075)
_F64_OVERFLOW_TIE = Fraction((2**54 - 1) * (2**970))
_COMPOSITE_BASES = frozenset({"STRUCT", "MAP", "UNION", "LIST", "ARRAY"})
_IN_SET_NULL_MESSAGE = "in_set values cannot contain null; use allow_null=true instead"


class QualityTableError(ValueError):
    """The target table cannot be described (missing or inaccessible)."""


class QualityScanError(ValueError):
    """The consolidated scan failed; details are withheld to avoid leaking cell values."""


def _describe_columns(
    con: duckdb.DuckDBPyConnection, table_sql: str, table: str
) -> Dict[str, Tuple[str, str]]:
    """Return {lower(column): (column, TYPE)} via one lightweight DESCRIBE."""
    try:
        rows = con.execute(f"DESCRIBE {table_sql}").fetchall()
    except duckdb.Error:
        raise QualityTableError(
            f"Table '{table}' does not exist or is not accessible"
        ) from None
    return {str(r[0]).lower(): (str(r[0]), str(r[1]).upper()) for r in rows}


def _type_family(col_type: str) -> str:
    # Non-scalar first. DECIMAL(10,2) is scalar; DECIMAL(10,2)[] and DECIMAL(10,2)[2] are not.
    # Only a trailing ] (array/list suffix) or a composite base counts: ENUM labels may hold brackets.
    upper = col_type.strip().upper()
    base = upper.split("(", 1)[0].strip()
    if upper.endswith("]") or base in _COMPOSITE_BASES:
        return "non_scalar"
    if base in _NUMERIC_TYPES:
        return "numeric"
    if base == "BOOLEAN":
        return "boolean"
    return "text"


def _redacted_non_scalar_kind(col_type: str) -> str:
    """Coarse type name for a non-scalar column; never echoes ENUM labels or STRUCT fields."""
    stripped = col_type.strip()
    base = stripped.upper().split("(", 1)[0].split("[", 1)[0].strip()
    if stripped.endswith("]"):
        return f"{base}[]"
    return base if base in _COMPOSITE_BASES else "non_scalar"


def _text_param(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _parse_decimal(value: Any) -> Optional[Decimal]:
    """Exact whitelist parse. None means the entry can never equal a numeric cell."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
    elif not isinstance(value, (int, Decimal, str)):
        return None
    if isinstance(value, str) and not _NUMBER_RE.match(value):
        return None
    try:
        parsed = Decimal(str(value))
    except (ValueError, OverflowError, DecimalException, TypeError):
        return None
    if not parsed.is_finite():
        return None
    return parsed


def _exact_int(value: Any, low: int, high: int) -> Optional[int]:
    parsed = _parse_decimal(value)
    if parsed is None:
        return None
    if parsed != 0 and parsed.adjusted() > 40:
        return None
    exponent = parsed.as_tuple().exponent
    if not isinstance(exponent, int):
        return None
    if exponent < 0:
        digits = parsed.as_tuple().digits
        frac = -exponent
        # Trailing zeros (2.0) are integral; a real fraction (0.5) is not.
        if frac >= len(digits):
            if any(digits):
                return None
        elif any(digits[-frac:]):
            return None
    try:
        integer = int(parsed)
    except (ValueError, OverflowError, DecimalException, TypeError):
        return None
    if integer < low or integer > high:
        return None
    return integer


def _decimal_param(value: Any, precision: int, scale: int) -> Optional[str]:
    parsed = _parse_decimal(value)
    if parsed is None or precision < 1 or scale < 0 or scale > precision:
        return None
    if parsed == 0:
        return "0"
    # Cheap exponent screen: never run arithmetic on values far outside the type.
    if parsed.adjusted() >= precision - scale:
        return None
    try:
        with localcontext(_DECIMAL_CTX):
            limit = Decimal(10) ** (precision - scale)
            quantum = Decimal(10) ** -scale
            if parsed.copy_abs() >= limit:
                return None
            if parsed != parsed.quantize(quantum):
                return None
            return format(parsed, "f")
    except (ValueError, OverflowError, DecimalException, TypeError):
        return None


def _float_param(value: Any, float_type: str) -> Optional[str]:
    """Canonical decimal string for a single exact IEEE-754 rounding inside DuckDB.

    Never goes through Python float(): binary64 -> binary32 would round twice.
    Entries that round to 0 or overflow to inf can never equal a stored finite value.
    """
    parsed = _parse_decimal(value)
    if parsed is None:
        return None
    if parsed == 0:
        return "0"
    if float_type == "FLOAT":
        max_exp, min_exp = 40, -47
        underflow_tie, overflow_tie = _F32_UNDERFLOW_TIE, _F32_OVERFLOW_TIE
    else:
        max_exp, min_exp = 310, -326
        underflow_tie, overflow_tie = _F64_UNDERFLOW_TIE, _F64_OVERFLOW_TIE
    adjusted = parsed.adjusted()
    if adjusted > max_exp or adjusted < min_exp:
        return None
    try:
        exact = abs(Fraction(parsed))
    except (ValueError, OverflowError, ZeroDivisionError, TypeError):
        return None
    # Ties-to-even: 2^-150 / 2^-1075 round to 0, the overflow midpoint rounds to inf.
    if exact <= underflow_tie or exact >= overflow_tie:
        return None
    return str(parsed)


def _numeric_bindings(values: List[Any], col_type: str) -> Tuple[List[Any], Optional[str]]:
    """Bind only values the column type can store exactly.

    Integer, DECIMAL and FLOAT parameters are later wrapped in CAST(? AS <column type>)
    so a sibling float cannot promote the IN-list to DOUBLE.
    """
    upper = col_type.upper().strip()
    if upper in _INTEGER_BOUNDS:
        low, high = _INTEGER_BOUNDS[upper]
        bound = [item for item in (_exact_int(v, low, high) for v in values) if item is not None]
        return bound, _INTEGER_CAST[upper]
    match = _DECIMAL_TYPE_RE.match(upper)
    base = upper.split("(", 1)[0].strip()
    if match or base in {"DECIMAL", "NUMERIC"}:
        if match:
            precision, scale = int(match.group(2)), int(match.group(3))
        else:
            precision, scale = 18, 3
        if not (1 <= precision <= 38 and 0 <= scale <= precision):
            return [], None
        cast = f"DECIMAL({precision},{scale})"
        bound = [
            item for item in (_decimal_param(v, precision, scale) for v in values) if item is not None
        ]
        return bound, cast
    float_type = "FLOAT" if base in {"FLOAT", "REAL"} else "DOUBLE"
    bound = [item for item in (_float_param(v, float_type) for v in values) if item is not None]
    # Single rounding in DuckDB, directly to the column's own width.
    return bound, float_type


def _boolean_param(value: Any) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in ("true", "false"):
        return value.lower() == "true"
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    return None


def _unexpected_percent(unexpected: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return round((unexpected / total * 100.0), 2)


class DataQualityAssertions:
    @staticmethod
    def expect_column_values_to_not_be_null(
        con: duckdb.DuckDBPyConnection,
        table: str,
        column: str
    ) -> Dict[str, Any]:
        table = safe_table_ref(table)
        col = safe_ident(column)
        total = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        nulls = con.execute(f'SELECT count(*) FROM {table} WHERE {col} IS NULL').fetchone()[0]
        passed = (nulls == 0)
        return {
            "assertion": "expect_column_values_to_not_be_null",
            "column": column,
            "passed": passed,
            "total_records": total,
            "unexpected_count": nulls,
            "unexpected_percent": round((nulls / total * 100.0), 2) if total > 0 else 0.0
        }

    @staticmethod
    def expect_column_values_to_be_unique(
        con: duckdb.DuckDBPyConnection,
        table: str,
        column: str
    ) -> Dict[str, Any]:
        table = safe_table_ref(table)
        col = safe_ident(column)
        total = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        distinct = con.execute(f'SELECT count(DISTINCT {col}) FROM {table}').fetchone()[0]
        duplicates = total - distinct
        passed = (duplicates == 0)
        return {
            "assertion": "expect_column_values_to_be_unique",
            "column": column,
            "passed": passed,
            "total_records": total,
            "unexpected_count": duplicates,
            "unexpected_percent": round((duplicates / total * 100.0), 2) if total > 0 else 0.0
        }

    @staticmethod
    def expect_column_values_to_be_between(
        con: duckdb.DuckDBPyConnection,
        table: str,
        column: str,
        min_val: float,
        max_val: float
    ) -> Dict[str, Any]:
        table = safe_table_ref(table)
        col = safe_ident(column)
        total = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        out_of_bounds = con.execute(
            f'SELECT count(*) FROM {table} WHERE {col} < ? OR {col} > ?',
            [min_val, max_val]
        ).fetchone()[0]
        passed = (out_of_bounds == 0)
        return {
            "assertion": "expect_column_values_to_be_between",
            "column": column,
            "min_val": min_val,
            "max_val": max_val,
            "passed": passed,
            "total_records": total,
            "unexpected_count": out_of_bounds,
            "unexpected_percent": round((out_of_bounds / total * 100.0), 2) if total > 0 else 0.0
        }

    @staticmethod
    def expect_table_row_count_to_be_between(
        con: duckdb.DuckDBPyConnection,
        table: str,
        min_rows: int,
        max_rows: int
    ) -> Dict[str, Any]:
        total = con.execute(f"SELECT count(*) FROM {safe_table_ref(table)}").fetchone()[0]
        passed = (min_rows <= total <= max_rows)
        return {
            "assertion": "expect_table_row_count_to_be_between",
            "min_rows": min_rows,
            "max_rows": max_rows,
            "actual_rows": total,
            "passed": passed
        }

    @staticmethod
    def expect_column_values_to_be_in_set(
        con: duckdb.DuckDBPyConnection,
        table: str,
        column: str,
        values: List[Any],
        allow_null: bool = False
    ) -> Dict[str, Any]:
        table_sql = safe_table_ref(table)
        columns = _describe_columns(con, table_sql, table)
        predicate, bound, allow_null, allowed_count = DataQualityAssertions._prepare_in_set(
            column, values, allow_null, columns, table
        )
        total = con.execute(f"SELECT count(*) FROM {table_sql}").fetchone()[0]
        try:
            unexpected = con.execute(
                f"SELECT count(*) FROM {table_sql} WHERE {predicate}",
                bound
            ).fetchone()[0]
        except duckdb.Error as exc:
            raise DataQualityAssertions._scan_error(exc) from None
        return {
            "assertion": "expect_column_values_to_be_in_set",
            "column": column,
            "allow_null": allow_null,
            "allowed_value_count": allowed_count,
            "passed": unexpected == 0,
            "total_records": total,
            "unexpected_count": unexpected,
            "unexpected_percent": _unexpected_percent(unexpected, total)
        }

    @staticmethod
    def expect_column_values_to_match_regex(
        con: duckdb.DuckDBPyConnection,
        table: str,
        column: str,
        pattern: str,
        allow_null: bool = False
    ) -> Dict[str, Any]:
        table_sql = safe_table_ref(table)
        columns = _describe_columns(con, table_sql, table)
        col, pattern, allow_null = DataQualityAssertions._prepare_regex(
            con, column, pattern, allow_null, columns, table
        )
        total = con.execute(f"SELECT count(*) FROM {table_sql}").fetchone()[0]
        predicate = DataQualityAssertions._regex_predicate(col, allow_null)
        unexpected = con.execute(
            f"SELECT count(*) FROM {table_sql} WHERE {predicate}",
            [pattern]
        ).fetchone()[0]
        return {
            "assertion": "expect_column_values_to_match_regex",
            "column": column,
            "pattern": pattern,
            "allow_null": allow_null,
            "passed": unexpected == 0,
            "total_records": total,
            "unexpected_count": unexpected,
            "unexpected_percent": _unexpected_percent(unexpected, total)
        }

    @staticmethod
    def _allow_null_flag(allow_null: Any) -> bool:
        return allow_null if isinstance(allow_null, bool) else False

    @staticmethod
    def _scan_error(exc: Exception) -> QualityScanError:
        # No logging: configure_logging() writes to stdout and would corrupt MCP stdio.
        return QualityScanError(
            "Quality scan failed (%s); details are withheld to avoid leaking cell values"
            % type(exc).__name__
        )

    @staticmethod
    def _require_column(
        column: str, columns: Dict[str, Tuple[str, str]], table: str
    ) -> Tuple[str, str]:
        found = columns.get(column.lower())
        if found is None:
            raise ValueError(f"Column '{column}' does not exist in table '{table}'")
        return found

    @staticmethod
    def _prepare_in_set(
        column: Any,
        values: Any,
        allow_null: Any,
        columns: Dict[str, Tuple[str, str]],
        table: str,
    ):
        """Return (predicate, params, allow_null, allowed_value_count).

        The predicate is type-safe: it never makes DuckDB cast cell values, so
        a bad cell can neither raise a conversion error nor leak into a message.
        """
        if not isinstance(column, str) or column == "":
            raise ValueError("in_set requires column")
        col = safe_ident(column)
        if not isinstance(values, list) or len(values) == 0:
            raise ValueError("in_set values must be a non-empty list")
        if len(values) > MAX_IN_SET_VALUES:
            raise ValueError(f"in_set accepts at most {MAX_IN_SET_VALUES} values")
        for value in values:
            if value is None:
                raise ValueError(_IN_SET_NULL_MESSAGE)
            if isinstance(value, (list, dict, tuple, set)):
                raise ValueError("in_set values must be scalars")
        _, col_type = DataQualityAssertions._require_column(column, columns, table)
        allow_null = DataQualityAssertions._allow_null_flag(allow_null)
        family = _type_family(col_type)
        cast_type = None
        if family == "non_scalar":
            # Never echo col_type: ENUM labels / STRUCT fields would leak cell-domain values.
            kind = _redacted_non_scalar_kind(col_type)
            raise ValueError(
                f"in_set only supports scalar columns; got non-scalar column type {kind}"
            )
        if family == "numeric":
            bound, cast_type = _numeric_bindings(values, col_type)
            expr = col
        elif family == "boolean":
            bound = [v for v in (_boolean_param(v) for v in values) if v is not None]
            expr = col
        else:
            bound = [_text_param(v) for v in values]
            expr = f"CAST({col} AS VARCHAR)"
        predicate = DataQualityAssertions._in_set_predicate(
            col, expr, len(bound), allow_null, cast_type
        )
        return predicate, bound, allow_null, len(values)

    @staticmethod
    def _prepare_regex(
        con: duckdb.DuckDBPyConnection,
        column: Any,
        pattern: Any,
        allow_null: Any,
        columns: Dict[str, Tuple[str, str]],
        table: str,
    ):
        if not isinstance(column, str) or column == "":
            raise ValueError("regex requires column")
        col = safe_ident(column)
        if not isinstance(pattern, str) or pattern == "":
            raise ValueError("regex pattern must be a non-empty string")
        if len(pattern) > MAX_REGEX_PATTERN_LEN:
            raise ValueError(f"regex pattern exceeds {MAX_REGEX_PATTERN_LEN} characters")
        try:
            con.execute("SELECT regexp_matches('', ?)", [pattern]).fetchone()
        except duckdb.Error as exc:
            raise ValueError(f"Invalid regex pattern: {exc}") from exc
        _, col_type = DataQualityAssertions._require_column(column, columns, table)
        if _type_family(col_type) == "non_scalar":
            kind = _redacted_non_scalar_kind(col_type)
            raise ValueError(
                f"regex only supports scalar columns; got non-scalar column type {kind}"
            )
        return col, pattern, DataQualityAssertions._allow_null_flag(allow_null)

    @staticmethod
    def _in_set_predicate(
        col: str,
        expr: str,
        size: int,
        allow_null: bool,
        cast_type: Optional[str] = None,
    ) -> str:
        if size == 0:
            # Nothing in the whitelist can match this column.
            # allow_null=False: every row is unexpected (count(*)).
            # allow_null=True: every non-null row is unexpected (count(col)).
            return f"{col} IS NOT NULL" if allow_null else "TRUE"
        if cast_type:
            placeholders = ", ".join(f"CAST(? AS {cast_type})" for _ in range(size))
        else:
            placeholders = ", ".join("?" for _ in range(size))
        if allow_null:
            return f"{col} IS NOT NULL AND {expr} NOT IN ({placeholders})"
        return f"{col} IS NULL OR {expr} NOT IN ({placeholders})"

    @staticmethod
    def _regex_predicate(col: str, allow_null: bool) -> str:
        matched = f"regexp_matches(CAST({col} AS VARCHAR), ?)"
        if allow_null:
            return f"{col} IS NOT NULL AND NOT {matched}"
        return f"{col} IS NULL OR NOT {matched}"

    @staticmethod
    def _invalid_rule(rule: Dict[str, Any], assertion: str, message: str) -> Dict[str, Any]:
        result = {
            "assertion": assertion,
            "passed": False,
            "message": message,
        }
        column = rule.get("column")
        if isinstance(column, str) and column != "":
            result["column"] = column
        if isinstance(rule.get("allow_null"), bool):
            result["allow_null"] = rule["allow_null"]
        return result

    @classmethod
    def run_suite(
        cls,
        con: duckdb.DuckDBPyConnection,
        table: str,
        rules: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Production Consolidated Single-Pass Aggregation Execution:
        Compiles multiple rule metrics into a single SQL scan to optimize IO throughput.
        """
        if not rules:
            return {
                "table_name": table,
                "total_assertions": 0,
                "passed_assertions": 0,
                "failed_assertions": 0,
                "data_health_score": 100.0,
                "all_passed": True,
                "scan_duration_ms": 0.0,
                "assertion_results": [],
            }

        start_t = time.time()
        table_sql = safe_table_ref(table)
        columns = _describe_columns(con, table_sql, table)

        # Build consolidated SELECT list
        agg_clauses = ["count(*) AS _total_count"]
        clause_map = []
        params = []

        for idx, r in enumerate(rules):
            rtype = r.get("type")
            alias = f"_metric_{idx}"

            if rtype in ("not_null", "unique", "between"):
                names = {
                    "not_null": "expect_column_values_to_not_be_null",
                    "unique": "expect_column_values_to_be_unique",
                    "between": "expect_column_values_to_be_between",
                }
                try:
                    column = r.get("column")
                    if not isinstance(column, str) or column == "":
                        raise ValueError(f"{rtype} requires column")
                    col = safe_ident(column)
                    cls._require_column(column, columns, table)
                except ValueError as exc:
                    clause_map.append((idx, r, "invalid", cls._invalid_rule(
                        r, names[rtype], str(exc)
                    )))
                    continue
                if rtype == "not_null":
                    agg_clauses.append(f'count(CASE WHEN {col} IS NULL THEN 1 END) AS {alias}')
                elif rtype == "unique":
                    agg_clauses.append(f'count(DISTINCT {col}) AS {alias}')
                else:
                    agg_clauses.append(f'count(CASE WHEN {col} < ? OR {col} > ? THEN 1 END) AS {alias}')
                    params.extend([r["min_val"], r["max_val"]])
                clause_map.append((idx, r, rtype))
            elif rtype == "row_count":
                # uses _total_count
                clause_map.append((idx, r, "row_count"))
            elif rtype == "in_set":
                try:
                    predicate, bound, allow_null, allowed_count = cls._prepare_in_set(
                        r.get("column"), r.get("values"), r.get("allow_null", False),
                        columns, table
                    )
                except ValueError as exc:
                    clause_map.append((idx, r, "invalid", cls._invalid_rule(
                        r, "expect_column_values_to_be_in_set", str(exc)
                    )))
                    continue
                agg_clauses.append(f'count(CASE WHEN {predicate} THEN 1 END) AS {alias}')
                params.extend(bound)
                clause_map.append((idx, r, "in_set", {
                    "allow_null": allow_null,
                    "allowed_value_count": allowed_count,
                }))
            elif rtype == "regex":
                try:
                    col, pattern, allow_null = cls._prepare_regex(
                        con, r.get("column"), r.get("pattern"), r.get("allow_null", False),
                        columns, table
                    )
                except ValueError as exc:
                    clause_map.append((idx, r, "invalid", cls._invalid_rule(
                        r, "expect_column_values_to_match_regex", str(exc)
                    )))
                    continue
                predicate = cls._regex_predicate(col, allow_null)
                agg_clauses.append(f'count(CASE WHEN {predicate} THEN 1 END) AS {alias}')
                params.append(pattern)
                clause_map.append((idx, r, "regex", {
                    "allow_null": allow_null,
                    "pattern": pattern,
                }))
            else:
                clause_map.append((idx, r, "unsupported"))

        consolidated_sql = f"SELECT {', '.join(agg_clauses)} FROM {table_sql}"
        try:
            row = con.execute(consolidated_sql, params).fetchone()
        except duckdb.Error as exc:
            raise cls._scan_error(exc) from None
        cols = [d[0] for d in con.description]
        metrics_dict = dict(zip(cols, row))

        total_rows = metrics_dict.get("_total_count", 0)
        results = []
        passed_count = 0

        for item in clause_map:
            if item[2] == "invalid":
                results.append(item[3])
                continue
            idx, r, rtype = item[0], item[1], item[2]
            meta = item[3] if len(item) > 3 else {}
            alias = f"_metric_{idx}"
            val = metrics_dict.get(alias, 0)

            if rtype == "not_null":
                passed = (val == 0)
                unexpected = val
                results.append({
                    "assertion": "expect_column_values_to_not_be_null",
                    "column": r["column"],
                    "passed": passed,
                    "total_records": total_rows,
                    "unexpected_count": unexpected,
                    "unexpected_percent": round((unexpected / total_rows * 100.0), 2) if total_rows > 0 else 0.0
                })
            elif rtype == "unique":
                duplicates = total_rows - val
                passed = (duplicates == 0)
                results.append({
                    "assertion": "expect_column_values_to_be_unique",
                    "column": r["column"],
                    "passed": passed,
                    "total_records": total_rows,
                    "unexpected_count": duplicates,
                    "unexpected_percent": round((duplicates / total_rows * 100.0), 2) if total_rows > 0 else 0.0
                })
            elif rtype == "between":
                passed = (val == 0)
                results.append({
                    "assertion": "expect_column_values_to_be_between",
                    "column": r["column"],
                    "min_val": r["min_val"],
                    "max_val": r["max_val"],
                    "passed": passed,
                    "total_records": total_rows,
                    "unexpected_count": val,
                    "unexpected_percent": round((val / total_rows * 100.0), 2) if total_rows > 0 else 0.0
                })
            elif rtype == "in_set":
                passed = (val == 0)
                results.append({
                    "assertion": "expect_column_values_to_be_in_set",
                    "column": r["column"],
                    "allow_null": meta["allow_null"],
                    "allowed_value_count": meta["allowed_value_count"],
                    "passed": passed,
                    "total_records": total_rows,
                    "unexpected_count": val,
                    "unexpected_percent": _unexpected_percent(val, total_rows)
                })
            elif rtype == "regex":
                passed = (val == 0)
                results.append({
                    "assertion": "expect_column_values_to_match_regex",
                    "column": r["column"],
                    "pattern": meta["pattern"],
                    "allow_null": meta["allow_null"],
                    "passed": passed,
                    "total_records": total_rows,
                    "unexpected_count": val,
                    "unexpected_percent": _unexpected_percent(val, total_rows)
                })
            elif rtype == "row_count":
                passed = (r["min_rows"] <= total_rows <= r["max_rows"])
                results.append({
                    "assertion": "expect_table_row_count_to_be_between",
                    "min_rows": r["min_rows"],
                    "max_rows": r["max_rows"],
                    "actual_rows": total_rows,
                    "passed": passed
                })
            else:
                passed = False
                results.append({
                    "assertion": "unsupported_rule",
                    "rule_type": r.get("type"),
                    "passed": False,
                    "message": f"Rule type is not implemented. Supported: {_SUPPORTED_RULES}.",
                })

            if passed:
                passed_count += 1

        total_rules = len(rules)
        health_score = round((passed_count / total_rules * 100.0), 1) if total_rules > 0 else 100.0
        duration_ms = round((time.time() - start_t) * 1000, 2)

        return {
            "table_name": table,
            "total_assertions": total_rules,
            "passed_assertions": passed_count,
            "failed_assertions": total_rules - passed_count,
            "data_health_score": health_score,
            "all_passed": (passed_count == total_rules),
            "scan_duration_ms": duration_ms,
            "assertion_results": results
        }
