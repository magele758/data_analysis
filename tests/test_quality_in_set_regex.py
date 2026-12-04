"""in_set and regex quality assertions: one parameterized scan, no sample leakage."""
import inspect
import json

import duckdb
from fastapi.testclient import TestClient

from app.config import settings
from app.cluster.session_manager import SessionManager
from app.main import app
from app.mcp_server import assert_data_quality
from app.observability.assertions import (
    MAX_IN_SET_VALUES,
    MAX_REGEX_PATTERN_LEN,
    DataQualityAssertions,
)
from app.schemas.requests import QualitySuiteRequest

SECRET = "SECRET_BAD_TOKEN_999"
SUPPORTED_MESSAGE = (
    "Rule type is not implemented. Supported: not_null, unique, between, row_count, in_set, regex."
)


def _con(rows):
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE items (id INTEGER, status VARCHAR, amount INTEGER, code VARCHAR)"
    )
    con.executemany("INSERT INTO items VALUES (?, ?, ?, ?)", rows)
    return con


def _suite(con, rules, table="items"):
    return DataQualityAssertions.run_suite(con, table, rules)


def _rule(res, index):
    return res["assertion_results"][index]


def _assert_no_samples(payload):
    blob = json.dumps(payload, ensure_ascii=False)
    assert SECRET not in blob
    assert "unexpected_values" not in blob
    assert "sample_values" not in blob


def test_constants_and_contract_text():
    assert MAX_IN_SET_VALUES == 200
    assert MAX_REGEX_PATTERN_LEN == 500
    description = QualitySuiteRequest.model_fields["rules"].description
    for name in ("not_null", "unique", "between", "row_count", "in_set", "regex"):
        assert name in description
    assert "sample" in description
    source = inspect.getsource(assert_data_quality)
    assert "in_set" in source
    assert "regex" in source
    assert "sample values" in source


def test_in_set_all_match_including_quoted_value():
    con = _con([
        (1, "gold", 10, "A1"),
        (2, "O'Brien", 11, "A2"),
    ])
    res = _suite(con, [{
        "type": "in_set",
        "column": "status",
        "values": ["gold", "O'Brien"],
    }])
    row = _rule(res, 0)
    assert res["all_passed"] is True
    assert row["assertion"] == "expect_column_values_to_be_in_set"
    assert row["passed"] is True
    assert row["allow_null"] is False
    assert row["allowed_value_count"] == 2
    assert row["unexpected_count"] == 0
    assert row["unexpected_percent"] == 0.0
    assert row["total_records"] == 2

    direct = DataQualityAssertions.expect_column_values_to_be_in_set(
        con, "items", "status", ["gold", "O'Brien"], False
    )
    assert direct["unexpected_count"] == 0
    assert direct["passed"] is True


def test_in_set_partial_allow_null_and_default_rejects_null():
    con = _con([
        (1, "gold", 1, "A1"),
        (2, "silver", 1, "nope"),
        (3, None, 1, None),
    ])
    denied = _suite(con, [{
        "type": "in_set",
        "column": "status",
        "values": ["gold"],
    }])
    allowed = _suite(con, [{
        "type": "in_set",
        "column": "status",
        "values": ["gold"],
        "allow_null": True,
    }])
    denied_row = _rule(denied, 0)
    allowed_row = _rule(allowed, 0)
    assert denied_row["passed"] is False
    assert denied_row["allow_null"] is False
    assert denied_row["unexpected_count"] == 2
    assert denied_row["unexpected_percent"] == 66.67
    assert allowed_row["passed"] is False
    assert allowed_row["allow_null"] is True
    assert allowed_row["unexpected_count"] == 1
    assert allowed_row["unexpected_percent"] == 33.33

    direct = DataQualityAssertions.expect_column_values_to_be_in_set(
        con, "items", "status", ["gold"], True
    )
    assert direct["unexpected_count"] == 1
    assert direct["allow_null"] is True


def test_in_set_empty_over_limit_and_bad_column_fail_one_rule():
    con = _con([(1, "gold", 1, "A1")])
    con.execute("CREATE TABLE keep_me (id INTEGER)")
    con.execute("INSERT INTO keep_me VALUES (1)")
    values_201 = ["gold"] + [f"pad{i}" for i in range(200)]
    res = _suite(con, [
        {"type": "in_set", "column": "status", "values": []},
        {"type": "in_set", "column": "status", "values": values_201},
        {"type": "in_set", "column": "status", "values": "gold"},
        {"type": "in_set", "values": ["gold"]},
        {"type": "in_set", "column": "bad-name", "values": ["gold"]},
        {"type": "in_set", "column": "status", "values": [["nested"]]},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
    ])
    assert res["total_assertions"] == 7
    assert res["passed_assertions"] == 1
    assert res["failed_assertions"] == 6
    assert res["all_passed"] is False
    messages = [row["message"] for row in res["assertion_results"][:6]]
    assert all(row["assertion"] == "expect_column_values_to_be_in_set" for row in res["assertion_results"][:6])
    assert all(row["passed"] is False for row in res["assertion_results"][:6])
    assert "non-empty list" in messages[0]
    assert "at most 200" in messages[1]
    assert "non-empty list" in messages[2]
    assert "requires column" in messages[3]
    assert "Invalid SQL identifier" in messages[4]
    assert "scalars" in messages[5]
    assert res["assertion_results"][6]["passed"] is True
    assert con.execute("SELECT id FROM keep_me").fetchone()[0] == 1

    exact = _suite(con, [{
        "type": "in_set",
        "column": "status",
        "values": ["gold"] + [f"pad{i}" for i in range(199)],
    }])
    assert _rule(exact, 0)["passed"] is True
    assert _rule(exact, 0)["allowed_value_count"] == 200


def test_regex_all_match_and_partial_allow_null():
    clean = _con([(1, "gold", 1, "A1"), (2, "silver", 2, "A2")])
    matched = _suite(clean, [{
        "type": "regex",
        "column": "code",
        "pattern": r"^A[0-9]$",
    }])
    assert _rule(matched, 0)["assertion"] == "expect_column_values_to_match_regex"
    assert _rule(matched, 0)["passed"] is True
    assert _rule(matched, 0)["pattern"] == r"^A[0-9]$"
    assert _rule(matched, 0)["allow_null"] is False
    assert _rule(matched, 0)["unexpected_count"] == 0

    mixed = _con([
        (1, "gold", 1, "A1"),
        (2, "silver", 1, "nope"),
        (3, None, 1, None),
    ])
    denied = _suite(mixed, [{
        "type": "regex",
        "column": "code",
        "pattern": r"^A[0-9]$",
    }])
    allowed = _suite(mixed, [{
        "type": "regex",
        "column": "code",
        "pattern": r"^A[0-9]$",
        "allow_null": True,
    }])
    assert _rule(denied, 0)["unexpected_count"] == 2
    assert _rule(denied, 0)["passed"] is False
    assert _rule(allowed, 0)["unexpected_count"] == 1
    assert _rule(allowed, 0)["allow_null"] is True
    assert _rule(allowed, 0)["passed"] is False

    direct = DataQualityAssertions.expect_column_values_to_match_regex(
        mixed, "items", "code", r"^A[0-9]$", True
    )
    assert direct["unexpected_count"] == 1
    assert direct["passed"] is False


def test_regex_length_and_invalid_pattern_do_not_fail_siblings():
    con = _con([(1, "gold", 1, "o" * 498)])
    con.execute("CREATE TABLE keep_me (id INTEGER)")
    con.execute("INSERT INTO keep_me VALUES (7)")
    pattern_500 = "^" + ("o" * 498) + "$"
    assert len(pattern_500) == 500
    accepted = _suite(con, [
        {"type": "regex", "column": "code", "pattern": pattern_500},
        {"type": "not_null", "column": "id"},
    ])
    assert accepted["all_passed"] is True
    assert _rule(accepted, 0)["pattern"] == pattern_500

    pattern_501 = "^" + ("o" * 499) + "$"
    assert len(pattern_501) == 501
    rejected = _suite(con, [
        {"type": "regex", "column": "code", "pattern": "[unclosed"},
        {"type": "regex", "column": "code", "pattern": ""},
        {"type": "regex", "column": "code", "pattern": pattern_501},
        {"type": "regex", "column": "code;drop", "pattern": "^ok$"},
        {"type": "regex", "pattern": "^ok$"},
        {"type": "not_null", "column": "id"},
        {"type": "row_count", "min_rows": 1, "max_rows": 5},
    ])
    assert rejected["passed_assertions"] == 2
    assert rejected["failed_assertions"] == 5
    assert rejected["all_passed"] is False
    failed = rejected["assertion_results"][:5]
    assert all(row["assertion"] == "expect_column_values_to_match_regex" for row in failed)
    assert all(row["passed"] is False for row in failed)
    assert "Invalid regex pattern" in failed[0]["message"]
    assert "non-empty string" in failed[1]["message"]
    assert "exceeds 500" in failed[2]["message"]
    assert "Invalid SQL identifier" in failed[3]["message"]
    assert "requires column" in failed[4]["message"]
    assert rejected["assertion_results"][5]["passed"] is True
    assert rejected["assertion_results"][6]["passed"] is True
    assert con.execute("SELECT id FROM keep_me").fetchone()[0] == 7


def test_mixed_rules_keep_parameter_order():
    rows = [
        (1, "gold", 5, "A1"),
        (2, "gold", 15, "A2"),
        (3, "silver", 25, "nope"),
        (4, None, None, None),
        (5, SECRET, 8, "A3"),
    ]
    con = _con(rows)
    res = _suite(con, [
        {"type": "between", "column": "amount", "min_val": 0, "max_val": 20},
        {"type": "regex", "column": "code", "pattern": "[unclosed"},
        {"type": "in_set", "column": "status", "values": ["gold", "silver"], "allow_null": False},
        {"type": "regex", "column": "code", "pattern": r"^A[0-9]$", "allow_null": True},
        {"type": "not_null", "column": "id"},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
    ])
    assert [row["passed"] for row in res["assertion_results"]] == [
        False, False, False, False, True, True,
    ]
    assert res["assertion_results"][0]["unexpected_count"] == 1
    assert res["assertion_results"][1]["assertion"] == "expect_column_values_to_match_regex"
    assert "Invalid regex pattern" in res["assertion_results"][1]["message"]
    assert res["assertion_results"][2]["unexpected_count"] == 2
    assert res["assertion_results"][2]["allowed_value_count"] == 2
    assert res["assertion_results"][3]["unexpected_count"] == 1
    assert res["assertion_results"][4]["unexpected_count"] == 0
    assert res["passed_assertions"] == 2
    assert res["failed_assertions"] == 4
    _assert_no_samples(res)

    ordered = _suite(con, [
        {"type": "regex", "column": "code", "pattern": r"^A[0-9]$", "allow_null": False},
        {"type": "in_set", "column": "status", "values": ["gold"], "allow_null": True},
        {"type": "between", "column": "amount", "min_val": 10, "max_val": 20},
        {"type": "not_null", "column": "status"},
        {"type": "row_count", "min_rows": 5, "max_rows": 5},
    ])
    assert [row["unexpected_count"] for row in ordered["assertion_results"][:4]] == [2, 2, 3, 1]
    assert ordered["assertion_results"][4]["passed"] is True
    assert ordered["all_passed"] is False
    _assert_no_samples(ordered)


def test_failure_payload_never_returns_bad_samples():
    con = _con([
        (1, "gold", 1, "A1"),
        (2, SECRET, 99, "nope"),
    ])
    res = _suite(con, [
        {"type": "in_set", "column": "status", "values": ["gold"], "allow_null": False},
        {"type": "regex", "column": "code", "pattern": r"^A[0-9]$", "allow_null": False},
        {"type": "between", "column": "amount", "min_val": 0, "max_val": 10},
    ])
    assert res["assertion_results"][0]["unexpected_count"] == 1
    assert res["assertion_results"][1]["unexpected_count"] == 1
    assert res["assertion_results"][2]["unexpected_count"] == 1
    _assert_no_samples(res)
    for row in res["assertion_results"]:
        assert "values" not in row
        assert set(row) <= {
            "assertion", "column", "allow_null", "allowed_value_count", "pattern",
            "passed", "total_records", "unexpected_count", "unexpected_percent",
            "min_val", "max_val", "message",
        }


def test_unsupported_rule_still_counts_as_failed():
    con = _con([(1, "gold", 1, "A1")])
    res = _suite(con, [
        {"type": "foreign_key", "column": "id"},
        {"type": "row_count", "min_rows": 1, "max_rows": 5},
    ])
    assert res["all_passed"] is False
    assert res["passed_assertions"] == 1
    assert res["failed_assertions"] == 1
    assert res["data_health_score"] == 50.0
    unsupported = res["assertion_results"][0]
    assert unsupported["assertion"] == "unsupported_rule"
    assert unsupported["rule_type"] == "foreign_key"
    assert unsupported["passed"] is False
    assert unsupported["message"] == SUPPORTED_MESSAGE


def test_rest_and_mcp_reports_match():
    rows = [
        (1, "gold", 5, "A1"),
        (2, SECRET, 25, "nope"),
        (3, None, 15, None),
    ]
    session_id = "p2c_quality_in_set"
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute(
        "CREATE OR REPLACE TABLE q_items (id INTEGER, status VARCHAR, amount INTEGER, code VARCHAR)"
    )
    con.executemany("INSERT INTO q_items VALUES (?, ?, ?, ?)", rows)
    rules = [
        {"type": "between", "column": "amount", "min_val": 0, "max_val": 20},
        {"type": "in_set", "column": "status", "values": ["gold"], "allow_null": True},
        {"type": "regex", "column": "code", "pattern": r"^A[0-9]$", "allow_null": False},
        {"type": "not_null", "column": "id"},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
        {"type": "foreign_key", "column": "id"},
    ]
    keys = settings.api_key_list
    headers = {"X-API-Key": keys[0]} if keys else {}
    client = TestClient(app, headers=headers)
    response = client.post("/api/v1/observability/assert", json={
        "session_id": session_id,
        "table": "q_items",
        "rules": rules,
    })
    assert response.status_code == 200
    rest = response.json()
    mcp_body = json.loads(assert_data_quality(session_id, "q_items", rules))
    assert mcp_body["status"] == "success"
    mcp_report = mcp_body["quality_report"]
    rest.pop("scan_duration_ms", None)
    mcp_report.pop("scan_duration_ms", None)
    assert rest == mcp_report
    assert rest["passed_assertions"] == 2
    assert rest["failed_assertions"] == 4
    assert [row["unexpected_count"] for row in rest["assertion_results"][:4]] == [1, 1, 2, 0]
    assert rest["assertion_results"][5]["assertion"] == "unsupported_rule"
    _assert_no_samples(rest)
    _assert_no_samples(mcp_body)


# ---------------- audit round 1 regressions ----------------

import asyncio
import logging
from pathlib import Path

import pytest
from fastmcp import Client

from app.mcp_server import mcp
from app.schemas.responses import QualitySuiteResponse


def _session_table(session_id, rows, table="q_audit"):
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute(
        f"CREATE OR REPLACE TABLE {table} (id INTEGER, status VARCHAR, amount INTEGER, code VARCHAR)"
    )
    con.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?)", rows)
    return table


def _rest_client():
    keys = settings.api_key_list
    return TestClient(app, headers={"X-API-Key": keys[0]} if keys else {})


def _mcp_call(arguments):
    async def run():
        async with Client(mcp) as client:
            result = await client.call_tool("assert_data_quality", arguments, raise_on_error=False)
            return result.is_error, result.content[0].text
    return asyncio.run(run())


def test_varchar_column_numeric_in_set_never_crashes_or_leaks(caplog):
    caplog.set_level(logging.DEBUG)
    session_id = "p2c_audit_varchar_numeric"
    table = _session_table(session_id, [
        (1, "1", 1, "A1"),
        (2, SECRET, 2, "A2"),
        (3, "2", 3, "A3"),
        (4, None, 4, "A4"),
    ])
    rules = [
        {"type": "in_set", "column": "status", "values": [1, 2]},
        {"type": "in_set", "column": "status", "values": [1, 2], "allow_null": True},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
    ]
    response = _rest_client().post("/api/v1/observability/assert", json={
        "session_id": session_id, "table": table, "rules": rules,
    })
    assert response.status_code == 200
    body = response.json()
    assert body["assertion_results"][0]["unexpected_count"] == 2
    assert body["assertion_results"][1]["unexpected_count"] == 1
    assert body["assertion_results"][2]["passed"] is True
    QualitySuiteResponse(**body)
    assert SECRET not in response.text

    is_error, text = _mcp_call({"session_id": session_id, "table": table, "rules": rules})
    assert not is_error
    mcp_body = json.loads(text)
    assert mcp_body["status"] == "success"
    assert SECRET not in text
    assert mcp_body["quality_report"]["assertion_results"][2]["passed"] is True
    assert SECRET not in caplog.text


def test_numeric_column_in_set_is_type_safe():
    con = duckdb.connect()
    con.execute("CREATE TABLE n (v DOUBLE, i INTEGER, b BOOLEAN)")
    con.execute("INSERT INTO n VALUES (1.0, 1, true), (2.5, 2, false), (NULL, NULL, NULL)")
    res = _suite(con, [
        {"type": "in_set", "column": "v", "values": [1, 2.5]},
        {"type": "in_set", "column": "v", "values": ["1", "abc"], "allow_null": True},
        {"type": "in_set", "column": "i", "values": ["abc"], "allow_null": True},
        {"type": "in_set", "column": "i", "values": [1, 2.0], "allow_null": True},
        {"type": "in_set", "column": "b", "values": [True, "false"], "allow_null": True},
        {"type": "in_set", "column": "b", "values": ["maybe"], "allow_null": True},
    ], table="n")
    assert [r["unexpected_count"] for r in res["assertion_results"]] == [1, 1, 2, 0, 0, 2]
    assert res["assertion_results"][2]["allowed_value_count"] == 1


@pytest.mark.parametrize("allow_null", [False, True])
def test_in_set_values_with_null_fail_single_rule(allow_null):
    con = _con([(1, "gold", 1, "A1"), (2, "silver", 1, "A2")])
    res = _suite(con, [
        {"type": "in_set", "column": "status", "values": ["gold", None], "allow_null": allow_null},
        {"type": "row_count", "min_rows": 1, "max_rows": 5},
    ])
    row = _rule(res, 0)
    assert row["passed"] is False
    assert "cannot contain null" in row["message"]
    assert "allow_null" in row["message"]
    assert _rule(res, 1)["passed"] is True
    assert res["failed_assertions"] == 1
    with pytest.raises(ValueError, match="cannot contain null"):
        DataQualityAssertions.expect_column_values_to_be_in_set(
            con, "items", "status", ["gold", None], allow_null
        )


def test_unknown_column_fails_only_that_rule():
    con = _con([(1, "gold", 1, "A1")])
    res = _suite(con, [
        {"type": "in_set", "column": "nonexistent_col", "values": ["gold"]},
        {"type": "regex", "column": "nonexistent_col", "pattern": "^A"},
        {"type": "not_null", "column": "nonexistent_col"},
        {"type": "unique", "column": "nonexistent_col"},
        {"type": "between", "column": "nonexistent_col", "min_val": 0, "max_val": 1},
        {"type": "row_count", "min_rows": 1, "max_rows": 5},
        {"type": "not_null", "column": "id"},
    ])
    failed = res["assertion_results"][:5]
    assert all(r["passed"] is False for r in failed)
    assert all(
        r["message"] == "Column 'nonexistent_col' does not exist in table 'items'" for r in failed
    )
    assert res["assertion_results"][5]["passed"] is True
    assert res["assertion_results"][6]["passed"] is True
    assert res["passed_assertions"] == 2
    assert res["failed_assertions"] == 5
    with pytest.raises(ValueError, match="does not exist"):
        DataQualityAssertions.expect_column_values_to_match_regex(
            con, "items", "nonexistent_col", "^A"
        )


def test_missing_table_and_scan_errors_are_sanitized():
    con = _con([(1, SECRET, 1, "A1")])
    with pytest.raises(ValueError, match="does not exist or is not accessible"):
        _suite(con, [{"type": "row_count", "min_rows": 0, "max_rows": 5}], table="no_such")
    # between on VARCHAR holding non-numeric text would raise a DuckDB conversion error
    with pytest.raises(ValueError) as exc_info:
        _suite(con, [{"type": "between", "column": "status", "min_val": 1, "max_val": 2}])
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(exc_info.value.__cause__)


def test_empty_rules_response_matches_schema():
    session_id = "p2c_audit_empty_rules"
    table = _session_table(session_id, [(1, "gold", 1, "A1")])
    response = _rest_client().post("/api/v1/observability/assert", json={
        "session_id": session_id, "table": table, "rules": [],
    })
    assert response.status_code == 200
    body = response.json()
    assert body["failed_assertions"] == 0
    assert body["all_passed"] is True
    assert body["scan_duration_ms"] == 0.0
    QualitySuiteResponse(**body)
    assert QualitySuiteResponse.model_fields.keys() >= {
        "table_name", "total_assertions", "passed_assertions", "failed_assertions",
        "data_health_score", "all_passed", "scan_duration_ms", "assertion_results",
    }


def test_rest_missing_table_is_client_error_without_leak():
    session_id = "p2c_audit_missing_table"
    _session_table(session_id, [(1, SECRET, 1, "A1")])
    response = _rest_client().post("/api/v1/observability/assert", json={
        "session_id": session_id, "table": "no_such_table",
        "rules": [{"type": "row_count", "min_rows": 0, "max_rows": 5}],
    })
    assert response.status_code == 400
    assert SECRET not in response.text


def test_mcp_client_mixed_rules_bad_rule_and_errors():
    session_id = "p2c_audit_mcp_mixed"
    table = _session_table(session_id, [
        (1, "gold", 5, "A1"),
        (2, SECRET, 25, "nope"),
        (3, None, 15, None),
    ])
    rules = [
        {"type": "in_set", "column": "status", "values": ["gold", None]},
        {"type": "in_set", "column": "nonexistent_col", "values": ["x"]},
        {"type": "regex", "column": "code", "pattern": r"^A[0-9]$", "allow_null": True},
        {"type": "between", "column": "amount", "min_val": 0, "max_val": 20},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
    ]
    is_error, text = _mcp_call({"session_id": session_id, "table": table, "rules": rules})
    assert not is_error
    report = json.loads(text)["quality_report"]
    QualitySuiteResponse(**report)
    results = report["assertion_results"]
    assert [r["passed"] for r in results] == [False, False, False, False, True]
    assert "cannot contain null" in results[0]["message"]
    assert "nonexistent_col" in results[1]["message"]
    assert SECRET not in text

    is_error, text = _mcp_call({
        "session_id": session_id, "table": "no_such_table",
        "rules": [{"type": "row_count", "min_rows": 0, "max_rows": 1}],
    })
    assert not is_error
    assert json.loads(text)["status"] == "error"
    assert SECRET not in text

    is_error, text = _mcp_call({
        "session_id": session_id, "table": table,
        "rules": [{"type": "between", "column": "status", "min_val": 1, "max_val": 2}],
    })
    assert json.loads(text)["status"] == "error"
    assert SECRET not in text

    is_error, text = _mcp_call({"session_id": "missing_session_xyz", "table": table, "rules": rules})
    assert json.loads(text)["status"] == "error"


def test_govern_js_keeps_regex_pattern_raw_and_isolates_rules():
    source = Path("app/web/static/sections/govern.js").read_text(encoding="utf-8")
    start = source.index('if (rule.type === "regex") {', source.index("function ruleBody"))
    block = source[start:source.index("throw new Error(nth", start)]
    assert "required(" not in block
    assert ".trim()" not in block.split("pattern:")[1].split("\n")[0]
    assert "pattern: rule.pattern" in block
    in_set_start = source.index('if (rule.type === "in_set") {', source.index("function ruleBody"))
    in_set_block = source[in_set_start:start]
    assert "required(" not in in_set_block
    assert "缺少允许值" not in in_set_block


# ---------------- audit round 2: exact numeric binding ----------------


def _post_quality(session_id, table, rules):
    response = _rest_client().post("/api/v1/observability/assert", json={
        "session_id": session_id, "table": table, "rules": rules,
    })
    return response


def _mcp_report(session_id, table, rules):
    is_error, text = _mcp_call({"session_id": session_id, "table": table, "rules": rules})
    assert not is_error
    body = json.loads(text)
    assert body["status"] == "success"
    return body["quality_report"], text


def test_bigint_in_set_keeps_exact_integer_beside_float():
    session_id = "p2c_audit_bigint_exact"
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute("CREATE OR REPLACE TABLE q_big (v BIGINT)")
    con.execute(
        "INSERT INTO q_big VALUES (?), (?)",
        [9007199254740992, 9007199254740993],
    )
    rules = [{"type": "in_set", "column": "v", "values": [9007199254740992, 0.5]}]
    response = _post_quality(session_id, "q_big", rules)
    assert response.status_code == 200
    row = response.json()["assertion_results"][0]
    assert row["passed"] is False
    assert row["unexpected_count"] == 1
    report, text = _mcp_report(session_id, "q_big", rules)
    mcp_row = report["assertion_results"][0]
    assert mcp_row["passed"] is False
    assert mcp_row["unexpected_count"] == 1
    assert "9007199254740993" not in text


def test_ubigint_and_decimal_in_set_do_not_collapse():
    session_id = "p2c_audit_ubigint_decimal"
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute("CREATE OR REPLACE TABLE q_exact (u UBIGINT, d DECIMAL(20,4))")
    con.execute(
        "INSERT INTO q_exact VALUES (?, ?), (?, ?)",
        [
            18446744073709551614, "9007199254740992.0000",
            18446744073709551615, "9007199254740993.0000",
        ],
    )
    rules = [
        {"type": "in_set", "column": "u", "values": [18446744073709551614, 0.5]},
        {"type": "in_set", "column": "d", "values": [9007199254740992, 0.5]},
    ]
    response = _post_quality(session_id, "q_exact", rules)
    assert response.status_code == 200
    body = response.json()
    assert [row["unexpected_count"] for row in body["assertion_results"]] == [1, 1]
    assert [row["passed"] for row in body["assertion_results"]] == [False, False]
    report, _text = _mcp_report(session_id, "q_exact", rules)
    assert [row["unexpected_count"] for row in report["assertion_results"]] == [1, 1]
    assert [row["passed"] for row in report["assertion_results"]] == [False, False]


def test_oversized_integer_whitelist_does_not_abort_suite():
    session_id = "p2c_audit_overflow_int"
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute("CREATE OR REPLACE TABLE q_int (i INTEGER)")
    con.execute("INSERT INTO q_int VALUES (1), (2)")
    rules = [
        {"type": "in_set", "column": "i", "values": ["9" * 310]},
        {"type": "row_count", "min_rows": 1, "max_rows": 10},
    ]
    response = _post_quality(session_id, "q_int", rules)
    assert response.status_code == 200
    body = response.json()
    assert body["assertion_results"][0]["passed"] is False
    assert body["assertion_results"][0]["unexpected_count"] == 2
    assert body["assertion_results"][1]["passed"] is True
    assert body["assertion_results"][1]["assertion"] == "expect_table_row_count_to_be_between"
    report, text = _mcp_report(session_id, "q_int", rules)
    assert report["assertion_results"][1]["passed"] is True
    assert "OverflowError" not in text
    assert "9" * 310 not in text


def test_non_scalar_in_set_fails_one_rule_without_conversion_error():
    session_id = "p2c_audit_composite"
    sess = SessionManager().get_or_create_session(session_id)
    con = sess.get_duckdb_conn()
    con.execute(
        "CREATE OR REPLACE TABLE q_arr (a DECIMAL(10,2)[], b DECIMAL(10,2)[2])"
    )
    con.execute("INSERT INTO q_arr VALUES ([1.00], [1.00, 2.00])")
    rules = [
        {"type": "in_set", "column": "a", "values": [1]},
        {"type": "in_set", "column": "b", "values": [1]},
        {"type": "row_count", "min_rows": 1, "max_rows": 5},
    ]
    response = _post_quality(session_id, "q_arr", rules)
    assert response.status_code == 200
    body = response.json()
    assert "ConversionException" not in response.text
    list_row, array_row, count_row = body["assertion_results"]
    assert list_row["passed"] is False
    assert array_row["passed"] is False
    expected = "in_set only supports scalar columns; got non-scalar column type DECIMAL[]"
    assert list_row["message"] == expected
    assert array_row["message"] == expected
    assert count_row["passed"] is True
    report, text = _mcp_report(session_id, "q_arr", rules)
    assert "ConversionException" not in text
    assert report["assertion_results"][0]["passed"] is False
    assert report["assertion_results"][1]["passed"] is False
    assert report["assertion_results"][2]["passed"] is True


def test_assert_data_quality_exception_path_writes_no_stdout(capsys, monkeypatch):
    session_id = "p2c_audit_stdio"
    table = _session_table(session_id, [(1, "gold", 1, "A1")])

    def explode(_con, _table, _rules):
        raise RuntimeError("should-not-leak-SECRET")

    monkeypatch.setattr("app.mcp_server.DataQualityAssertions.run_suite", explode)
    capsys.readouterr()
    text = assert_data_quality(session_id, table, [
        {"type": "row_count", "min_rows": 1, "max_rows": 1},
    ])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(text) == {"status": "error", "message": "Quality assertion failed"}
    assert "should-not-leak" not in text
    assert "SECRET" not in text


# ---------------- audit round 3: stdio purity, exact decimals, FLOAT, ENUM ----------------

import decimal
import os
import subprocess
import sys
import threading

from app.observability.assertions import _type_family


def _typed_con(ddl, insert_sql=None, params=None, table="t3"):
    con = duckdb.connect()
    con.execute(f"CREATE TABLE {table} ({ddl})")
    if insert_sql:
        con.execute(insert_sql, params or [])
    return con


def test_decimal38_maximums_match_exact_string_whitelist():
    max0 = "9" * 38
    max20 = "9" * 18 + "." + "9" * 20
    con = _typed_con(
        "a DECIMAL(38,0), b DECIMAL(38,20)",
        f"INSERT INTO t3 VALUES ({max0}, {max20}), (-{max0}, -{max20})",
    )
    res = _suite(con, [
        {"type": "in_set", "column": "a", "values": [max0, "-" + max0]},
        {"type": "in_set", "column": "b", "values": [max20, "-" + max20]},
    ], table="t3")["assertion_results"]
    for row in res:
        assert row["unexpected_count"] == 0
        assert row["passed"] is True


@pytest.mark.parametrize("column_type", ["DECIMAL(10,2)", "DOUBLE", "FLOAT", "INTEGER"])
def test_extreme_exponent_strings_do_not_raise_overflow(column_type):
    con = _typed_con(f"v {column_type}", "INSERT INTO t3 VALUES (1), (2)")
    try:
        res = _suite(con, [
            {"type": "in_set", "column": "v", "values": ["1e9999999999", "-1e9999999999", "1e99999999999999999999"]},
            {"type": "row_count", "min_rows": 2, "max_rows": 2},
        ], table="t3")
    except decimal.DecimalException as exc:  # pragma: no cover - regression guard
        pytest.fail(f"decimal exception escaped: {exc!r}")
    assert res["assertion_results"][0]["unexpected_count"] == 2
    assert res["assertion_results"][0]["passed"] is False
    assert res["assertion_results"][1]["passed"] is True


def test_zero_with_huge_exponent_is_cheap_and_matches_zero():
    con = _typed_con("d DECIMAL(10,2), x DOUBLE", "INSERT INTO t3 VALUES (0, 0)")
    res = _suite(con, [
        {"type": "in_set", "column": "d", "values": ["0e9999999999"]},
        {"type": "in_set", "column": "x", "values": ["0e9999999999"]},
    ], table="t3")["assertion_results"]
    assert [r["unexpected_count"] for r in res] == [0, 0]


@pytest.mark.parametrize("column_type", ["INTEGER", "BIGINT", "HUGEINT", "DECIMAL(18,3)", "DOUBLE", "FLOAT"])
@pytest.mark.parametrize("huge", [int("9" * 310), "9" * 310])
def test_huge_integer_numeric_and_string_are_filtered(column_type, huge):
    con = _typed_con(f"v {column_type}", "INSERT INTO t3 VALUES (1), (2)")
    res = _suite(con, [
        {"type": "in_set", "column": "v", "values": [huge]},
        {"type": "row_count", "min_rows": 2, "max_rows": 2},
    ], table="t3")
    assert res["assertion_results"][0]["unexpected_count"] == 2
    assert res["assertion_results"][1]["passed"] is True


def test_float_column_binds_as_float32_and_underflow_never_matches_zero():
    con = _typed_con("f FLOAT", "INSERT INTO t3 VALUES (0.1)")
    res = _suite(con, [{"type": "in_set", "column": "f", "values": [0.1]}], table="t3")
    assert res["assertion_results"][0]["unexpected_count"] == 0
    assert res["assertion_results"][0]["passed"] is True

    con = _typed_con("f FLOAT, d DOUBLE", "INSERT INTO t3 VALUES (0.0, 0.0)")
    res = _suite(con, [
        {"type": "in_set", "column": "f", "values": ["1e-50"]},
        {"type": "in_set", "column": "d", "values": ["1e-500"]},
        {"type": "in_set", "column": "f", "values": ["1e50"]},
    ], table="t3")["assertion_results"]
    assert [r["unexpected_count"] for r in res] == [1, 1, 1]


def test_enum_with_brackets_is_scalar_but_enum_array_is_not():
    assert _type_family("ENUM('[ready]', 'pending')") == "text"
    for non_scalar in (
        "ENUM('[ready]', 'pending')[]",
        "DECIMAL(10,2)[]",
        "DECIMAL(10,2)[2]",
        "STRUCT(a INTEGER)",
        "MAP(VARCHAR, INTEGER)",
        "UNION(a INTEGER, b VARCHAR)",
    ):
        assert _type_family(non_scalar) == "non_scalar", non_scalar
    assert _type_family("DECIMAL(10,2)") == "numeric"

    con = duckdb.connect()
    con.execute("CREATE TYPE st AS ENUM ('[ready]', 'pending')")
    con.execute("CREATE TABLE t3 (s st, arr st[])")
    con.execute("INSERT INTO t3 VALUES ('[ready]', ['pending']), ('pending', ['pending'])")
    res = _suite(con, [
        {"type": "in_set", "column": "s", "values": ["[ready]", "pending"]},
        {"type": "in_set", "column": "s", "values": ["[ready]"]},
        {"type": "in_set", "column": "arr", "values": ["pending"]},
        {"type": "row_count", "min_rows": 2, "max_rows": 2},
    ], table="t3")["assertion_results"]
    assert res[0]["passed"] is True and res[0]["unexpected_count"] == 0
    assert res[1]["passed"] is False and res[1]["unexpected_count"] == 1
    assert res[2]["passed"] is False and "non-scalar" in res[2]["message"]
    assert res[3]["passed"] is True


def _stdio_session(requests):
    """Drive `python -m app.mcp_server` over real stdio; return (frames, raw stdout lines)."""
    root = Path(__file__).resolve().parent.parent
    # Default INFO level on purpose: the MCP SDK's "Processing request" records must
    # land on stderr, never between JSON-RPC frames on stdout.
    env = {k: v for k, v in os.environ.items() if k not in ("DATA_AGENT_LOG_LEVEL", "LOG_LEVEL")}
    env.update({"PYTHONPATH": str(root), "DATA_AGENT_MCP_TRANSPORT": "stdio"})
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.mcp_server"],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True,
    )
    watchdog = threading.Timer(90, proc.kill)
    watchdog.start()
    lines = []
    try:
        for request in requests:
            proc.stdin.write(json.dumps(request) + "\n")
            proc.stdin.flush()
            if "id" not in request:
                continue
            while True:  # stay in lockstep: wait for this request's response frame
                line = proc.stdout.readline()
                assert line, "MCP server closed stdout early"
                if line.strip():
                    lines.append(line.strip())
                    try:
                        if json.loads(line).get("id") == request["id"]:
                            break
                    except ValueError:
                        continue  # polluted line: keep it for the caller's strict check
        rest, _ = proc.communicate(timeout=30)
        lines.extend(line for line in rest.splitlines() if line.strip())
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
    return lines


def test_stdio_scan_error_keeps_stdout_pure_json_rpc(tmp_path):
    csv_path = tmp_path / "stdio_q.csv"
    csv_path.write_text(f"id,status\n1,gold\n2,{SECRET}\n", encoding="utf-8")
    session_id = "p2c_r3_stdio"

    def call(req_id, name, arguments):
        return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "r3-test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        call(2, "import_excel_or_csv", {
            "file_path": str(csv_path), "dataset_name": "stdio_q", "session_id": session_id}),
        # VARCHAR holding non-numeric text vs numeric bounds: DuckDB raises inside the scan.
        call(3, "assert_data_quality", {
            "session_id": session_id, "table": "stdio_q",
            "rules": [{"type": "between", "column": "status", "min_val": 1, "max_val": 2}]}),
        call(4, "assert_data_quality", {
            "session_id": session_id, "table": "stdio_q",
            "rules": [{"type": "row_count", "min_rows": 1, "max_rows": 5}]}),
    ]
    lines = _stdio_session(requests)
    frames = []
    for line in lines:
        frame = json.loads(line)  # any WARNING/log line fails here
        assert frame.get("jsonrpc") == "2.0", line
        frames.append(frame)
    by_id = {f["id"]: f for f in frames if "id" in f}
    assert {1, 2, 3, 4} <= set(by_id)
    scan = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert scan["status"] == "error"
    assert SECRET not in "\n".join(lines)
    ok = json.loads(by_id[4]["result"]["content"][0]["text"])
    assert ok["status"] == "success"
    assert ok["quality_report"]["assertion_results"][0]["passed"] is True


# ---------------- audit round 4: INFO stdio, enum redaction, FLT_MAX, raw ints ----------------

CANARY = "secret_canary_enum_val"
FLT_MAX_READBACK = 3.4028234663852886e+38


def test_enum_array_in_set_redacts_labels_and_keeps_siblings():
    session_id = "p2c_r4_enum"
    con = SessionManager().get_or_create_session(session_id).get_duckdb_conn()
    con.execute(f"CREATE OR REPLACE TABLE q_enum (e ENUM('{CANARY}', 'other')[], n INTEGER)")
    con.execute(f"INSERT INTO q_enum VALUES (['{CANARY}'], 1)")
    assert con.execute("DESCRIBE q_enum").fetchall()[0][1].count(CANARY) == 1  # type string does carry it
    rules = [
        {"type": "in_set", "column": "e", "values": ["other"]},
        {"type": "in_set", "column": "n", "values": [1]},
        {"type": "row_count", "min_rows": 1, "max_rows": 1},
    ]
    response = _post_quality(session_id, "q_enum", rules)
    assert response.status_code == 200
    assert CANARY not in response.text
    rows = response.json()["assertion_results"]
    assert rows[0]["passed"] is False
    assert rows[0]["message"] == "in_set only supports scalar columns; got non-scalar column type ENUM[]"
    assert rows[1]["passed"] is True and rows[2]["passed"] is True
    report, text = _mcp_report(session_id, "q_enum", rules)
    assert CANARY not in text
    assert [r["passed"] for r in report["assertion_results"]] == [False, True, True]


def test_non_scalar_kind_names_are_coarse():
    con = duckdb.connect()
    con.execute(
        f"CREATE TABLE t4 (s STRUCT(a VARCHAR), m MAP(VARCHAR, INTEGER), l INTEGER[], "
        f"u UNION(x INTEGER, {CANARY} VARCHAR))"
    )
    res = _suite(con, [
        {"type": "in_set", "column": c, "values": [1]} for c in ("s", "m", "l", "u")
    ], table="t4")["assertion_results"]
    assert [r["message"].rsplit(" ", 1)[1] for r in res] == ["STRUCT", "MAP", "INTEGER[]", "UNION"]
    assert CANARY not in json.dumps(res)


def test_float_max_finite_matches_and_overflow_is_filtered():
    con = _typed_con("f FLOAT")
    con.execute("INSERT INTO t3 VALUES (3.4028234663852886e+38)")
    read_back = con.execute("SELECT f FROM t3").fetchone()[0]
    assert read_back == FLT_MAX_READBACK
    res = _suite(con, [
        {"type": "in_set", "column": "f", "values": [read_back]},
        {"type": "in_set", "column": "f", "values": [3.5e38]},
    ], table="t3")["assertion_results"]
    assert res[0]["unexpected_count"] == 0 and res[0]["passed"] is True
    assert res[1]["unexpected_count"] == 1 and res[1]["passed"] is False


def test_raw_json_bigint_matches_exactly_over_rest_and_mcp():
    session_id = "p2c_r4_raw_int"
    con = SessionManager().get_or_create_session(session_id).get_duckdb_conn()
    con.execute("CREATE OR REPLACE TABLE q_raw (v BIGINT)")
    con.execute("INSERT INTO q_raw VALUES (9007199254740993)")
    body = (
        '{"session_id": "%s", "table": "q_raw", "rules": '
        '[{"type": "in_set", "column": "v", "values": [9007199254740993]}, '
        '{"type": "in_set", "column": "v", "values": [9007199254740992]}]}' % session_id
    )
    response = _rest_client().post(
        "/api/v1/observability/assert", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 200
    rows = response.json()["assertion_results"]
    assert (rows[0]["passed"], rows[0]["unexpected_count"]) == (True, 0)
    assert (rows[1]["passed"], rows[1]["unexpected_count"]) == (False, 1)

    report, _text = _mcp_report(session_id, "q_raw", [
        {"type": "in_set", "column": "v", "values": [9007199254740993]}])
    row = report["assertion_results"][0]
    assert (row["passed"], row["unexpected_count"]) == (True, 0)


def test_scan_error_path_emits_no_log_records(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    con = _con([(1, SECRET, 1, "A1")])
    capsys.readouterr()
    with pytest.raises(ValueError) as exc_info:
        _suite(con, [{"type": "between", "column": "status", "min_val": 1, "max_val": 2}])
    assert type(exc_info.value).__name__ == "QualityScanError"
    assert [r for r in caplog.records if r.name.startswith("app.observability")] == []
    assert capsys.readouterr().out == ""
    assert SECRET not in str(exc_info.value)


# ---------------- audit round 5: single rounding for FLOAT/DOUBLE strings ----------------

from app.observability.assertions import _float_param

_F32_CASES = [
    # (stored SQL literal, whitelist value, expected unexpected_count)
    ("CAST('7.0064923216240854e-46' AS FLOAT)", "7.0064923216240854e-46", 0),
    ("CAST('0.0' AS FLOAT)", "7.0064923216240853e-46", 1),
    ("CAST('0.0' AS FLOAT)", "1e-50", 1),
    ("CAST('1.0000000596046448' AS FLOAT)", "1.0000000596046448", 0),
    ("CAST('1.0' AS FLOAT)", "1.0000000596046448", 1),
]


@pytest.mark.parametrize("stored,value,expected", _F32_CASES)
def test_float32_string_whitelist_rounds_once_operator(stored, value, expected):
    con = _typed_con("f FLOAT", f"INSERT INTO t3 VALUES ({stored})")
    row = _suite(con, [{"type": "in_set", "column": "f", "values": [value]}], table="t3")["assertion_results"][0]
    assert row["unexpected_count"] == expected
    assert row["passed"] is (expected == 0)


def test_float32_boundaries_and_double_underflow_operator():
    con = _typed_con("f FLOAT", "INSERT INTO t3 VALUES (3.4028234663852886e+38)")
    res = _suite(con, [
        {"type": "in_set", "column": "f", "values": [3.4028234663852886e+38]},
        {"type": "in_set", "column": "f", "values": [3.5e38]},
    ], table="t3")["assertion_results"]
    assert [r["unexpected_count"] for r in res] == [0, 1]
    con = _typed_con("d DOUBLE", "INSERT INTO t3 VALUES (0.0)")
    row = _suite(con, [{"type": "in_set", "column": "d", "values": ["1e-500"]}], table="t3")["assertion_results"][0]
    assert row["unexpected_count"] == 1


def test_float_param_returns_unrounded_decimal_string():
    assert _float_param("1.0000000596046448", "FLOAT") == "1.0000000596046448"
    assert _float_param("-0", "FLOAT") == "0"
    assert _float_param("7.0064923216240853e-46", "FLOAT") is None
    assert _float_param("7.0064923216240854e-46", "FLOAT") is not None
    assert _float_param("1e-500", "DOUBLE") is None
    assert _float_param("3.5e38", "FLOAT") is None
    assert _float_param("1e400", "DOUBLE") is None


def test_float32_single_rounding_over_rest():
    session_id = "p2c_r5_float32"
    con = SessionManager().get_or_create_session(session_id).get_duckdb_conn()
    con.execute("CREATE OR REPLACE TABLE q_f32 (sub FLOAT, zero FLOAT, near1 FLOAT, one FLOAT)")
    con.execute(
        "INSERT INTO q_f32 VALUES (CAST('7.0064923216240854e-46' AS FLOAT), 0.0, "
        "CAST('1.0000000596046448' AS FLOAT), 1.0)"
    )
    rules = [
        {"type": "in_set", "column": "sub", "values": ["7.0064923216240854e-46"]},
        {"type": "in_set", "column": "zero", "values": ["7.0064923216240853e-46"]},
        {"type": "in_set", "column": "near1", "values": ["1.0000000596046448"]},
        {"type": "in_set", "column": "one", "values": ["1.0000000596046448"]},
    ]
    response = _post_quality(session_id, "q_f32", rules)
    assert response.status_code == 200
    assert [r["unexpected_count"] for r in response.json()["assertion_results"]] == [0, 1, 0, 1]
    report, _text = _mcp_report(session_id, "q_f32", rules)
    assert [r["unexpected_count"] for r in report["assertion_results"]] == [0, 1, 0, 1]


# ---------------- focused fix: regex rejects non-scalar columns ----------------

SECRET_FIELD = "secret_field_canary"
SECRET_LABEL = "secret_label_canary"


def _regex_suite_rules(*columns):
    return [{"type": "regex", "column": c, "pattern": ".*"} for c in columns] + [
        {"type": "row_count", "min_rows": 1, "max_rows": 1},
    ]


def _non_scalar_session(session_id):
    con = SessionManager().get_or_create_session(session_id).get_duckdb_conn()
    con.execute(f"CREATE OR REPLACE TABLE q_rx (s STRUCT({SECRET_FIELD} VARCHAR), "
                f"e ENUM('{SECRET_LABEL}', 'other')[], n VARCHAR)")
    con.execute(f"INSERT INTO q_rx VALUES ({{'{SECRET_FIELD}': 'v'}}, ['{SECRET_LABEL}'], 'x')")
    return "q_rx"


def _assert_regex_rejected(results, kinds):
    for row, kind in zip(results, kinds):
        assert row["passed"] is False
        assert row["message"] == f"regex only supports scalar columns; got non-scalar column type {kind}"
    assert results[len(kinds)]["passed"] is True  # row_count sibling still evaluated


def test_regex_non_scalar_columns_fail_one_rule_over_rest_and_mcp_client():
    table = _non_scalar_session("p2c_rx_nonscalar")
    rules = _regex_suite_rules("s", "e")
    response = _post_quality("p2c_rx_nonscalar", table, rules)
    assert response.status_code == 200
    for secret in (SECRET_FIELD, SECRET_LABEL):
        assert secret not in response.text
    _assert_regex_rejected(response.json()["assertion_results"], ["STRUCT", "ENUM[]"])
    report, text = _mcp_report("p2c_rx_nonscalar", table, rules)
    for secret in (SECRET_FIELD, SECRET_LABEL):
        assert secret not in text
    _assert_regex_rejected(report["assertion_results"], ["STRUCT", "ENUM[]"])


def test_regex_scalar_column_still_works_beside_non_scalar():
    table = _non_scalar_session("p2c_rx_scalar")
    res = _post_quality("p2c_rx_scalar", table, [
        {"type": "regex", "column": "s", "pattern": ".*"},
        {"type": "regex", "column": "n", "pattern": "^x$"},
    ]).json()["assertion_results"]
    assert [r["passed"] for r in res] == [False, True]


def test_stdio_regex_non_scalar_columns_keep_stdout_pure_json_rpc(tmp_path):
    import pyarrow as pa
    import pyarrow.parquet as pq

    path = tmp_path / "stdio_rx.parquet"
    pq.write_table(pa.table({
        "s": pa.array([{SECRET_FIELD: "v"}]),
        "l": pa.array([[SECRET_LABEL]]),
    }), path)
    session_id = "p2c_rx_stdio"

    def call(req_id, name, arguments):
        return {"jsonrpc": "2.0", "id": req_id, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "rx-test", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        call(2, "import_excel_or_csv", {
            "file_path": str(path), "dataset_name": "stdio_rx", "session_id": session_id}),
        call(3, "assert_data_quality", {
            "session_id": session_id, "table": "stdio_rx", "rules": _regex_suite_rules("s", "l")}),
    ]
    lines = _stdio_session(requests)
    frames = [json.loads(line) for line in lines]  # any non-JSON line fails here
    assert all(f.get("jsonrpc") == "2.0" for f in frames)
    by_id = {f["id"]: f for f in frames if "id" in f}
    assert {1, 2, 3} <= set(by_id)
    for secret in (SECRET_FIELD, SECRET_LABEL):
        assert secret not in "\n".join(lines)
    body = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert body["status"] == "success"
    results = body["quality_report"]["assertion_results"]
    assert [r["passed"] for r in results] == [False, False, True]
    assert results[0]["message"].endswith("column type STRUCT")
    assert results[1]["message"].rsplit(" ", 1)[1].endswith("[]")
