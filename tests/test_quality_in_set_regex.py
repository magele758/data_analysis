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
