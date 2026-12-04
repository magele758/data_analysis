import math
from typing import Dict, Any, List, Optional
import numpy as np
from sklearn.ensemble import IsolationForest
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_columns, safe_ident, safe_table_ref


def _safe_median(arr) -> float:
    """Median that never adds two large values (avoids float64 overflow to inf)."""
    a = np.sort(np.asarray(arr, dtype=float))
    n = a.size
    if n % 2:
        return float(a[n // 2])
    return float(a[n // 2 - 1] * 0.5 + a[n // 2] * 0.5)


def _unscale(value: float, scale: float) -> Optional[float]:
    with np.errstate(all="ignore"):
        out = float(value) * scale
    return out if np.isfinite(out) else None


def _json_num(value, digits: int) -> Optional[float]:
    if value is None:
        return None
    number = float(value)
    if not np.isfinite(number):
        return None
    if number != 0.0 and abs(number) < 10 ** (-digits):
        return number  # keep full float precision; round() would erase real tiny magnitudes
    return round(number, digits)


def detect_outliers(
    session_id: str,
    dataset_name: str,
    metric: str,
    dimension_cols: Optional[List[str]] = None,
    method: str = "z_score",
    threshold: float = 3.0,
    top_k: int = 10
) -> Dict[str, Any]:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()

    clock = Stopwatch()
    metric_col = safe_ident(metric)
    table_ref = safe_table_ref(dataset_name)
    dim_clause = safe_columns(dimension_cols) if dimension_cols else ""
    select_clause = ", ".join(filter(None, [dim_clause, metric_col]))
    sql = f'SELECT {select_clause} FROM {table_ref} WHERE {metric_col} IS NOT NULL'
    rows_scanned = int(con.execute(f"SELECT COUNT(*) FROM {table_ref}").fetchone()[0])
    df = con.execute(sql).df()
    rows_used = int(len(df))

    vals = df[metric].to_numpy(dtype=float, copy=True) if rows_used else np.array([], dtype=float)
    finite_idx = np.flatnonzero(np.isfinite(vals))
    finite_vals = vals[finite_idx]
    non_finite_dropped = int(rows_used - int(finite_vals.size))
    method_l = method.lower()
    extra: Dict[str, Any] = {}
    extra_caveats: List[str] = []
    outlier_rows: List[Dict[str, Any]] = []
    mean_v: Optional[float] = None
    std_v: Optional[float] = None
    population_count = 0
    if non_finite_dropped:
        extra_caveats.append(
            f"Dropped {non_finite_dropped} non-finite values (NaN/Inf) before {method} and baseline statistics; non_finite_dropped={non_finite_dropped}."
        )

    def _item(pos: int, **fields) -> Dict[str, Any]:
        item = {"value": float(finite_vals[pos]), **fields}
        if dimension_cols:
            row = df.iloc[int(finite_idx[pos])]
            item["dimensions"] = {d: str(row[d]) for d in dimension_cols}
        return item

    if method_l not in {"z_score", "iqr", "isolation_forest", "mad"}:
        pass
    elif finite_vals.size == 0:
        reason = "no non-null rows" if rows_used == 0 else "no finite values"
        extra_caveats.append(
            f"{method} outlier detection is not evaluable: {reason}; 不可评估, outlier_count=0 does not mean the column is clean."
        )
        extra = {"evaluable": False}
        if method_l == "mad":
            extra.update({"baseline_median": None, "baseline_mad": None})
    else:
        max_abs = float(np.max(np.abs(finite_vals)))
        with np.errstate(all="ignore"):
            if max_abs > 1e100 or 0.0 < max_abs < 1e-100:
                # Exact canonical power of two: division only shifts the exponent (no mantissa
                # rounding), so distinct values stay distinct and |s_vals| < 2 (overflow-safe).
                scale = math.ldexp(1.0, max(math.frexp(max_abs)[1] - 1, -1022))
                s_vals = finite_vals / scale
            else:
                scale = 1.0  # ordinary magnitudes: untouched, identical to unscaled arithmetic
                s_vals = finite_vals
            s_mean = float(np.mean(s_vals))
            s_std = float(np.std(s_vals))
            mean_v = _unscale(s_mean, scale)
            std_v = _unscale(s_std, scale)

            if method_l == "z_score":
                z = (s_vals - s_mean) / (s_std if s_std > 0 else 1.0)
                abs_z = np.abs(z)
                hit = np.flatnonzero(abs_z >= threshold)
                order = hit[np.argsort(-abs_z[hit], kind="mergesort")]
                population_count = int(hit.size)
                for pos in order[:top_k]:
                    dev = float(finite_vals[pos]) - mean_v if mean_v is not None else None
                    outlier_rows.append(_item(
                        int(pos),
                        z_score=_json_num(z[pos], 2),
                        deviation_from_mean=_json_num(dev, 2),
                    ))

            elif method_l == "iqr":
                q25, q75 = np.percentile(s_vals, 25), np.percentile(s_vals, 75)
                iqr = q75 - q25
                lo_s, hi_s = q25 - 1.5 * iqr, q75 + 1.5 * iqr
                lower_bound, upper_bound = _unscale(lo_s, scale), _unscale(hi_s, scale)
                hit = np.flatnonzero((s_vals < lo_s) | (s_vals > hi_s))
                population_count = int(hit.size)
                for pos in hit[:top_k]:
                    outlier_rows.append(_item(
                        int(pos), lower_bound=_json_num(lower_bound, 2), upper_bound=_json_num(upper_bound, 2),
                    ))

            elif method_l == "isolation_forest":
                # scikit-learn casts to float32 (max ~3.4e38): rescale by an exact power of two.
                if_max = float(np.max(np.abs(finite_vals)))
                if if_max > 1e30 or 0.0 < if_max < 1e-30:
                    if_scale = math.ldexp(1.0, max(math.frexp(if_max)[1] - 1, -1022))
                    if_vals = finite_vals / if_scale
                else:
                    if_vals = finite_vals
                iso = IsolationForest(contamination=0.01, random_state=42)
                preds = iso.fit_predict(if_vals.reshape(-1, 1))
                hit = np.flatnonzero(preds == -1)
                population_count = int(hit.size)
                for pos in hit[:top_k]:
                    outlier_rows.append(_item(int(pos), anomaly_score="High"))

            else:  # mad
                # Modified z-score (Iglewicz-Hoaglin): 0.6745 * (x - median) / MAD. For |median| <= 1e150
                # the plain difference neither overflows nor underflows (exact down to 5e-324). Beyond
                # that, quarter differences x/4 - med/4 stay below DBL_MAX/2.
                med = _safe_median(finite_vals)
                if abs(med) <= 1e150:
                    diff = finite_vals - med
                    mad_val = float(_safe_median(np.abs(diff)))
                    is_zero = mad_val == 0.0
                    mad_ok = np.isfinite(mad_val)
                    scale_back = 1.0
                    mad_div = mad_val
                else:
                    diff = finite_vals * 0.25 - med * 0.25
                    q_mad = float(_safe_median(np.abs(diff)))
                    is_zero = q_mad == 0.0
                    mad_ok = np.isfinite(q_mad)
                    scale_back = 4.0
                    mad_div = q_mad
                    mad_val = _unscale(q_mad, 4.0)
                if is_zero or not mad_ok:
                    extra_caveats.append(
                        "MAD outlier detection is not evaluable: MAD=0 (constant column or >=50% identical values); 不可评估, outlier_count=0 does not mean the column is clean. Try method='iqr' or 'z_score'."
                    )
                    std_v = None
                    extra = {"evaluable": False, "baseline_median": _json_num(med, 6), "baseline_mad": 0.0}
                else:
                    abs_diff = np.abs(diff)
                    mod_z = 0.6744897501960817 * diff / mad_div  # may be +-inf on extreme ranges; only compared
                    abs_z = np.abs(mod_z)
                    hit = np.flatnonzero(abs_z >= threshold)
                    order = hit[np.argsort(-abs_diff[hit], kind="mergesort")]
                    population_count = int(hit.size)
                    for pos in order[:top_k]:
                        dev = _unscale(diff[pos], scale_back)
                        outlier_rows.append(_item(
                            int(pos),
                            modified_z_score=_json_num(mod_z[pos], 2),
                            deviation_from_median=_json_num(dev, 2),
                        ))
                    if mad_val is None:
                        extra_caveats.append("baseline_mad overflows float64 and is reported as null.")
                    extra = {"evaluable": True, "baseline_median": _json_num(med, 6), "baseline_mad": _json_num(mad_val, 6)}
                    extra_caveats.append("MAD uses modified z-score 0.6745*|x-median|/MAD; robust to heavy tails.")

    return {
        "metric": metric,
        "method": method,
        "baseline_mean": _json_num(mean_v, 2),
        "baseline_std": _json_num(std_v, 2),
        "outlier_count": int(population_count),
        "outlier_sample_size": len(outlier_rows),
        "outliers": outlier_rows,
        **extra,
        "evidence": evidence(
            operator="outlier_detection",
            method=method,
            sql=[sql],
            rows_scanned=rows_scanned,
            rows_used=rows_used,
            nulls_dropped=rows_scanned - rows_used,
            duration_ms=clock.ms(),
            caveats=["outlier_count is the full population. outliers is the top-k sample."] + extra_caveats,
        ),
    }
