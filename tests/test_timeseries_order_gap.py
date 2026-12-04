"""P2-a: ARIMA order search, calendar gap policy, weekly spine, and safe MAPE."""
import json
import warnings
from collections import Counter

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


class _Proxy:
    """Real fit result whose mle_retvals is overridden per fit."""

    def __init__(self, real, converged):
        self._real = real
        self.mle_retvals = {"converged": converged}

    def __getattr__(self, name):
        return getattr(self._real, name)


def _wrapped_arima(converged_for, seen=None, barrier=None):
    """ARIMA stand-in. converged_for(endog, order) decides the converged flag."""

    class Wrapped:
        def __init__(self, endog, order=None, *args, **kwargs):
            self._endog = np.asarray(endog, dtype=float)
            self._order = tuple(order)
            self._model = RealARIMA(endog, order=order, *args, **kwargs)

        def fit(self, *args, **kwargs):
            if seen is not None:
                seen.append(dict(kwargs))
            if barrier is not None:
                barrier.wait(timeout=10)
            flag = converged_for(self._endog, self._order)
            if not flag:
                warnings.warn("Maximum Likelihood optimization failed to converge.", ConvergenceWarning)
            return _Proxy(self._model.fit(*args, **kwargs), flag)

    return Wrapped


def test_convergence_warning_is_written_to_caveats(con, monkeypatch):
    seen = []
    monkeypatch.setattr(ts, "ARIMA", _wrapped_arima(lambda *_: False, seen))
    rows = [(index + 1, float(index + 2)) for index in range(18)]
    _insert_index(con, "p2a_warn", rows)
    result = run_timeseries_forecast(SID, "p2a_warn", "day", "sales", horizon=2, order="fixed")
    text = " ".join(result["evidence"]["caveats"])
    assert "ConvergenceWarning" in text
    assert "converge" in text.lower()
    assert result["order_selection"]["candidates"][0]["converged"] is False
    assert seen and all(call["method_kwargs"]["maxiter"] == 50 for call in seen)


def test_auto_unconverged_is_written_to_caveats(con, monkeypatch):
    monkeypatch.setattr(ts, "ARIMA", _wrapped_arima(lambda *_: False))
    _insert_index(con, "p2a_warn_auto", [(index + 1, 10.0 + index + (index % 3)) for index in range(24)])
    result = run_timeseries_forecast(
        SID, "p2a_warn_auto", "day", "sales", horizon=2, order="auto"
    )
    selection = result["order_selection"]
    assert not any(row["converged"] for row in selection["candidates"])
    text = " ".join(result["evidence"]["caveats"])
    assert "ConvergenceWarning" in text
    assert "converge" in text.lower()
    assert result["selected_order"] in [row["order"] for row in selection["candidates"]]


def test_convergence_flags_do_not_cross_threads(monkeypatch):
    """Two overlapping fits: the unconverged one must not mark the converged one."""
    import threading

    barrier = threading.Barrier(2)
    short = np.cumsum(np.random.default_rng(3).normal(size=30))
    long = np.cumsum(np.random.default_rng(4).normal(size=31))
    monkeypatch.setattr(
        ts, "ARIMA", _wrapped_arima(lambda endog, _order: len(endog) != 30, barrier=barrier)
    )
    out = {}

    def work(name, series):
        for _ in range(3):
            out.setdefault(name, []).append(ts._fit_arima(series, (1, 1, 1)))

    threads = [
        threading.Thread(target=work, args=("a", short)),
        threading.Thread(target=work, args=("b", long)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert len(out["a"]) == len(out["b"]) == 3
    assert all(item[2] is False and item[3] for item in out["a"])
    assert all(item[2] is True and item[3] == [] for item in out["b"])


def test_weekly_off_grid_observation_is_kept_and_reported_irregular(con):
    start = pd.Timestamp("2024-01-03")
    days = [start + pd.Timedelta(days=7 * index) for index in range(20)]
    days[6] = days[6] + pd.Timedelta(days=1)
    values = [float(index + 3) for index in range(20)]
    values[6] = 1006.0
    frame = pd.DataFrame({"week": days, "val": values})
    for policy in ("zero", "interpolate", "error"):
        spined, report = _calendar_spine(frame, "week", gap_policy=policy)
        assert report["status"] == "irregular"
        assert report["off_grid_points"] == 1
        assert report["missing_periods"] is None or report["missing_periods"] >= 0
        assert list(spined) == values
        assert 1006.0 in spined

    several = days[:]
    several[10] = several[10] + pd.Timedelta(days=1)
    several[12] = several[12] + pd.Timedelta(days=1)
    spined, report = _calendar_spine(pd.DataFrame({"week": several, "val": values}), "week")
    assert report["status"] == "irregular"
    assert report["off_grid_points"] >= 2
    assert report["missing_periods"] is None or report["missing_periods"] >= 0
    assert len(spined) == len(values)

    _insert(con, "p2a_weeks_off", [(day.date().isoformat(), value) for day, value in zip(days, values)])
    result = run_timeseries_forecast(SID, "p2a_weeks_off", "day", "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["evidence"]["rows_used"] == 20
    assert 1006.0 in [row["value"] for row in result["historical_preview"]]
    assert "off the week grid" in " ".join(result["evidence"]["caveats"])


def test_auto_budget_exhausted_records_selected_order_in_candidates(monkeypatch):
    series = np.cumsum(np.random.default_rng(8).normal(size=40))
    ticks = {"n": 0}

    def clock():
        ticks["n"] += 1
        return 0.0 if ticks["n"] == 1 else 100.0

    monkeypatch.setattr(ts, "_now", clock)
    fitted, selection, notes = ts._select_arima_order(series, "auto")
    assert fitted is not None
    assert selection["budget_exhausted"] is True
    assert selection["selected_order"] == [1, 1, 1]
    orders = [row["order"] for row in selection["candidates"]]
    assert selection["selected_order"] in orders
    assert selection["candidates"][-1].get("fallback") is True
    assert len(selection["candidates"]) == 1
    assert "budget" in " ".join(notes).lower()

    ticks["n"] = 0

    def partial():
        ticks["n"] += 1
        return 0.0 if ticks["n"] <= 4 else 100.0

    monkeypatch.setattr(ts, "_now", partial)
    _fitted, selection, _notes = ts._select_arima_order(series, "auto")
    assert selection["budget_exhausted"] is True
    assert 1 <= len(selection["candidates"]) < len(ts._ARIMA_GRID)
    assert selection["selected_order"] in [row["order"] for row in selection["candidates"]]
    text = " ".join(_notes).lower()
    assert "stopped exploring the remaining" in text
    assert "final candidate" not in text


def test_auto_budget_exhausted_surfaces_in_forecast(con, monkeypatch):
    monkeypatch.setattr(ts, "_now", iter([0.0] + [100.0] * 1000).__next__)
    _insert_index(con, "p2a_budget", [(index + 1, 10.0 + index + (index % 4)) for index in range(30)])
    result = run_timeseries_forecast(SID, "p2a_budget", "day", "sales", horizon=2, order="auto")
    selection = result["order_selection"]
    assert selection["budget_exhausted"] is True
    assert result["selected_order"] in [row["order"] for row in selection["candidates"]]
    assert "budget" in " ".join(result["evidence"]["caveats"]).lower()


def _holdout_spy(monkeypatch):
    fits = []
    real = ts._fit_arima

    def spy(series, order):
        fits.append(np.array(series, dtype=float))
        return real(series, order)

    monkeypatch.setattr(ts, "_fit_arima", spy)
    return fits


def _gap_series(first_test_value):
    """40 spine points; the last training point (index 31) is a gap next to the holdout."""
    raw = np.array([10.0 + index + (index % 3) for index in range(40)])
    raw[31] = np.nan
    raw[32] = first_test_value
    return raw


def test_holdout_interpolate_does_not_leak_future_values(monkeypatch):
    fits = _holdout_spy(monkeypatch)
    results = []
    trains = []
    for value in (101.0, 9999.0):
        del fits[:]
        raw = _gap_series(value)
        filled = np.nan_to_num(raw, nan=0.0)
        results.append(
            _holdout_comparison(filled, "arima", 7, raw_vals=raw, gap_policy="interpolate")
        )
        trains.append(fits[0])
    assert np.array_equal(trains[0], trains[1])
    assert len(trains[0]) == 32
    assert trains[0][31] == pytest.approx(trains[0][30])
    assert trains[0][31] < 50
    assert results[0]["status"] == "ok"
    assert results[0]["naive_mape"] is not None


def test_holdout_interpolate_scores_only_observed_points():
    raw = np.array([10.0 + index for index in range(40)])
    raw[32:] = np.nan
    result = _holdout_comparison(
        np.nan_to_num(raw, nan=0.0), "arima", 7, raw_vals=raw, gap_policy="interpolate"
    )
    assert result["status"] == "ok"
    assert result["model_mape"] is None
    assert result["naive_mape"] is None
    assert result["beats_naive"] is None
    assert "no observed values" in result["caveat"]


def test_holdout_zero_policy_keeps_zero_fill_training():
    raw = np.array([10.0 + index for index in range(40)])
    raw[20] = np.nan
    result = _holdout_comparison(np.nan_to_num(raw, nan=0.0), "arima", 7, raw_vals=raw, gap_policy="zero")
    assert result["status"] == "ok"
    assert result["holdout_selected_order"] == [1, 1, 1]


def test_holdout_auto_selects_order_on_training_window_only(monkeypatch):
    rng = np.random.default_rng(5)
    vals = np.cumsum(rng.normal(size=60))
    hold = len(vals) // 5
    train = vals[:-hold]
    expected = ts._select_arima_order(train, "auto")[1]["selected_order"]

    fits = _holdout_spy(monkeypatch)
    result = _holdout_comparison(vals, "arima", None, order_mode="auto")
    assert result["status"] == "ok"
    assert result["holdout_selected_order"] == expected
    assert fits
    assert all(len(series) == len(train) for series in fits)
    assert all(np.array_equal(series, train) for series in fits)


def test_forecast_auto_reports_holdout_selected_order(con):
    rng = np.random.default_rng(6)
    walk = np.cumsum(rng.normal(size=50)) + 100.0
    _insert_index(con, "p2a_holdout_auto", [(index + 1, value) for index, value in enumerate(walk)])
    result = run_timeseries_forecast(
        SID, "p2a_holdout_auto", "day", "sales", horizon=2, order="auto"
    )
    holdout = result["holdout"]
    assert holdout["status"] == "ok"
    assert isinstance(holdout["holdout_selected_order"], list)
    assert len(holdout["holdout_selected_order"]) == 3
    assert "training window only" in holdout["caveat"]


def _mcp_tool_schema():
    import asyncio

    from fastmcp import Client

    from app.mcp_server import mcp

    async def go():
        async with Client(mcp) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    return asyncio.run(go())["timeseries_forecast"].inputSchema


def test_mcp_schema_exposes_order_and_gap_policy_enums():
    props = _mcp_tool_schema()["properties"]

    def enum_of(prop):
        found = prop.get("enum")
        if found is None:
            for branch in prop.get("anyOf", []):
                found = branch.get("enum", found)
        return found

    assert enum_of(props["order"]) == ["fixed", "auto"]
    assert enum_of(props["gap_policy"]) == ["zero", "interpolate", "error"]
    assert props["order"].get("default") == "fixed"
    assert props["gap_policy"].get("default") == "zero"


def test_non_default_args_match_across_engine_rest_and_mcp(con, monkeypatch):
    days = pd.date_range("2024-06-01", periods=40, freq="D")
    rows = [
        (day.date().isoformat(), 50.0 + index * 2 + (index % 5))
        for index, day in enumerate(days)
        if index not in (10, 25)
    ]
    _insert(con, "p2a_nondefault", rows)
    direct = run_timeseries_forecast(
        SID, "p2a_nondefault", "day", "sales", horizon=3, order="auto", gap_policy="interpolate"
    )
    assert direct["calendar"]["gap_policy"] == "interpolate"
    assert direct["calendar"]["missing_periods"] == 2
    assert direct["order_selection"]["mode"] == "auto"

    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json={
        "session_id": SID,
        "dataset_name": "p2a_nondefault",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 3,
        "model_type": "arima",
        "order": "auto",
        "gap_policy": "interpolate",
    })
    assert response.status_code == 200
    rest = response.json()["statistics"]
    mcp_body = json.loads(timeseries_forecast(
        SID, "p2a_nondefault", "day", "sales", 3, "arima", order="auto", gap_policy="interpolate"
    ))["forecast"]
    for other in (rest, mcp_body):
        assert other["selected_order"] == direct["selected_order"]
        assert other["forecasts"] == direct["forecasts"]
        assert other["calendar"] == direct["calendar"]
        assert other["holdout"] == direct["holdout"]
        assert other["order_selection"]["mode"] == "auto"
        assert [r["order"] for r in other["order_selection"]["candidates"]] == [
            r["order"] for r in direct["order_selection"]["candidates"]
        ]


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


class _InstantForecast:
    """Stand-in fit so the budget clock can be scripted without a real MLE."""

    def __init__(self, order):
        self.aic = float(100 - order[0] + order[1] + order[2])
        self.mle_retvals = {"converged": True}

    def forecast(self, steps):
        return np.ones(int(steps))

    def get_forecast(self, steps):
        steps = int(steps)

        class _Result:
            predicted_mean = np.ones(steps)

            def conf_int(self, alpha=0.05):
                return np.column_stack([np.zeros(steps), np.full(steps, 2.0)])

        return _Result()


def test_last_candidate_that_crosses_deadline_marks_budget_exhausted(con, monkeypatch):
    """The last grid candidate starts at t=4s and finishes at t=6s, past the 5s budget."""
    state = {"n": 0}
    last_pre = 2 * len(ts._ARIMA_GRID)

    def clock():
        state["n"] += 1
        index = state["n"]
        if index == 1 or index < last_pre:
            return 0.0
        if index == last_pre:
            return 4.0
        if index in (last_pre + 1, last_pre + 2):
            return 6.0
        # The holdout search on the training window stays inside its own budget.
        return 0.0

    def instant(series, order):
        spec = tuple(order)
        return _InstantForecast(spec), _InstantForecast(spec).aic, True, []

    monkeypatch.setattr(ts, "_now", clock)
    monkeypatch.setattr(ts, "_fit_arima", instant)
    _insert_index(con, "p2a_budget_cross", [(index + 1, 10.0 + index) for index in range(30)])
    result = run_timeseries_forecast(
        SID, "p2a_budget_cross", "day", "sales", horizon=2, order="auto"
    )
    selection = result["order_selection"]
    assert selection["budget_exhausted"] is True
    assert [row["order"] for row in selection["candidates"]] == [list(spec) for spec in ts._ARIMA_GRID]
    assert selection["selected_order"] in [row["order"] for row in selection["candidates"]]
    assert selection["candidates"][-1].get("fallback") is not True
    text = " ".join(result["evidence"]["caveats"]).lower()
    assert "budget_exhausted" in text
    assert "after fitting" in text
    assert "all 17 candidates were evaluated" in text
    assert "final candidate" in text
    assert "stopped exploring" not in text
    assert "remaining candidates were not explored" not in text
    assert "stopped early" not in text


def test_null_time_key_is_kept_on_weekly_series(con):
    start = pd.Timestamp("2024-01-03")
    days = [start + pd.Timedelta(days=7 * index) for index in range(12)]
    frame = pd.DataFrame({
        "week": days + [pd.NaT],
        "val": [float(index + 1) for index in range(12)] + [999.0],
    })
    values, report = _calendar_spine(frame, "week", gap_policy="zero")
    assert report["status"] == "irregular"
    assert report["unparseable_time_rows"] == 1
    assert len(values) == 13
    assert 999.0 in values

    _insert(con, "p2a_null_time", [(day.date().isoformat(), float(index + 1)) for index, day in enumerate(days)])
    con.execute("INSERT INTO p2a_null_time VALUES (NULL, 999)")
    result = run_timeseries_forecast(SID, "p2a_null_time", "day", "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["calendar"]["unparseable_time_rows"] == 1
    assert result["evidence"]["rows_used"] == 13
    assert 999.0 in [row["value"] for row in result["historical_preview"]]
    caveat = " ".join(result["evidence"]["caveats"]).lower()
    assert "null or unparseable" in caveat
    assert "no regular calendar spine" in caveat


def test_holdout_nonconvergence_is_recorded_for_fixed_and_auto(con, monkeypatch):
    full_len = 40
    monkeypatch.setattr(ts, "_ARIMA_GRID", ((1, 0, 0), (0, 1, 0), (1, 1, 1)))
    monkeypatch.setattr(
        ts,
        "ARIMA",
        _wrapped_arima(lambda endog, _order: len(np.asarray(endog)) >= full_len),
    )
    _insert_index(con, "p2a_holdout_conv", [(index + 1, float(index + 2)) for index in range(full_len)])
    alert = "holdout fit reports mle_retvals converged=false"
    for mode in ("fixed", "auto"):
        result = run_timeseries_forecast(
            SID, "p2a_holdout_conv", "day", "sales", horizon=2, order=mode
        )
        holdout = result["holdout"]
        assert holdout["status"] == "ok"
        assert holdout["converged"] is False
        assert alert in holdout["caveat"]
        assert alert in " ".join(result["evidence"]["caveats"])
        assert all(row["converged"] for row in result["order_selection"]["candidates"])


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_mcp_call_tool_matches_rest_for_nondefault_args(con, monkeypatch):
    from fastmcp import Client

    from app.mcp_server import mcp

    days = pd.date_range("2024-08-01", periods=36, freq="D")
    rows = [
        (day.date().isoformat(), 40.0 + index)
        for index, day in enumerate(days)
        if index != 9
    ]
    _insert(con, "p2a_mcp_call", rows)
    payload = {
        "session_id": SID,
        "dataset_name": "p2a_mcp_call",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 3,
        "model_type": "arima",
        "order": "auto",
        "gap_policy": "interpolate",
    }
    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json=payload)
    assert response.status_code == 200, response.text
    rest = response.json()["statistics"]
    assert rest["order_selection"]["mode"] == "auto"
    assert rest["calendar"]["gap_policy"] == "interpolate"

    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool("timeseries_forecast", payload)
    body = json.loads(result.content[0].text)
    assert body["status"] == "success"
    forecast = body["forecast"]
    assert forecast["selected_order"] == rest["selected_order"]
    assert forecast["forecasts"] == rest["forecasts"]
    assert forecast["calendar"] == rest["calendar"]
    assert forecast["holdout"] == rest["holdout"]
    assert [row["order"] for row in forecast["order_selection"]["candidates"]] == [
        row["order"] for row in rest["order_selection"]["candidates"]
    ]


def test_numeric_time_column_with_null_is_kept_and_reported(con):
    con.execute("CREATE OR REPLACE TABLE p2a_num_null (day INTEGER, sales DOUBLE)")
    payload = ", ".join(f"({index + 1}, {float(index + 1)})" for index in range(12))
    con.execute(f"INSERT INTO p2a_num_null VALUES {payload}")
    con.execute("INSERT INTO p2a_num_null VALUES (NULL, 999)")
    result = run_timeseries_forecast(SID, "p2a_num_null", "day", "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["calendar"]["unparseable_time_rows"] == 1
    assert result["evidence"]["rows_used"] == 13
    assert 999.0 in [row["value"] for row in result["historical_preview"]]
    caveat = " ".join(result["evidence"]["caveats"]).lower()
    assert "null or unparseable" in caveat

    # No NULL: numeric keys stay not_a_date, unchanged.
    _insert_index(con, "p2a_num_clean", [(index + 1, float(index + 2)) for index in range(12)])
    clean = run_timeseries_forecast(SID, "p2a_num_clean", "day", "sales", horizon=2)
    assert clean["calendar"]["status"] == "not_a_date"
    assert "unparseable_time_rows" not in clean["calendar"]


def test_duplicate_null_and_invalid_time_keys_are_counted_per_row(con):
    start = pd.Timestamp("2024-01-03")
    days = [start + pd.Timedelta(days=7 * index) for index in range(12)]
    _insert(con, "p2a_dup_bad", [(day.date().isoformat(), float(index + 1)) for index, day in enumerate(days)])
    con.execute("INSERT INTO p2a_dup_bad VALUES (NULL, 101), (NULL, 102), ('bad', 103), ('bad', 104)")
    result = run_timeseries_forecast(SID, "p2a_dup_bad", "day", "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["calendar"]["unparseable_time_rows"] == 4
    assert result["evidence"]["rows_used"] == 16
    assert "4 time key(s) are null or unparseable" in " ".join(result["evidence"]["caveats"])

    # The spine helper counts raw rows through row_count, not GROUP BY buckets.
    frame = pd.DataFrame({
        "week": days + [pd.NaT, "bad"],
        "val": [float(index + 1) for index in range(12)] + [203.0, 207.0],
        "row_count": [1] * 12 + [2, 2],
    })
    _vals, report = _calendar_spine(frame, "week")
    assert report["unparseable_time_rows"] == 4


def test_unparseable_time_rows_keep_all_raw_observations_while_clean_series_still_groups(con):
    # Two rows share one valid date: GROUP BY still merges them when no key is bad.
    rows = [(f"2024-02-{day:02d}", float(day)) for day in range(1, 13)]
    _insert(con, "p2a_group_clean", rows + [("2024-02-12", 5.0)])
    clean = run_timeseries_forecast(SID, "p2a_group_clean", "day", "sales", horizon=2)
    assert clean["calendar"]["status"] == "ok"
    assert clean["evidence"]["rows_used"] == 12
    assert len(clean["evidence"]["sql"]) == 1


def test_holt_holdout_nonconvergence_reaches_holdout_and_top_level_caveats(con, monkeypatch):
    full_len = 30
    real_es = ts.ExponentialSmoothing

    class FakeHolt:
        def __init__(self, endog, *args, **kwargs):
            self._n = len(endog)
            self._model = real_es(endog, *args, **kwargs)

        def fit(self, *args, **kwargs):
            return _Proxy(self._model.fit(*args, **kwargs), self._n >= full_len)

    monkeypatch.setattr(ts, "ExponentialSmoothing", FakeHolt)
    _insert_index(con, "p2a_holt_conv", [(index + 1, 10.0 + index + (index % 3)) for index in range(full_len)])
    result = run_timeseries_forecast(SID, "p2a_holt_conv", "day", "sales", horizon=2, model_type="holt")
    holdout = result["holdout"]
    assert holdout["status"] == "ok"
    assert holdout["converged"] is False
    assert "converged=false" in holdout["caveat"]
    assert "Holt" in holdout["caveat"]
    top = " ".join(result["evidence"]["caveats"])
    assert "converged=false" in top
    assert "Holt" in top


def test_holdout_fallback_failure_keeps_training_selection_notes(con, monkeypatch):
    full_len = 30
    clock = {"now": 0.0}

    def fake_fit(series, order):
        if len(series) >= full_len:
            fit = _InstantForecast(tuple(order))
            return fit, fit.aic, True, []
        clock["now"] += 10.0
        return None, None, False, ["ConvergenceWarning: simulated training-window failure"]

    monkeypatch.setattr(ts, "_now", lambda: clock["now"])
    monkeypatch.setattr(ts, "_fit_arima", fake_fit)
    _insert_index(con, "p2a_holdout_fail", [(index + 1, 10.0 + index + (index % 3)) for index in range(full_len)])
    result = run_timeseries_forecast(SID, "p2a_holdout_fail", "day", "sales", horizon=2, order="auto")
    holdout = result["holdout"]
    assert holdout["status"] == "failed"
    assert holdout["converged"] is False
    assert holdout["holdout_budget_exhausted"] is True
    notes = " ".join(holdout["selection_notes"])
    assert "ConvergenceWarning" in notes
    assert "budget_exhausted=true" in notes
    assert "ConvergenceWarning" in holdout["caveat"]
    assert "budget_exhausted=true" in holdout["caveat"]
    top = " ".join(result["evidence"]["caveats"])
    assert "ConvergenceWarning" in top
    assert "budget_exhausted=true" in top


@pytest.mark.parametrize("time_name", ["row_count", "val"])
def test_time_column_named_like_internal_alias_numeric_with_nulls(con, time_name):
    table = f"p2a_alias_num_{time_name}"
    con.execute(f'CREATE OR REPLACE TABLE {table} ("{time_name}" INTEGER, sales DOUBLE)')
    payload = ", ".join(f"({index + 1}, {float(index + 1)})" for index in range(12))
    con.execute(f"INSERT INTO {table} VALUES {payload}")
    con.execute(f"INSERT INTO {table} VALUES (NULL, 901), (NULL, 902)")
    result = run_timeseries_forecast(SID, table, time_name, "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["calendar"]["unparseable_time_rows"] == 2
    assert result["evidence"]["rows_used"] == 14
    assert "2 time key(s) are null or unparseable" in " ".join(result["evidence"]["caveats"])
    assert {901.0, 902.0} <= {row["value"] for row in result["historical_preview"]}


@pytest.mark.parametrize("time_name", ["row_count", "val"])
def test_time_column_named_like_internal_alias_text_with_duplicate_bad_keys(con, time_name):
    table = f"p2a_alias_txt_{time_name}"
    start = pd.Timestamp("2024-01-03")
    con.execute(f'CREATE OR REPLACE TABLE {table} ("{time_name}" VARCHAR, sales DOUBLE)')
    payload = ", ".join(
        f"('{(start + pd.Timedelta(days=7 * index)).date().isoformat()}', {float(index + 1)})"
        for index in range(12)
    )
    con.execute(f"INSERT INTO {table} VALUES {payload}")
    con.execute(f"INSERT INTO {table} VALUES (NULL, 101), (NULL, 102), ('bad', 103), ('bad', 104)")
    result = run_timeseries_forecast(SID, table, time_name, "sales", horizon=2)
    assert result["calendar"]["status"] == "irregular"
    assert result["calendar"]["unparseable_time_rows"] == 4
    assert result["evidence"]["rows_used"] == 16
    assert "4 time key(s) are null or unparseable" in " ".join(result["evidence"]["caveats"])


def test_calendar_spine_never_treats_time_column_as_row_count():
    frame = pd.DataFrame({
        "row_count": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, None, None],
        "val": [float(index) for index in range(14)],
    })
    _vals, report = _calendar_spine(frame, "row_count")
    assert report["unparseable_time_rows"] == 2


def test_unparseable_rows_keep_ungrouped_preview_and_chart(con, monkeypatch):
    start = pd.Timestamp("2024-01-03")
    rows = [((start + pd.Timedelta(days=7 * index)).date().isoformat(), float(index + 1)) for index in range(12)]
    _insert(con, "p2a_dup_preview", rows)
    con.execute("INSERT INTO p2a_dup_preview VALUES (NULL, 101), (NULL, 102), ('bad', 103), ('bad', 104)")
    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json={
        "session_id": SID,
        "dataset_name": "p2a_dup_preview",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 2,
    })
    assert response.status_code == 200
    body = response.json()
    preview = [row["value"] for row in body["statistics"]["historical_preview"]]
    assert len(preview) == 16
    assert {101.0, 102.0, 103.0, 104.0} <= set(preview)
    assert 203.0 not in preview and 207.0 not in preview
    chart = [row["val"] for row in body["chart_spec"]["data"]["values"] if row["type"] == "Historical"]
    assert {101.0, 102.0, 103.0, 104.0} <= set(chart)
    assert 203.0 not in chart and 207.0 not in chart


def test_holdout_forecast_exception_keeps_converged_fit_status(con, monkeypatch):
    full_len = 30

    class _RaisingForecast(_InstantForecast):
        def forecast(self, steps):
            raise RuntimeError("simulated forecast failure")

    def fake_fit(series, order):
        fit = _InstantForecast(tuple(order)) if len(series) >= full_len else _RaisingForecast(tuple(order))
        return fit, fit.aic, True, []

    monkeypatch.setattr(ts, "_fit_arima", fake_fit)
    _insert_index(con, "p2a_holdout_fc_raise", [(index + 1, 10.0 + index + (index % 3)) for index in range(full_len)])
    result = run_timeseries_forecast(SID, "p2a_holdout_fc_raise", "day", "sales", horizon=2, order="auto")
    holdout = result["holdout"]
    assert holdout["status"] == "failed"
    assert holdout["converged"] is True
    assert "converged=false" not in holdout.get("caveat", "")
    assert "converged=false" not in " ".join(result["evidence"]["caveats"])


_BAD_KEY_ROWS = [(None, 9001.0), (None, 9002.0), ("bad", 9003.0), ("bad", 9004.0)]


def _insert_bad_key_series(con, table):
    start = pd.Timestamp("2024-01-01")
    rows = [((start + pd.Timedelta(days=index)).date().isoformat(), float(index + 1)) for index in range(205)]
    _insert(con, table, rows)
    con.execute(
        f"INSERT INTO {table} VALUES (NULL, 9001), (NULL, 9002), ('bad', 9003), ('bad', 9004)"
    )


def _expected_bad_key_pairs(null_label):
    start = pd.Timestamp("2024-01-01")
    good = [((start + pd.Timedelta(days=i)).strftime("%Y-%m-%d"), float(i + 1)) for i in range(205)]
    bad = [(null_label if key is None else key, value) for key, value in _BAD_KEY_ROWS]
    return Counter(good + bad)


def _norm_time(value):
    text = str(value)
    return text[:10] if text[:4] == "2024" else text


def _assert_full_bad_key_history(preview, chart_values):
    historical = [row for row in chart_values if row["type"] == "Historical"]
    assert len(preview) == 209 and len(historical) == 209
    for pairs in (
        [(row["time"], row["value"]) for row in preview],
        [(row["time"], row["val"]) for row in historical],
    ):
        normalized = Counter((_norm_time(t), v) for t, v in pairs)
        null_labels = {t for t, v in normalized.elements() if v in (9001.0, 9002.0)}
        assert len(null_labels) == 1
        assert normalized == _expected_bad_key_pairs(null_labels.pop())


@pytest.mark.anyio
async def test_bad_key_history_beyond_200_rows_is_not_truncated_in_rest_and_mcp(con, monkeypatch):
    from fastmcp import Client

    from app.mcp_server import mcp

    _insert_bad_key_series(con, "p2a_bad_long")
    payload = {
        "session_id": SID,
        "dataset_name": "p2a_bad_long",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 2,
    }
    response = _rest_client(monkeypatch).post("/api/v1/tools/timeseries", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["statistics"]["calendar"]["unparseable_time_rows"] == 4
    _assert_full_bad_key_history(
        body["statistics"]["historical_preview"], body["chart_spec"]["data"]["values"]
    )

    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool("timeseries_forecast", payload)
    mcp_body = json.loads(result.content[0].text)
    assert mcp_body["status"] == "success"
    _assert_full_bad_key_history(
        mcp_body["forecast"]["historical_preview"], mcp_body["chart_spec"]["data"]["values"]
    )
    assert mcp_body["forecast"]["historical_preview"] == body["statistics"]["historical_preview"]


def test_time_column_named_ts_val_orders_by_time_key_not_value_alias(con):
    con.execute('CREATE OR REPLACE TABLE p2a_ts_val_name ("__ts_val" INTEGER, sales DOUBLE)')
    payload = ", ".join(f"({index}, {float(100 - index)})" for index in range(1, 13))
    con.execute(f"INSERT INTO p2a_ts_val_name VALUES {payload}")
    con.execute("INSERT INTO p2a_ts_val_name VALUES (NULL, 901), (NULL, 902)")
    result = run_timeseries_forecast(SID, "p2a_ts_val_name", "__ts_val", "sales", horizon=2)
    assert result["calendar"]["unparseable_time_rows"] == 2
    preview = [row["value"] for row in result["historical_preview"]]
    # Ordered by time key 1..12 (values 99 down to 88), NULL keys last. Ordering by the
    # value alias would start at 88.
    assert preview == [float(100 - index) for index in range(1, 13)] + [901.0, 902.0]


def test_mixed_iso_date_and_timestamp_keys_parse_and_gap_policy_error_returns_400(con, monkeypatch):
    rows = []
    for day in range(1, 13):
        if day == 5:
            continue
        key = "2024-01-10T00:00:00" if day == 10 else f"2024-01-{day:02d}"
        rows.append((key, 20.0 + day))
    _insert(con, "p2a_mixed_iso", rows)
    frame = pd.DataFrame({"day": [key for key, _ in rows], "val": [value for _, value in rows]})
    _vals, report = _calendar_spine(frame, "day")
    assert report.get("unparseable_time_rows", 0) == 0
    assert report["status"] == "ok" and report["step"] == "day" and report["missing_periods"] == 1
    response = _rest_client(monkeypatch).post("/api/v1/tools/timeseries", json={
        "session_id": SID,
        "dataset_name": "p2a_mixed_iso",
        "time_col": "day",
        "value_col": "sales",
        "horizon": 2,
        "gap_policy": "error",
    })
    assert response.status_code == 400, response.text
    assert "gap_policy=error" in response.json()["detail"]


def _gap_payload(table):
    return {
        "session_id": SID,
        "dataset_name": table,
        "time_col": "day",
        "value_col": "sales",
        "horizon": 2,
    }


def _assert_gap_error_400_and_zero_ok(con, monkeypatch, table, frame_rows):
    client = _rest_client(monkeypatch)
    response = client.post("/api/v1/tools/timeseries", json={**_gap_payload(table), "gap_policy": "error"})
    assert response.status_code == 400, response.text
    assert "gap_policy=error" in response.json()["detail"]
    response = client.post("/api/v1/tools/timeseries", json={**_gap_payload(table), "gap_policy": "zero"})
    assert response.status_code == 200, response.text
    calendar = response.json()["statistics"]["calendar"]
    assert calendar["status"] == "ok" and calendar["step"] == "day"
    assert calendar["missing_periods"] == 1


def test_mixed_naive_and_z_timestamps_gap_policy_error_returns_400(con, monkeypatch):
    rows = []
    for day in range(1, 13):
        if day == 5:
            continue
        key = "2024-01-10T00:00:00Z" if day == 10 else f"2024-01-{day:02d}"
        rows.append((key, 20.0 + day))
    _insert(con, "p2a_mixed_z", rows)
    frame = pd.DataFrame({"day": [k for k, _ in rows], "val": [v for _, v in rows]})
    _vals, report = _calendar_spine(frame, "day")
    assert report["status"] == "ok" and report["missing_periods"] == 1
    _assert_gap_error_400_and_zero_ok(con, monkeypatch, "p2a_mixed_z", rows)


def test_duplicate_iso_instants_do_not_bypass_gap_policy_error(con, monkeypatch):
    rows = []
    for day in range(1, 13):
        if day == 5:
            continue
        rows.append((f"2024-01-{day:02d}", 10.0))
        rows.append((f"2024-01-{day:02d}T00:00:00", 5.0))
    _insert(con, "p2a_dup_instants", rows)
    frame = pd.DataFrame({"day": [k for k, _ in rows], "val": [v for _, v in rows]})
    vals, report = _calendar_spine(frame, "day")
    assert report["status"] == "ok" and report["step"] == "day" and report["missing_periods"] == 1
    assert len(vals) == 12
    assert set(vals.tolist()) == {0.0, 15.0}
    _assert_gap_error_400_and_zero_ok(con, monkeypatch, "p2a_dup_instants", rows)


def test_distinct_subday_instants_stay_irregular():
    frame = pd.DataFrame({
        "day": ["2024-01-01T09:00:00", "2024-01-01T15:00:00", "2024-01-02T09:00:00", "2024-01-02T15:00:00"],
        "val": [1.0, 2.0, 3.0, 4.0],
    })
    _vals, report = _calendar_spine(frame, "day")
    assert report["status"] == "irregular"
