from typing import Dict, Any, List, Optional
import numpy as np
import scipy.stats as stats
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_ident, safe_table_ref

def detect_trends(
    session_id: str,
    dataset_name: str,
    time_col: str,
    metric: str,
    group_col: Optional[str] = None
) -> Dict[str, Any]:
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()
    clock = Stopwatch()

    group_clause = f", {safe_ident(group_col)}" if group_col else ""
    time_ref = safe_ident(time_col)
    metric_ref = safe_ident(metric)
    sql = f"""
    SELECT {time_ref}{group_clause}, SUM({metric_ref}) AS val
    FROM {safe_table_ref(dataset_name)}
    WHERE {metric_ref} IS NOT NULL
    GROUP BY {time_ref}{group_clause}
    ORDER BY {time_ref} ASC
    """
    df = con.execute(sql).df()
    
    x = np.arange(len(df))
    y = df["val"].values

    slope, intercept, r_value, p_value, std_err = stats.linregress(x, y)
    r_squared = r_value ** 2

    change_points = []
    if len(y) >= 6:
        half = len(y) // 2
        s1, _, _, _, _ = stats.linregress(np.arange(half), y[:half])
        s2, _, _, _, _ = stats.linregress(np.arange(len(y) - half), y[half:])
        if np.sign(s1) != np.sign(s2) and abs(s1 - s2) > 0.1:
            change_points.append({
                "index": half,
                "time_point": str(df[time_col].iloc[half]),
                "trend_before": "Upward" if s1 > 0 else "Downward",
                "trend_after": "Upward" if s2 > 0 else "Downward"
            })

    direction = "Upward (Increasing)" if slope > 0 else ("Downward (Decreasing)" if slope < 0 else "Flat")
    # r² of 0.01 is the small-effect floor. A tiny slope with a tiny p-value stays non-significant.
    effect_ok = bool(r_squared >= 0.01)
    significant = bool(p_value < 0.05 and effect_ok)
    caveats = [] if effect_ok else ["r squared is under 0.01, so the trend is not called significant."]
    gap_note = _unequal_gap_caveat(df[time_col])
    if gap_note:
        caveats.append(gap_note)

    return {
        "time_col": time_col,
        "metric": metric,
        "trend_direction": direction,
        "slope": round(float(slope), 4),
        "r_squared": round(float(r_squared), 4),
        "p_value": round(float(p_value), 6),
        "statistically_significant": significant,
        "change_points": change_points,
        "series_preview": [{"time": str(r[time_col]), "val": round(float(r["val"]), 2)} for _, r in df.head(20).iterrows()],
        "evidence": evidence(
            operator="trend_detection",
            method="linregress",
            sql=[sql],
            rows_used=int(len(df)),
            duration_ms=clock.ms(),
            caveats=caveats,
        ),
    }


def _unequal_gap_caveat(times) -> Optional[str]:
    """Flag a time column whose successive gaps are not equal.

    linregress uses point order, so an irregular clock is not an elapsed-time slope.
    """
    try:
        import pandas as pd
        parsed = pd.to_datetime(times, errors="coerce").dropna()
    except Exception:
        return None
    if len(parsed) < 3:
        return None
    deltas = parsed.sort_values().diff().dt.total_seconds().dropna()
    positive = deltas[deltas > 0]
    if len(positive) < 2:
        return None
    if float(positive.max()) > float(positive.min()) * 1.5:
        return "Time column has unequal gaps; the slope uses point order, not elapsed time."
    return None
