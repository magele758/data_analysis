from typing import Dict, Any, List, Optional, Tuple
import time

import numpy as np
import pandas as pd
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from statsmodels.tsa.arima.model import ARIMA
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_ident, safe_table_ref

_ORDER_MODES = {"fixed", "auto"}
_GAP_POLICIES = {"zero", "interpolate", "error"}
_FIXED_ORDER = (1, 1, 1)
_ORDER_BUDGET_S = 5.0
_FIT_MAXITER = 50
_ARIMA_GRID = tuple(
    (p, d, q)
    for p in (0, 1, 2)
    for d in (0, 1)
    for q in (0, 1, 2)
    if (p, d, q) != (0, 0, 0)
)


def _now() -> float:
    return time.monotonic()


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
    SELECT {safe_ident(time_col)} AS "__ts_time", SUM({val_ref}) AS "__ts_val", COUNT(*) AS "__ts_row_count"
    FROM {safe_table_ref(dataset_name)}
    WHERE {val_ref} IS NOT NULL
    GROUP BY 1
    ORDER BY 1 ASC
    """
    df = con.execute(sql).df()
    vals, raw_vals, calendar = _calendar_spine_full(df, time_col, gap_policy)
    sql_used = [sql]
    unparseable_rows = int(calendar.get("unparseable_time_rows", 0) or 0)
    if unparseable_rows > 0:
        # GROUP BY would merge NULL / identical invalid keys and shrink the series.
        raw_sql = (
            f'SELECT {safe_ident(time_col)} AS "__ts_time", {val_ref} AS "__ts_val" '
            f"FROM {safe_table_ref(dataset_name)} "
            f"WHERE {val_ref} IS NOT NULL ORDER BY 1 ASC NULLS LAST"
        )
        df = con.execute(raw_sql).df()
        vals = np.asarray(df["__ts_val"].values, dtype=float)
        raw_vals = vals
        sql_used.append(raw_sql)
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
        "budget_exhausted": False,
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
        if not _mle_converged(model):
            selection_notes.append(
                "ConvergenceWarning: Holt exponential smoothing optimizer reports converged=false."
            )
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

    holdout = _holdout_comparison(
        vals,
        model_type,
        calendar.get("seasonal_period"),
        order_mode=order,
        raw_vals=raw_vals,
        gap_policy=gap_policy,
    )
    if holdout.get("holdout_budget_exhausted"):
        selection_notes.append(
            "Holdout order search on the training window exhausted the time budget (budget_exhausted=true); see holdout.selection_notes for how many candidates were evaluated."
        )
    if order == "auto" and model_type.lower() == "arima":
        caveats = [
            "The published forecast is fit on the series passed to the model. ARIMA order was chosen by bounded AIC search on the full series. The holdout re-selects the order on its training window only, then compares with a naive baseline.",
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
    elif calendar.get("unparseable_time_rows"):
        caveats.append(
            f"{int(calendar['unparseable_time_rows'])} time key(s) are null or unparseable, so no regular calendar spine was built and every observation was kept as observed."
        )
    elif calendar.get("off_grid_points"):
        caveats.append(
            f"{calendar['off_grid_points']} observation(s) fall off the {calendar.get('step')} grid, so no spine was built and every observation was kept as observed. Gaps were not counted."
        )
    else:
        caveats.append("Time column is not a regular calendar. Gaps were not counted and no calendar spine was built.")
    for alert in _holdout_alerts(holdout.get("converged"), holdout.get("selection_notes") or []):
        if alert not in caveats:
            caveats.append(alert)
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
        "historical_preview": _historical_preview(
            df, time_col, limit=len(df) if unparseable_rows else 15
        ),
        "evidence": evidence(
            operator="timeseries_forecast",
            method=model_type,
            sql=sql_used,
            rows_scanned=rows_scanned,
            rows_used=int(len(vals)),
            duration_ms=clock.ms(),
            caveats=caveats,
        ),
    }


def _pick_col(df, *names: str):
    for name in names:
        if name in df.columns:
            return name
    return None


def _time_name(df, time_col: str) -> str:
    return _pick_col(df, "__ts_time", time_col) or df.columns[0]


def _val_name(df) -> str:
    return _pick_col(df, "__ts_val", "val") or df.columns[1]


def _historical_preview(df, time_col: str, limit: int = 15) -> List[Dict[str, Any]]:
    t_name, v_name = _time_name(df, time_col), _val_name(df)
    times, values = df[t_name], df[v_name]
    return [
        {"time": str(times.iloc[i]), "value": round(float(values.iloc[i]), 2)}
        for i in range(min(limit, len(df)))
    ]


def _parse_datetimes(series):
    """Parse to naive UTC datetime64 so mixed naive/Z/offset keys never raise or go NaT."""
    dtype = series.dtype
    if isinstance(dtype, pd.DatetimeTZDtype):
        return series.dt.tz_convert("UTC").dt.tz_localize(None)
    if pd.api.types.is_datetime64_any_dtype(dtype):
        return series
    try:
        parsed = pd.to_datetime(series, errors="coerce", format="mixed", utc=True)
    except (TypeError, ValueError):
        parsed = pd.to_datetime(series, errors="coerce", utc=True)
    if isinstance(parsed.dtype, pd.DatetimeTZDtype) or getattr(parsed.dt, "tz", None) is not None:
        parsed = parsed.dt.tz_convert("UTC").dt.tz_localize(None)
    return parsed


def _calendar_spine(df, time_col: str, gap_policy: str = "zero"):
    """Return model values and a calendar report."""
    vals, _raw, report = _calendar_spine_full(df, time_col, gap_policy)
    return vals, report


def _calendar_spine_full(df, time_col: str, gap_policy: str = "zero"):
    """Return ``(model_values, raw_spine, report)``.

    Numeric time keys stay as observed. Date-like keys are laid on a daily,
    weekly, or monthly spine. ``gap_policy`` decides how missing buckets are
    treated in ``model_values``. ``raw_spine`` keeps gaps as NaN so holdout
    scoring never sees values filled from the future. Observations that miss
    the grid are never dropped: the series stays as observed and the report is
    ``irregular``. A null or unparseable time key is the same kind of failure:
    ``unparseable_time_rows`` counts them, every original value is kept, and
    the report is ``irregular`` instead of a spine that silently dropped them.
    """
    if gap_policy not in _GAP_POLICIES:
        raise ValueError(
            f"gap_policy must be one of {sorted(_GAP_POLICIES)}, got {gap_policy!r}."
        )
    t_name, v_name = _time_name(df, time_col), _val_name(df)
    observed = np.asarray(df[v_name].values, dtype=float)
    report = {"status": "not_a_date", "missing_periods": None, "seasonal_period": None, "step": None}
    series = df[t_name]
    # Never mistake the time column itself for the row-count column.
    count_name = _pick_col(df, "__ts_row_count")
    if count_name is None and "row_count" in df.columns and "row_count" not in (t_name, v_name):
        count_name = "row_count"
    has_counts = count_name is not None

    def _bad_rows(mask) -> int:
        # Rows are counted from the raw table, not from GROUP BY buckets.
        if has_counts:
            return int(df.loc[mask, count_name].sum())
        return int(mask.sum())

    if pd.api.types.is_numeric_dtype(series):
        null_mask = series.isna()
        if bool(null_mask.any()):
            report["status"] = "irregular"
            report["unparseable_time_rows"] = _bad_rows(null_mask)
        return observed, observed, report
    parsed = _parse_datetimes(series)
    # Any null or unparseable time key blocks a regular spine. Dropping those
    # rows and then reporting status=ok would hide the original values.
    bad_mask = parsed.isna()
    unparseable_time_rows = _bad_rows(bad_mask) if bool(bad_mask.any()) else 0
    if unparseable_time_rows > 0:
        report["status"] = "irregular"
        report["unparseable_time_rows"] = unparseable_time_rows
        return observed, observed, report
    frame = pd.DataFrame({"t": parsed, "v": observed}).dropna(subset=["t"])
    # Merge identical instants (e.g. 2024-01-01 and 2024-01-01T00:00:00) before
    # measuring steps, or zero-second deltas hide gaps.
    frame = frame.groupby("t", as_index=False)["v"].sum().sort_values("t")
    if len(frame) < 3:
        return observed, observed, report
    deltas = frame["t"].diff().dt.total_seconds().dropna()
    if deltas.empty:
        return observed, observed, report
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
        return observed, observed, report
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
    off_grid = ~grouped.index.isin(full)
    if off_grid.any():
        report["status"] = "irregular"
        report["step"] = step
        report["off_grid_points"] = int(off_grid.sum())
        report["off_grid_examples"] = [str(key) for key in grouped.index[off_grid][:5]]
        return observed, observed, report
    missing = int(len(full) - len(grouped))
    if gap_policy == "error" and missing > 0:
        raise ValueError(
            f"Calendar has {missing} missing {step} periods; gap_policy=error refuses gap filling."
        )
    raw_spined = grouped.reindex(full)
    if gap_policy == "interpolate":
        spined = raw_spined.interpolate(method="linear")
    else:
        spined = raw_spined.fillna(0.0)
    report = {
        "status": "ok",
        "missing_periods": missing,
        "seasonal_period": period,
        "step": step,
        "spine_points": int(len(spined)),
        "gap_policy": gap_policy,
    }
    return (
        np.asarray(spined.values, dtype=float),
        np.asarray(raw_spined.values, dtype=float),
        report,
    )


def _candidate(
    order: Tuple[int, int, int],
    aic: Optional[float],
    converged: bool,
    fallback: bool = False,
) -> Dict[str, Any]:
    row = {
        "order": [int(order[0]), int(order[1]), int(order[2])],
        "aic": None if aic is None else float(aic),
        "converged": bool(converged),
    }
    if fallback:
        row["fallback"] = True
    return row


def _mle_converged(fitted) -> bool:
    """Read convergence from the fit result itself, never from global warning state."""
    mle = getattr(fitted, "mle_retvals", None)
    if mle is None:
        return True
    if hasattr(mle, "get"):
        flag = mle.get("converged")
        if flag is None:
            flag = mle.get("success")
        return True if flag is None else bool(flag)
    flag = getattr(mle, "converged", getattr(mle, "success", None))
    return True if flag is None else bool(flag)


def _fit_arima(series, order: Tuple[int, int, int]):
    """Fit one bounded ARIMA order.

    Convergence is read from the per-fit ``mle_retvals`` attribute, so
    concurrent fits in other threads cannot leak warnings into this result.
    """
    notes: List[str] = []
    try:
        fitted = ARIMA(np.asarray(series, dtype=float), order=tuple(order)).fit(
            method_kwargs={"maxiter": _FIT_MAXITER}
        )
    except Exception as exc:
        notes.append(f"{type(exc).__name__}: {exc}")
        return None, None, False, notes
    converged = _mle_converged(fitted)
    if not converged:
        notes.append(
            f"ConvergenceWarning: mle_retvals reports converged=false (maxiter={_FIT_MAXITER})"
        )
    aic_value: Optional[float]
    try:
        aic_value = float(fitted.aic)
    except (TypeError, ValueError):
        aic_value = None
    if aic_value is None or not np.isfinite(aic_value):
        return fitted, None, False, notes
    return fitted, aic_value, converged, notes


def _select_arima_order(
    series,
    mode: str,
    budget_s: float = _ORDER_BUDGET_S,
    notes_out: Optional[List[str]] = None,
):
    """Pick an ARIMA order. ``notes_out`` receives every note in place, so the
    caller still has them when the search raises ValueError."""
    notes: List[str] = notes_out if notes_out is not None else []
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
            "budget_exhausted": False,
        }
        notes.append(
            "Order selection mode=fixed considered 1 candidate and selected [1, 1, 1]."
        )
        return fitted, selection, notes

    fitted_by_order = {}
    candidates: List[Dict[str, Any]] = []
    deadline = _now() + budget_s
    budget_exhausted = False

    total = len(_ARIMA_GRID)
    remaining_after_budget = 0

    def _mark_budget(spec: Tuple[int, int, int], when: str, remaining: int) -> None:
        nonlocal budget_exhausted, remaining_after_budget
        budget_exhausted = True
        remaining_after_budget = remaining
        if remaining > 0:
            notes.append(
                f"budget_exhausted=true {when} order {list(spec)}; "
                f"stopped exploring the remaining {remaining} of {total} candidates."
            )
        else:
            notes.append(
                f"budget_exhausted=true {when} order {list(spec)}; all {total} candidates were "
                f"evaluated, only the final candidate's fit ran past the {budget_s:.0f}s budget."
            )

    for idx, spec in enumerate(_ARIMA_GRID):
        if _now() >= deadline:
            _mark_budget(spec, "before fitting", total - idx)
            break
        fitted, aic, converged, fit_notes = _fit_arima(series, spec)
        fitted_by_order[spec] = fitted
        candidates.append(_candidate(spec, aic, converged))
        notes.extend(_convergence_notes(spec, fit_notes))
        # After every candidate, including the last. A fit that starts inside
        # the 5s budget and finishes past the deadline still sets the flag.
        if _now() >= deadline:
            _mark_budget(spec, "after fitting", total - (idx + 1))
            break
    finite_converged = [row for row in candidates if row["converged"] and row["aic"] is not None]
    finite_any = [row for row in candidates if row["aic"] is not None]
    if finite_converged:
        chosen = min(finite_converged, key=lambda row: (row["aic"], row["order"]))
        fitted = fitted_by_order[tuple(chosen["order"])]
    elif finite_any:
        chosen = min(finite_any, key=lambda row: (row["aic"], row["order"]))
        fitted = fitted_by_order[tuple(chosen["order"])]
        notes.append(
            "No ARIMA candidate both converged and had a finite AIC; selected the lowest finite AIC anyway."
        )
    else:
        # One bounded fallback fit. It is recorded in candidates so that
        # selected_order always matches a candidate row.
        fitted = fitted_by_order.get(_FIXED_ORDER)
        existing = next(
            (row for row in candidates if tuple(row["order"]) == _FIXED_ORDER), None
        )
        if existing is not None:
            if fitted is None:
                raise ValueError(
                    "Every ARIMA candidate failed to fit, including the (1, 1, 1) fallback."
                )
            existing["fallback"] = True
            if budget_exhausted:
                existing["budget_exhausted"] = True
            chosen = existing
        else:
            # One bounded fit only. Never resume the grid after the deadline.
            fitted, aic, converged, fit_notes = _fit_arima(series, _FIXED_ORDER)
            notes.extend(_convergence_notes(_FIXED_ORDER, fit_notes))
            if fitted is None:
                raise ValueError(
                    "ARIMA order search found no usable candidate and the bounded (1, 1, 1) fallback failed: "
                    + "; ".join(fit_notes)
                )
            chosen = _candidate(_FIXED_ORDER, aic, converged, fallback=True)
            if budget_exhausted:
                chosen["budget_exhausted"] = True
            candidates.append(chosen)
        reason = (
            "the time budget was exhausted and no evaluated candidate was usable"
            if budget_exhausted and remaining_after_budget > 0
            else "no candidate produced a finite AIC"
        )
        notes.append(
            "Fell back to fixed order (1, 1, 1) because "
            f"{reason}; budget_exhausted={str(bool(budget_exhausted)).lower()}; "
            "the fallback is recorded in candidates."
        )
    if budget_exhausted:
        if remaining_after_budget > 0:
            lead = (
                f"Search is constrained by a {budget_s:.0f}s budget; after the deadline it stopped "
                f"exploring the remaining {remaining_after_budget} candidates"
            )
        else:
            lead = (
                f"Search is constrained by a {budget_s:.0f}s budget; all {total} candidates were "
                "evaluated and only the final candidate's fit ran past the deadline"
            )
        if chosen.get("fallback"):
            notes.append(
                f"{lead}. No valid order had been evaluated, so it fell back "
                "to fixed order (1, 1, 1) (budget_exhausted=true)."
            )
        else:
            notes.append(
                f"{lead}. It selected the best valid order already evaluated "
                f"{chosen['order']} (budget_exhausted=true)."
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
        "budget_exhausted": bool(budget_exhausted),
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


def _holdout_alerts(converged: Optional[bool], selection_notes: List[str]) -> List[str]:
    """Warnings that must land in both holdout.caveat and evidence.caveats."""
    alerts: List[str] = []
    if converged is False:
        alerts.append(
            "ConvergenceWarning: holdout fit reports mle_retvals converged=false."
        )
    for note in selection_notes:
        lowered = note.lower()
        if "converg" in lowered or "budget" in lowered or "exhausted" in lowered:
            if note not in alerts:
                alerts.append(note)
    return alerts


def _holdout_comparison(
    vals,
    model_type: str,
    seasonal_period: Optional[int],
    selected_order: Tuple[int, int, int] = _FIXED_ORDER,
    order_mode: str = "fixed",
    raw_vals=None,
    gap_policy: str = "zero",
) -> Dict[str, Any]:
    """Score the model on a trailing holdout against last-value and seasonal naive forecasts.

    The split happens on the raw spine (gaps as NaN) before any gap filling, and
    ``order_mode='auto'`` re-selects the ARIMA order on the training window
    only. Nothing from the holdout reaches training. ``converged`` is read from
    the holdout fit's own ``mle_retvals``. Training-window selection notes are
    returned, and non-convergence or budget warnings are copied into ``caveat``.
    """
    vals = np.asarray(vals, dtype=float)
    raw = vals if raw_vals is None else np.asarray(raw_vals, dtype=float)
    hold = max(1, len(raw) // 5)
    if len(raw) - hold < 10:
        return {"status": "skipped", "reason": "Not enough history to hold out and refit."}
    raw_train, raw_test = raw[:-hold], raw[-hold:]
    if gap_policy == "interpolate":
        train = np.asarray(
            pd.Series(raw_train).interpolate(method="linear").ffill().bfill().values,
            dtype=float,
        )
        observed = ~np.isnan(raw_test)
    else:
        train = np.nan_to_num(raw_train, nan=0.0)
        observed = np.ones(hold, dtype=bool)
    test = np.nan_to_num(raw_test, nan=0.0)
    naive = np.repeat(train[-1], hold)
    holdout_order: Optional[List[int]] = None
    holdout_budget_exhausted = False
    holdout_converged: Optional[bool] = None
    selection_notes: List[str] = []

    def _failed(reason: str, converged: Optional[bool] = False) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": "failed",
            "reason": reason,
            "converged": converged,
            "holdout_budget_exhausted": holdout_budget_exhausted,
            "selection_notes": list(selection_notes),
        }
        alerts = _holdout_alerts(converged, selection_notes)
        if alerts:
            out["caveat"] = " ".join(alerts)
        return out

    try:
        if model_type.lower() == "arima":
            if order_mode == "auto":
                fitted, selection, _ = _select_arima_order(
                    train, "auto", notes_out=selection_notes
                )
                holdout_order = selection["selected_order"]
                holdout_budget_exhausted = bool(selection.get("budget_exhausted"))
                holdout_converged = _mle_converged(fitted)
            else:
                fitted, _aic, _, fit_notes = _fit_arima(train, tuple(selected_order))
                holdout_order = [int(part) for part in selected_order]
                selection_notes = _convergence_notes(tuple(selected_order), fit_notes)
                if fitted is None:
                    return _failed("; ".join(fit_notes))
                holdout_converged = bool(_mle_converged(fitted))
            pred = np.asarray(fitted.forecast(hold), dtype=float)
        else:
            fitted = ExponentialSmoothing(train, trend="add").fit()
            holdout_converged = _mle_converged(fitted)
            if holdout_converged is False:
                selection_notes.append(
                    "ConvergenceWarning: holdout Holt exponential smoothing reports mle_retvals converged=false."
                )
            pred = np.asarray(fitted.forecast(hold), dtype=float)
    except Exception as exc:
        holdout_budget_exhausted = holdout_budget_exhausted or any(
            "budget_exhausted=true" in note for note in selection_notes
        )
        # Keep a convergence verdict already read from a fit; a later forecast()
        # error must not turn a converged fit into converged=false.
        return _failed(
            str(exc),
            holdout_converged if holdout_converged is not None else False,
        )
    seasonal = None
    if seasonal_period and 1 < seasonal_period <= len(train):
        seasonal = np.array([
            train[len(train) - seasonal_period + (i % seasonal_period)]
            for i in range(hold)
        ], dtype=float)
    n_observed = int(observed.sum())
    test_o = test[observed]
    model_mape = _mape(test_o, pred[observed])
    naive_mape = _mape(test_o, naive[observed])
    seasonal_mape = None if seasonal is None else _mape(test_o, seasonal[observed])
    beats_seasonal = None
    if seasonal is not None and model_mape is not None and seasonal_mape is not None:
        beats_seasonal = bool(model_mape < seasonal_mape)
    caveat = (
        "The returned forecast is fit on the full series. MAPE is from a trailing holdout "
        "scored out of sample: the training window never sees holdout values."
    )
    if order_mode == "auto" and model_type.lower() == "arima":
        caveat += f" The holdout order {holdout_order} was re-selected on the training window only."
    if n_observed == 0:
        beats_naive = None
        caveat += " The holdout has no observed values, so MAPE is undefined."
    elif model_mape is None or naive_mape is None:
        beats_naive = None
        caveat += " Holdout actual values are all zero, so MAPE is undefined."
    else:
        beats_naive = bool(model_mape < naive_mape)
        if model_mape >= naive_mape:
            caveat += " The model does not beat the last-value naive forecast on this holdout."
    if n_observed < hold and n_observed > 0:
        caveat += f" MAPE uses only the {n_observed} of {hold} holdout points that were observed."
    if beats_seasonal is False:
        caveat += " The model does not beat the seasonal naive forecast on this holdout."
    for alert in _holdout_alerts(holdout_converged, selection_notes):
        caveat += " " + alert
    return {
        "status": "ok",
        "holdout_points": int(hold),
        "holdout_observed_points": n_observed,
        "holdout_selected_order": holdout_order,
        "holdout_budget_exhausted": holdout_budget_exhausted,
        "converged": holdout_converged,
        "selection_notes": list(selection_notes),
        "model_mape": _round_mape(model_mape),
        "naive_mape": _round_mape(naive_mape),
        "seasonal_naive_mape": _round_mape(seasonal_mape),
        "seasonal_period": seasonal_period,
        "beats_naive": beats_naive,
        "beats_seasonal_naive": beats_seasonal,
        "caveat": caveat,
    }
