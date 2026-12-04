from typing import Dict, Any, List, Optional
import numpy as np
from sklearn.ensemble import IsolationForest
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_columns, safe_ident, safe_table_ref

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

    vals = df[metric].values
    mean_v = float(np.mean(vals)) if rows_used else 0.0
    std_v = float(np.std(vals)) if rows_used else 0.0
    outlier_rows = []
    extra: Dict[str, Any] = {}
    extra_caveats: List[str] = []

    if method.lower() == "z_score":
        z_scores = (vals - mean_v) / (std_v if std_v > 0 else 1.0)
        df["_z_score"] = z_scores
        outliers_df = df[np.abs(df["_z_score"]) >= threshold].copy()
        outliers_df["_abs_z"] = np.abs(outliers_df["_z_score"])
        outliers_df = outliers_df.sort_values(by="_abs_z", ascending=False)
        population_count = int(len(outliers_df))
        outliers_df = outliers_df.head(top_k)

        for _, r in outliers_df.iterrows():
            item = {"value": float(r[metric]), "z_score": round(float(r["_z_score"]), 2), "deviation_from_mean": round(float(r[metric] - mean_v), 2)}
            if dimension_cols:
                item["dimensions"] = {d: str(r[d]) for d in dimension_cols}
            outlier_rows.append(item)

    elif method.lower() == "iqr":
        q25, q75 = np.percentile(vals, 25), np.percentile(vals, 75)
        iqr = q75 - q25
        lower_bound = q25 - 1.5 * iqr
        upper_bound = q75 + 1.5 * iqr
        outliers_df = df[(df[metric] < lower_bound) | (df[metric] > upper_bound)]
        population_count = int(len(outliers_df))
        outliers_df = outliers_df.head(top_k)
        for _, r in outliers_df.iterrows():
            item = {"value": float(r[metric]), "lower_bound": round(lower_bound, 2), "upper_bound": round(upper_bound, 2)}
            if dimension_cols:
                item["dimensions"] = {d: str(r[d]) for d in dimension_cols}
            outlier_rows.append(item)

    elif method.lower() == "isolation_forest":
        iso = IsolationForest(contamination=0.01, random_state=42)
        preds = iso.fit_predict(vals.reshape(-1, 1))
        df["_is_outlier"] = (preds == -1)
        outliers_df = df[df["_is_outlier"]]
        population_count = int(len(outliers_df))
        outliers_df = outliers_df.head(top_k)
        for _, r in outliers_df.iterrows():
            item = {"value": float(r[metric]), "anomaly_score": "High"}
            if dimension_cols:
                item["dimensions"] = {d: str(r[d]) for d in dimension_cols}
            outlier_rows.append(item)

    elif method.lower() == "mad":
        # Modified z-score (Iglewicz-Hoaglin): 0.6745 * |x - median| / MAD, MAD = median(|x - median|).
        median_v = float(np.median(vals)) if rows_used else 0.0
        mad_v = float(np.median(np.abs(vals - median_v))) if rows_used else 0.0
        if rows_used == 0 or mad_v == 0.0:
            # A constant column or >=50% identical values has no robust scale. Never report "0 outliers" as if it passed.
            population_count = 0
            reason = "no non-null rows" if rows_used == 0 else "MAD=0 (constant column or >=50% identical values)"
            extra_caveats.append(
                f"MAD outlier detection is not evaluable: {reason}; 不可评估, outlier_count=0 does not mean the column is clean. Try method='iqr' or 'z_score'."
            )
            extra = {"evaluable": False, "baseline_median": round(median_v, 6), "baseline_mad": 0.0}
        else:
            mod_z = 0.6745 * (vals - median_v) / mad_v
            df["_mod_z"] = mod_z
            df["_abs_mod_z"] = np.abs(mod_z)
            outliers_df = df[df["_abs_mod_z"] >= threshold].sort_values(by="_abs_mod_z", ascending=False)
            population_count = int(len(outliers_df))
            for _, r in outliers_df.head(top_k).iterrows():
                item = {
                    "value": float(r[metric]),
                    "modified_z_score": round(float(r["_mod_z"]), 2),
                    "deviation_from_median": round(float(r[metric] - median_v), 2),
                }
                if dimension_cols:
                    item["dimensions"] = {d: str(r[d]) for d in dimension_cols}
                outlier_rows.append(item)
            extra = {"evaluable": True, "baseline_median": round(median_v, 6), "baseline_mad": round(mad_v, 6)}
            extra_caveats.append("MAD uses modified z-score 0.6745*|x-median|/MAD; robust to heavy tails.")

    if method.lower() not in {"z_score", "iqr", "isolation_forest", "mad"}:
        population_count = 0
    return {
        "metric": metric,
        "method": method,
        "baseline_mean": round(mean_v, 2),
        "baseline_std": round(std_v, 2),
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
