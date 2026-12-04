from typing import Dict, Any, List, Optional, Tuple
import time
import warnings

import numpy as np
import pandas as pd
from statsmodels.tools.sm_exceptions import ConvergenceWarning
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from statsmodels.tsa.arima.model import ARIMA
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_ident, safe_table_ref

_ORDER_MODES = {"fixed", "auto"}
_GAP_POLICIES = {"zero", "interpolate", "error"}
_FIXED_ORDER = (1, 1, 1)
_ORDER_BUDGET_S = 5.0
_ARIMA_GRID = tuple(
    (p, d, q)
    for p in (0, 1, 2)
    for d in (0, 1)
    for q in (0, 1, 2)
    if (p, d, q) != (0, 0, 0)
)


def run_timeseries_forecast(
    session_id: str,
    dataset_name: str,
    time_col: str,
    value_col: str,
    horizon: int = 12,
    model_type: str = "arima",
    order: str = "fixed",
    gap_policy: str = "zero",
) -> Dict[str, Any]:
    if order not in _ORDER_MODES:
        raise ValueError(f"order must be one of {sorted(_ORDER_MODES)}, got {order!r}.")
    if gap_policy not in _GAP_POLICIES:
        raise ValueError(
            f"gap_policy must be one of {sorted(_GAP_POLICIES)}, got {gap_policy!r}."
        )
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()

    clock = Stopwatch()
    val_ref = safe_ident(value_col)
    sql = f"""
    SELECT {safe_ident(time_col)}, SUM({val_ref}) AS val
    FROM {safe_table_ref(dataset_name)}
    WHERE {val_ref} IS NOT NULL
    GROUP BY 1
    ORDER BY 1 ASC
    """
    df = con.execute(sql).df()
    vals, calendar = _calendar_spine(df, time_col, gap_policy)
    rows_scanned = int(con.execute(f"SELECT COUNT(*) FROM {safe_table_ref(dataset_name)}").fetchone()[0])

    if len(vals) < 10:
        raise ValueError("At least 10 historical time-points required for forecasting")

    forecast_items = []
    selected_order: Optional[List[int]] = None
    order_selection: Dict[str, Any] = {
        "mode": order,
        "selected_order": None,
        "selected_aic": None,
        "candidates": [],
    }
    selection_notes: List[str] = []
    if model_type.lower() == "arima":
        fitted, order_selection, selection_notes = _select_arima_order(vals, order)
        selected_order = order_selection["selected_order"]
        forecast_res = fitted.get_forecast(steps=horizon)
        predicted_mean = forecast_res.predicted_mean
        conf_int = forecast_res.conf_int(alpha=0.05)

        for h in range(horizon):
            forecast_items.append({
                "step": h + 1,
                "predicted_value": round(float(predicted_mean[h]), 2),
                "ci_95_lower": round(float(conf_int[h, 0]), 2),
                "ci_95_upper": round(float(conf_int[h, 1]), 2)
            })
    else:
        model = ExponentialSmoothing(vals, trend="add").fit()
        preds = model.forecast(horizon)
        std_err = np.std(model.resid)
        for h in range(horizon):
            forecast_items.append({
                "step": h + 1,
                "predicted_value": round(float(preds[h]), 2),
                "ci_95_lower": round(float(preds[h] - 1.96 * std_err), 2),
                "ci_95_upper": round(float(preds[h] + 1.96 * std_err), 2)
            })
        if order == "auto":
            selection_notes.append(
                "order=auto applies only to ARIMA; this model ignores order selection."
            )

    holdout_order = tuple(selected_order) if selected_order else _FIXED_ORDER
    holdout = _holdout_comparison(
        vals, model_type, calendar.get("seasonal_period"), selected_order=holdout_order
    )
    if order == "auto" and model_type.lower() == "arima":
        caveats = [
            "The published forecast is fit on the series passed to the model. ARIMA order was chosen by bounded AIC search, compared with a naive baseline on a trailing holdout.",
        ]
    else:
        caveats = [
            "The published forecast is fit on the series passed to the model. ARIMA order (1,1,1) is one model, compared with a naive baseline on a trailing holdout.",
        ]
    caveats.extend(selection_notes)
    if calendar.get("status") == "ok":
        missing = calendar.get("missing_periods")
        step = calendar.get("step")
        if gap_policy == "interpolate":
            caveats.append(
                f"Missing periods use linear interpolation rather than zero fill: {missing} missing {step}."
            )
        elif gap_policy == "zero":
            caveats.append(
                f"Calendar gaps filled with 0 before fitting: {missing} missing {step}."
            )
        else:
            caveats.append(
                f"Calendar has no missing {step} periods; gap_policy=error did not fill gaps."
            )
    else:
        caveats.append("Time column is not a regular calendar. Gaps were not counted and no calendar spine was built.")
    if holdout.get("beats_naive") is False:
        caveats.append("ARIMA does not beat the last-value naive forecast on this holdout.")
    if holdout.get("beats_seasonal_naive") is False:
        caveats.append("ARIMA does not beat the seasonal naive forecast on this holdout.")
    return {
        "time_col": time_col,
        "value_col": value_col,
        "model": model_type,
        "horizon_steps": horizon,
        "selected_order": selected_order,
        "order_selection": order_selection,
        "forecasts": forecast_items,
        "holdout": holdout,
        "calendar": calendar,
        "historical_preview": [{"time": str(df[time_col].iloc[i]), "value": round(float(df['val'].iloc[i]), 2)} for i in range(min(15, len(df)))],
        "evidence": evidence(
            operator="timeseries_forecast",
            method=model_type,
            sql=[sql],
            rows_scanned=rows_scanned,
            rows_used=int(len(vals)),
            duration_ms=clock.ms(),
            caveats=caveats,
        ),
    }


def _calendar_spine(df, time_col: str, gap_policy: str = "zero"):
    """Return model values and a calendar report.

    Numeric time keys stay as observed. Date-like keys are laid on a daily,
    weekly, or monthly spine. ``gap_policy`` decides how missing buckets are
    treated. ``zero`` keeps the historical fill-with-zero behavior.
    """
    if gap_policy not in _GAP_POLICIES:
        raise ValueError(
            f"gap_policy must be one of {sorted(_GAP_POLICIES)}, got {gap_policy!r}."
        )
    observed = np.asarray(df["val"].values, dtype=float)
    report = {"status": "not_a_date", "missing_periods": None, "seasonal_period": None, "step": None}
    series = df[time_col]
    if pd.api.types.is_numeric_dtype(series):
        return observed, report
    parsed = pd.to_datetime(series, errors="coerce")
    if parsed.isna().mean() > 0.2:
        return observed, report
    frame = pd.DataFrame({"t": parsed, "v": observed}).dropna(subset=["t"])
    if len(frame) < 3:
        return observed, report
    deltas = frame["t"].sort_values().diff().dt.total_seconds().dropna()
    if deltas.empty:
        return observed, report
    med = float(deltas.median())
    day = 86400.0
    if 0.8 * day <= med <= 1.5 * day:
        step, period = "day", 7
    elif 6.0 * day <= med <= 8.0 * day:
        step, period = "week", 52
    elif 27 * day <= med <= 32 * day:
        step, period = "month", 12
    else:
        report["status"] = "irregular"
        report["median_step_seconds"] = round(med, 1)
        return observed, report
    if step == "month":
        frame["key"] = frame["t"].dt.to_period("M")
        full = pd.period_range(frame["key"].min(), frame["key"].max(), freq="M")
    elif step == "week":
        # 7D from the first observed weekday, not a Monday/Sunday week anchor.
        frame["key"] = frame["t"].dt.normalize()
        full = pd.date_range(frame["key"].min(), frame["key"].max(), freq="7D")
    else:
        frame["key"] = frame["t"].dt.normalize()
        full = pd.date_range(frame["key"].min(), frame["key"].max(), freq="D")
    grouped = frame.groupby("key")["v"].sum()
    missing = int(len(full) - frame["key"].nunique())
    if gap_policy == "error" and missing > 0:
        raise ValueError(
            f"Calendar has {missing} missing {step} periods; gap_policy=error refuses gap filling."
        )
    if gap_policy == "interpolate":
        spined = grouped.reindex(full).interpolate(method="linear")
    else:
        spined = grouped.reindex(full, fill_value=0.0)
    report = {
        "status": "ok",
        "missing_periods": missing,
        "seasonal_period": period,
        "step": step,
        "spine_points": int(len(spined)),
        "gap_policy": gap_policy,
    }
    return np.asarray(spined.values, dtype=float), report


def _candidate(order: Tuple[int, int, int], aic: Optional[float], converged: bool) -> Dict[str, Any]:
    return {
        "order": [int(order[0]), int(order[1]), int(order[2])],
        "aic": None if aic is None else float(aic),
        "converged": bool(converged),
    }


def _fit_arima(series, order: Tuple[int, int, int]):
    """Fit one ARIMA order. Convergence warnings are returned, not dropped."""
    notes: List[str] = []
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ConvergenceWarning)
        warnings.simplefilter("always", UserWarning)
        try:
            fitted = ARIMA(np.asarray(series, dtype=float), order=tuple(order)).fit()
        except Exception as exc:
            notes.append(f"{type(exc).__name__}: {exc}")
            return None, None, False, notes
        for item in caught:
            name = getattr(item.category, "__name__", "Warning")
            notes.append(f"{name}: {item.message}")
    converged = True
    for note in notes:
        lowered = note.lower()
        if "convergencewarning" in lowered or "converg" in lowered:
            converged = False
    mle = getattr(fitted, "mle_retvals", None)
    if isinstance(mle, dict) and mle.get("converged") is False:
        converged = False
        notes.append("ConvergenceWarning: mle_retvals reports converged=false")
    aic_value: Optional[float]
    try:
        aic_value = float(fitted.aic)
    except (TypeError, ValueError):
        aic_value = None
    if aic_value is None or not np.isfinite(aic_value):
        return fitted, None, False, notes
    return fitted, aic_value, converged, notes


def _select_arima_order(series, mode: str):
    notes: List[str] = []
    if mode == "fixed":
        fitted, aic, converged, fit_notes = _fit_arima(series, _FIXED_ORDER)
        notes.extend(_convergence_notes(_FIXED_ORDER, fit_notes))
        if fitted is None:
            raise ValueError(
                "ARIMA order (1, 1, 1) failed to fit: " + "; ".join(fit_notes)
            )
        chosen = _candidate(_FIXED_ORDER, aic, converged)
        selection = {
            "mode": "fixed",
            "selected_order": chosen["order"],
            "selected_aic": chosen["aic"],
            "candidates": [chosen],
        }
        notes.append(
            "Order selection mode=fixed considered 1 candidate and selected [1, 1, 1]."
        )
        return fitted, selection, notes

    fitted_by_order = {}
    candidates: List[Dict[str, Any]] = []
    started = time.perf_counter()
    truncated = False
    for spec in _ARIMA_GRID:
        if candidates and (time.perf_counter() - started) >= _ORDER_BUDGET_S:
            truncated = True
            break
        fitted, aic, converged, fit_notes = _fit_arima(series, spec)
        fitted_by_order[spec] = fitted
        candidates.append(_candidate(spec, aic, converged))
        notes.extend(_convergence_notes(spec, fit_notes))
    finite_converged = [row for row in candidates if row["converged"] and row["aic"] is not None]
    finite_any = [row for row in candidates if row["aic"] is not None]
    if finite_converged:
        chosen = min(finite_converged, key=lambda row: (row["aic"], row["order"]))
    elif finite_any:
        chosen = min(finite_any, key=lambda row: (row["aic"], row["order"]))
        notes.append(
            "No ARIMA candidate both converged and had a finite AIC; selected the lowest finite AIC anyway."
        )
    else:
        chosen = _candidate(_FIXED_ORDER, None, False)
        notes.append(
            "Every ARIMA candidate failed to produce a finite AIC; falling back to order [1, 1, 1]."
        )
    selected = tuple(chosen["order"])
    fitted = fitted_by_order.get(selected)
    if fitted is None:
        fitted, aic, converged, fit_notes = _fit_arima(series, selected)
        notes.extend(_convergence_notes(selected, fit_notes))
        if fitted is None:
            raise ValueError(
                f"ARIMA order {list(selected)} failed to fit: " + "; ".join(fit_notes)
            )
        chosen = _candidate(selected, aic, converged)
    if truncated:
        notes.append(
            f"ARIMA order search stopped after {len(candidates)} of {len(_ARIMA_GRID)} candidates because the {_ORDER_BUDGET_S:.1f}s budget was exhausted."
        )
    failed = sum(1 for row in candidates if not row["converged"])
    if failed:
        notes.append(
            f"ConvergenceWarning or fit failure was recorded for {failed} of {len(candidates)} ARIMA candidates."
        )
    notes.append(
        f"Order selection mode=auto considered {len(candidates)} candidates and selected {chosen['order']}."
    )
    selection = {
        "mode": "auto",
        "selected_order": chosen["order"],
        "selected_aic": chosen["aic"],
        "candidates": candidates,
    }
    return fitted, selection, notes


def _convergence_notes(order: Tuple[int, int, int], fit_notes: List[str]) -> List[str]:
    kept = []
    for note in fit_notes:
        lowered = note.lower()
        if "convergencewarning" in lowered or "converg" in lowered:
            kept.append(f"Order {list(order)}: {note}")
    return kept


def _mape(actual, predicted) -> Optional[float]:
    errs = []
    for a, p in zip(actual, predicted):
        if a == 0:
            continue
        errs.append(abs((a - p) / a))
    if not errs:
        return None
    return float(np.mean(errs))


def _round_mape(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 4)


def _holdout_comparison(
    vals,
    model_type: str,
    seasonal_period: Optional[int],
    selected_order: Tuple[int, int, int] = _FIXED_ORDER,
) -> Dict[str, Any]:
    """Score the model on a trailing holdout against last-value and seasonal naive forecasts."""
    hold = max(1, len(vals) // 5)
    if len(vals) - hold < 10:
        return {"status": "skipped", "reason": "Not enough history to hold out and refit."}
    train, test = vals[:-hold], vals[-hold:]
    naive = np.repeat(train[-1], hold)
    try:
        if model_type.lower() == "arima":
            fitted, _aic, _converged, fit_notes = _fit_arima(train, tuple(selected_order))
            if fitted is None:
                return {"status": "failed", "reason": "; ".join(fit_notes)}
            pred = np.asarray(fitted.forecast(hold), dtype=float)
        else:
            fitted = ExponentialSmoothing(train, trend="add").fit()
            pred = np.asarray(fitted.forecast(hold), dtype=float)
    except Exception as exc:
        return {"status": "failed", "reason": str(exc)}
    model_mape = _mape(test, pred)
    naive_mape = _mape(test, naive)
    seasonal_mape = None
    beats_seasonal = None
    if seasonal_period and 1 < seasonal_period <= len(train):
        seasonal = np.array([
            train[len(train) - seasonal_period + (i % seasonal_period)]
            for i in range(hold)
        ], dtype=float)
        seasonal_mape = _mape(test, seasonal)
        if model_mape is None or seasonal_mape is None:
            beats_seasonal = None
        else:
            beats_seasonal = bool(model_mape < seasonal_mape)
    caveat = "The returned forecast is fit on the full series. MAPE is from a trailing holdout."
    if model_mape is None or naive_mape is None:
        beats_naive = None
        caveat += " Holdout actual values are all zero, so MAPE is undefined."
    else:
        beats_naive = bool(model_mape < naive_mape)
        if model_mape >= naive_mape:
            caveat += " The model does not beat the last-value naive forecast on this holdout."
    if beats_seasonal is False:
        caveat += " The model does not beat the seasonal naive forecast on this holdout."
    return {
        "status": "ok",
        "holdout_points": int(hold),
        "model_mape": _round_mape(model_mape),
        "naive_mape": _round_mape(naive_mape),
        "seasonal_naive_mape": _round_mape(seasonal_mape),
        "seasonal_period": seasonal_period,
        "beats_naive": beats_naive,
        "beats_seasonal_naive": beats_seasonal,
        "caveat": caveat,
    }
