"""P2-a: ARIMA order search, calendar gap policy, weekly spine, and safe MAPE."""
import json
import warnings

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from statsmodels.tools.sm_exceptions import ConvergenceWarning
from statsmodels.tsa.arima.model import ARIMA as RealARIMA

from app.cluster.session_manager import SessionManager
from app.config import settings
from app.main import app
from app.mcp_server import timeseries_forecast
from app.operators.mining import timeseries as ts
from app.operators.mining.timeseries import (
    _calendar_spine,
    _holdout_comparison,
    _mape,
    run_timeseries_forecast,
)

SID = "p2a_ts_order_gap"
API_KEY = "test-key-12345"


def _rest_client(monkeypatch):
    """Accept API_KEY for this test only.

    Pytest imports every listed module before any test runs. Other files assign
    settings.API_KEYS at import, which replaces DATA_AGENT_API_KEYS. Pinning the
    key here keeps the REST calls independent of collection order.
    """
    monkeypatch.setattr(settings, "API_KEYS", API_KEY)
    return TestClient(app, headers={"X-API-Key": API_KEY})


@pytest.fixture(scope="module")
def con():
    session = SessionManager().get_or_create_session(SID)
    return session.get_duckdb_conn()


def _insert(con, table, rows):
    con.execute(f"CREATE OR REPLACE TABLE {table} (day VARCHAR, sales DOUBLE)")
    values = ", ".join("('" + str(day).replace("'", "") + "', " + str(float(value)) + ")" for day, value in rows)
    con.execute(f"INSERT INTO {table} VALUES {values}")


def _insert_index(con, table, values):
    """Integer time keys stay off the calendar spine, so the model sees the series as written."""
    con.execute(f"CREATE OR REPLACE TABLE {table} (day INTEGER, sales DOUBLE)")
    payload = ", ".join(f"({index}, {float(value)})" for index, value in values)
    con.execute(f"INSERT INTO {table} VALUES {payload}")


def _ar1(n, phi, seed):
    rng = np.random.default_rng(seed)
    shocks = rng.normal(0.0, 1.0, n)
    values = np.empty(n, dtype=float)
    values[0] = shocks[0]
    for index in range(1, n):
        values[index] = phi * values[index - 1] + shocks[index]
    return values


def _assert_auto_selection(result, benchmark):
    selection = result["order_selection"]
    assert result["evidence"]["method"] == "arima"
    assert selection["mode"] == "auto"
    assert result["selected_order"] == selection["selected_order"]
    assert selection["selected_order"] == [int(part) for part in selection["selected_order"]]
    candidates = selection["candidates"]
    assert candidates
    assert all({"order", "aic", "converged"} <= set(row) for row in candidates)
    assert benchmark in [tuple(row["order"]) for row in candidates]
    converged = [row for row in candidates if row["converged"] and row["aic"] is not None]
    assert converged
    best = min(converged, key=lambda row: (row["aic"], row["order"]))
    chosen = next(row for row in candidates if row["order"] == result["selected_order"])
    if chosen["converged"]:
        assert result["selected_order"] == best["order"]
        assert selection["selected_aic"] == pytest.approx(best["aic"])
    bench = next(row for row in candidates if tuple(row["order"]) == benchmark)
    if bench["converged"] and bench["aic"] is not None:
        assert selection["selected_aic"] <= bench["aic"] + 1e-6
    text = " ".join(result["evidence"]["caveats"])
    assert "candidate" in text.lower()
    assert str(result["selected_order"]) in text


def test_auto_order_prefers_low_aic_on_ar1_and_random_walk(con):
    ar_rows = [(index + 1, value) for index, value in enumerate(_ar1(64, 0.75, 11))]
    _insert_index(con, "p2a_ar1", ar_rows)
    ar_result = run_timeseries_forecast(
        SID, "p2a_ar1", "day", "sales", horizon=2, model_type="arima", order="auto"
    )
    _assert_auto_selection(ar_result, (1, 0, 0))
    assert ar_result["selected_order"][0] >= 1

    rng = np.random.default_rng(19)
    walk = np.cumsum(rng.normal(0.0, 1.0, 64))
    _insert_index(con, "p2a_walk", [(index + 1, value) for index, value in enumerate(walk)])
    walk_result = run_timeseries_forecast(
        SID, "p2a_walk", "day", "sales", horizon=2, model_type="arima", order="auto"
    )
    _assert_auto_selection(walk_result, (0, 1, 0))
    assert walk_result["selected_order"][1] == 1


def test_gap_policy_error_raises_and_rest_returns_400(con, monkeypatch):
    rows = []
    for day in range(1, 16):
        if day == 8:
            continue
        rows.append((f"2024-03-{day:02d}", 20 + day))
    _insert(con, "p2a_gap_days", rows)
    with pytest.raises(ValueError, match="missing day periods; gap_policy=error"):
        run_timeseries_forecast(
            SID, "p2a_gap_days", "day", "sales", horizon=2, gap_policy="error"
        )
    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json={
        "session_id": SID,
        "dataset_name": "p2a_gap_days",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 2,
        "model_type": "arima",
        "gap_policy": "error",
    })
    assert response.status_code == 400
    assert "gap_policy=error" in response.json()["detail"]


def test_gap_policy_interpolate_does_not_fill_zero():
    days = pd.date_range("2024-04-01", periods=12, freq="D")
    kept = [day for day in days if day != pd.Timestamp("2024-04-06")]
    frame = pd.DataFrame({
        "day": kept,
        "val": [10.0 * (day.day) for day in kept],
    })
    values, report = _calendar_spine(frame, "day", gap_policy="interpolate")
    assert report["status"] == "ok"
    assert report["gap_policy"] == "interpolate"
    assert report["missing_periods"] == 1
    assert report["step"] == "day"
    filled = float(values[5])
    assert filled == pytest.approx(60.0)
    assert 0.0 not in set(np.round(values, 6))


def test_interpolate_forecast_records_policy(con):
    rows = []
    for day in range(1, 15):
        if day == 6:
            continue
        rows.append((f"2024-05-{day:02d}", float(day * 10)))
    _insert(con, "p2a_interp", rows)
    result = run_timeseries_forecast(
        SID, "p2a_interp", "day", "sales", horizon=2, gap_policy="interpolate"
    )
    assert result["calendar"]["gap_policy"] == "interpolate"
    assert result["calendar"]["missing_periods"] == 1
    text = " ".join(result["evidence"]["caveats"]).lower()
    assert "linear interpolation" in text
    assert "zero" in text


def test_weekly_spine_counts_gaps_from_first_weekday():
    start = pd.Timestamp("2024-01-03")
    observed = [start + pd.Timedelta(days=7 * index) for index in range(20) if index != 5]
    frame = pd.DataFrame({"week": observed, "val": [float(index + 3) for index in range(len(observed))]})
    _values, report = _calendar_spine(frame, "week", gap_policy="zero")
    assert report["status"] == "ok"
    assert report["step"] == "week"
    assert report["seasonal_period"] == 52
    assert report["missing_periods"] == 1
    assert report["spine_points"] == 20
    assert report["gap_policy"] == "zero"
    full = pd.date_range(observed[0], observed[-1], freq="7D")
    assert full[0].dayofweek == start.dayofweek
    assert pd.Timestamp("2024-01-03") + pd.Timedelta(days=7 * 5) in set(full)
    assert len(full) == 20


def test_weekly_forecast_uses_week_step(con):
    start = pd.Timestamp("2024-01-03")
    rows = [
        ((start + pd.Timedelta(days=7 * index)).date().isoformat(), float(index + 4))
        for index in range(16)
        if index != 4
    ]
    _insert(con, "p2a_weeks", rows)
    result = run_timeseries_forecast(SID, "p2a_weeks", "day", "sales", horizon=2)
    assert result["calendar"]["step"] == "week"
    assert result["calendar"]["seasonal_period"] == 52
    assert result["calendar"]["missing_periods"] == 1
    assert result["calendar"]["gap_policy"] == "zero"
    assert result["selected_order"] == [1, 1, 1]
    assert result["evidence"]["method"] == "arima"


def test_mape_is_none_when_actuals_are_all_zero():
    assert _mape([0, 0.0, 0], [1.0, 2.0, 3.0]) is None
    assert _mape([0, 4.0], [1.0, 2.0]) == pytest.approx(0.5)

    hold = 8
    history = np.array([float(index + 2) for index in range(32)] + [0.0] * hold, dtype=float)
    compared = _holdout_comparison(history, "arima", 7, (1, 1, 1))
    assert compared["status"] == "ok"
    assert compared["model_mape"] is None
    assert compared["naive_mape"] is None
    assert compared["seasonal_naive_mape"] is None
    assert compared["beats_naive"] is None
    assert compared["beats_seasonal_naive"] is None
    assert compared["model_mape"] != 0.0
    lowered = compared["caveat"].lower()
    assert "all zero" in lowered
    assert "undefined" in lowered


def test_zero_holdout_forecast_does_not_report_zero_mape(con):
    rows = [(index + 1, 5.0 if index < 16 else 0.0) for index in range(20)]
    _insert_index(con, "p2a_zero_tail", rows)
    result = run_timeseries_forecast(SID, "p2a_zero_tail", "day", "sales", horizon=2)
    assert result["holdout"]["status"] == "ok"
    assert result["holdout"]["model_mape"] is None
    assert result["holdout"]["naive_mape"] is None
    assert result["holdout"]["beats_naive"] is None
    assert result["holdout"]["model_mape"] != 0.0
    assert "all zero" in result["holdout"]["caveat"].lower()


def test_convergence_warning_is_written_to_caveats(con, monkeypatch):
    class Wrapped:
        def __init__(self, endog, order=None, *args, **kwargs):
            self._model = RealARIMA(endog, order=order, *args, **kwargs)

        def fit(self, *args, **kwargs):
            warnings.warn(
                "Maximum Likelihood optimization failed to converge.",
                ConvergenceWarning,
            )
            return self._model.fit(*args, **kwargs)

    monkeypatch.setattr(ts, "ARIMA", Wrapped)
    rows = [(index + 1, float(index + 2)) for index in range(18)]
    _insert_index(con, "p2a_warn", rows)
    result = run_timeseries_forecast(SID, "p2a_warn", "day", "sales", horizon=2, order="fixed")
    text = " ".join(result["evidence"]["caveats"])
    assert "ConvergenceWarning" in text
    assert "converge" in text.lower()
    assert result["order_selection"]["candidates"][0]["converged"] is False


def test_fixed_defaults_match_across_engine_rest_and_mcp(con, monkeypatch):
    rows = [(index + 1, 10.0 + index) for index in range(18)]
    _insert_index(con, "p2a_fixed", rows)
    direct = run_timeseries_forecast(SID, "p2a_fixed", "day", "sales", horizon=3, model_type="arima")
    assert direct["selected_order"] == [1, 1, 1]
    assert direct["order_selection"]["mode"] == "fixed"
    assert direct["order_selection"]["candidates"][0]["order"] == [1, 1, 1]
    assert direct["evidence"]["method"] == "arima"
    assert direct["calendar"]["status"] == "not_a_date"

    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json={
        "session_id": SID,
        "dataset_name": "p2a_fixed",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 3,
        "model_type": "arima",
    })
    assert response.status_code == 200
    body = response.json()["statistics"]
    assert body["selected_order"] == direct["selected_order"]
    assert body["forecasts"] == direct["forecasts"]
    assert body["order_selection"]["mode"] == "fixed"
    assert body["calendar"] == direct["calendar"]

    mcp_body = json.loads(timeseries_forecast(SID, "p2a_fixed", "day", "sales", 3, "arima"))
    assert mcp_body["status"] == "success"
    forecast = mcp_body["forecast"]
    assert forecast["selected_order"] == direct["selected_order"]
    assert forecast["forecasts"] == direct["forecasts"]
    assert forecast["order_selection"] == direct["order_selection"]
    assert "layer" in mcp_body["chart_spec"]


def test_invalid_order_and_gap_policy_are_rejected(con):
    rows = [(index + 1, float(index + 2)) for index in range(12)]
    _insert_index(con, "p2a_bad_args", rows)
    with pytest.raises(ValueError, match="order must be"):
        run_timeseries_forecast(SID, "p2a_bad_args", "day", "sales", order="bic")
    with pytest.raises(ValueError, match="gap_policy must be"):
        run_timeseries_forecast(SID, "p2a_bad_args", "day", "sales", gap_policy="drop")
