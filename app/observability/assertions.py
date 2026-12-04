from typing import Dict, List, Any, Optional
import duckdb
import time

from app.engine.sql_guard import safe_ident, safe_table_ref

MAX_IN_SET_VALUES = 200
MAX_REGEX_PATTERN_LEN = 500
_SUPPORTED_RULES = "not_null, unique, between, row_count, in_set, regex"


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
        col, bound, allow_null = DataQualityAssertions._prepare_in_set(column, values, allow_null)
        total = con.execute(f"SELECT count(*) FROM {table_sql}").fetchone()[0]
        predicate = DataQualityAssertions._in_set_predicate(col, len(bound), allow_null)
        unexpected = con.execute(
            f"SELECT count(*) FROM {table_sql} WHERE {predicate}",
            bound
        ).fetchone()[0]
        return {
            "assertion": "expect_column_values_to_be_in_set",
            "column": column,
            "allow_null": allow_null,
            "allowed_value_count": len(bound),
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
        col, pattern, allow_null = DataQualityAssertions._prepare_regex(
            con, column, pattern, allow_null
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
    def _prepare_in_set(column: Any, values: Any, allow_null: Any):
        if not isinstance(column, str) or column == "":
            raise ValueError("in_set requires column")
        col = safe_ident(column)
        if not isinstance(values, list) or len(values) == 0:
            raise ValueError("in_set values must be a non-empty list")
        if len(values) > MAX_IN_SET_VALUES:
            raise ValueError(f"in_set accepts at most {MAX_IN_SET_VALUES} values")
        for value in values:
            if isinstance(value, (list, dict, tuple, set)):
                raise ValueError("in_set values must be scalars")
        return col, list(values), DataQualityAssertions._allow_null_flag(allow_null)

    @staticmethod
    def _prepare_regex(con: duckdb.DuckDBPyConnection, column: Any, pattern: Any, allow_null: Any):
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
        return col, pattern, DataQualityAssertions._allow_null_flag(allow_null)

    @staticmethod
    def _in_set_predicate(col: str, size: int, allow_null: bool) -> str:
        placeholders = ", ".join("?" for _ in range(size))
        if allow_null:
            return f"{col} IS NOT NULL AND {col} NOT IN ({placeholders})"
        return f"{col} IS NULL OR {col} NOT IN ({placeholders})"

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
            return {"table_name": table, "total_assertions": 0, "passed_assertions": 0, "data_health_score": 100.0, "assertion_results": []}

        start_t = time.time()
        
        # Build consolidated SELECT list
        agg_clauses = ["count(*) AS _total_count"]
        clause_map = []
        params = []

        for idx, r in enumerate(rules):
            rtype = r.get("type")
            alias = f"_metric_{idx}"

            if rtype == "not_null":
                col = safe_ident(r["column"])
                agg_clauses.append(f'count(CASE WHEN {col} IS NULL THEN 1 END) AS {alias}')
                clause_map.append((idx, r, "not_null"))
            elif rtype == "unique":
                col = safe_ident(r["column"])
                agg_clauses.append(f'count(DISTINCT {col}) AS {alias}')
                clause_map.append((idx, r, "unique"))
            elif rtype == "between":
                col = safe_ident(r["column"])
                agg_clauses.append(f'count(CASE WHEN {col} < ? OR {col} > ? THEN 1 END) AS {alias}')
                params.extend([r["min_val"], r["max_val"]])
                clause_map.append((idx, r, "between"))
            elif rtype == "row_count":
                # uses _total_count
                clause_map.append((idx, r, "row_count"))
            elif rtype == "in_set":
                try:
                    col, bound, allow_null = cls._prepare_in_set(
                        r.get("column"), r.get("values"), r.get("allow_null", False)
                    )
                except ValueError as exc:
                    clause_map.append((idx, r, "invalid", cls._invalid_rule(
                        r, "expect_column_values_to_be_in_set", str(exc)
                    )))
                    continue
                predicate = cls._in_set_predicate(col, len(bound), allow_null)
                agg_clauses.append(f'count(CASE WHEN {predicate} THEN 1 END) AS {alias}')
                params.extend(bound)
                clause_map.append((idx, r, "in_set", {
                    "allow_null": allow_null,
                    "allowed_value_count": len(bound),
                }))
            elif rtype == "regex":
                try:
                    col, pattern, allow_null = cls._prepare_regex(
                        con, r.get("column"), r.get("pattern"), r.get("allow_null", False)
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

        consolidated_sql = f"SELECT {', '.join(agg_clauses)} FROM {safe_table_ref(table)}"
        row = con.execute(consolidated_sql, params).fetchone()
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
