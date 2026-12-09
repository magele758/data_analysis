import contextlib
import math
import uuid
from typing import Dict, Any, List, Optional
import duckdb
import numpy as np
from sklearn.linear_model import Ridge, RidgeCV
import statsmodels.api as sm
from statsmodels.stats.stattools import durbin_watson, jarque_bera
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_columns, safe_ident, safe_table_ref

_MAX_REGRESSORS = 40
_MAX_CELLS = 5_000_000
_SCAN_RETRIES = 5
# 1 - R² at or below this is exact collinearity (VIF infinite), not a large finite VIF.
_VIF_SINGULAR = 1e-26
# |origin + center| / scale above this is a large-offset original-scale cancellation risk.
_OFFSET_RATIO = 1e6
# Original-scale reconstruction must stay this close to the standardized-model prediction.
_OFFSET_PRED_REL_TOL = 1e-4

_RIDGE_ALPHAS = np.logspace(-3, 3, 25)
_CELL_CAP_MESSAGE = "请先聚合再回归：扫描单元格超过 5,000,000。先聚合再回归。"


def _json_clean(value: Any) -> Any:
    """Replace non-finite floats with None so reports are strict JSON (no NaN/Infinity)."""
    if isinstance(value, (float, np.floating)):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_clean(v) for v in value]
    return value


def _finite_or_none(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _fmt(value: Any, spec: str) -> str:
    number = _finite_or_none(value)
    return "不可计算" if number is None else format(number, spec)


def _shifted(values: np.ndarray, label: str) -> np.ndarray:
    """values - values[0] along axis 0; raises when the spread itself overflows."""
    with np.errstate(all="ignore"):
        out = values - values[0]
    if not np.isfinite(out).all():
        raise ValueError(f"Ridge regression cannot be computed: the range of {label} overflows floating point.")
    return out


def _fit_ridge(features: np.ndarray, target: np.ndarray, alpha: Optional[float]):
    """Standardized Ridge fit that stays finite for huge constants and large offsets.

    Columns are shifted by their first value (exact for large offsets), scaled into
    [-1, 1], then standardized. The target is centered and scaled the same way, so no
    intermediate square can overflow. Returns (intercept, raw_coefs, std_betas,
    constant_mask, r2, chosen_alpha, selection, offset_relative_error).
    offset_relative_error is set only when a non-constant predictor is largely offset;
    it is None when alpha selection does not apply or no such predictor exists.
    A constant target does not run cross-validation: omitted alpha is not_applicable.
    """
    n_features = features.shape[1]
    constant = features.min(axis=0) == features.max(axis=0)

    if np.all(target == target[0]):
        # Exact solution; never push a huge constant target through the solver.
        # No RidgeCV was run. Keep an explicit alpha only when the caller passed one.
        if alpha is None:
            chosen_alpha, selection = None, "not_applicable"
        else:
            chosen_alpha, selection = float(alpha), "fixed"
        return (float(target[0]), np.zeros(n_features), np.zeros(n_features), constant, 1.0,
                chosen_alpha, selection, None)

    selection = "ridge_cv" if alpha is None else "fixed"
    chosen_alpha = float(_RIDGE_ALPHAS[0]) if alpha is None else float(alpha)

    # Exact power-of-two rescale of extreme targets: dt.mean() of 7 * 1e308 would overflow.
    target_scale = 1.0
    y_abs_max = float(np.max(np.abs(target)))
    if y_abs_max > 1e100 or 0.0 < y_abs_max < 1e-100:
        target_scale = math.ldexp(1.0, max(math.frexp(y_abs_max)[1] - 1, -1022))
        target = target / target_scale

    dt = _shifted(target, "the target")
    dt_mean = float(dt.mean())
    y_scale = float(np.abs(dt).max())
    y_centered = (dt - dt_mean) / y_scale
    y_mean = float(target[0]) + dt_mean

    scaled = np.zeros_like(features)
    col_origin = np.zeros(n_features)
    col_scale = np.ones(n_features)
    col_mean = np.zeros(n_features)
    for j in np.flatnonzero(~constant):
        d = _shifted(features[:, j], "a predictor")
        s0 = float(np.abs(d).max())
        z = d / s0
        z_mean, z_std = float(z.mean()), float(z.std())
        if not (np.isfinite(z_std) and z_std > 0):
            constant[j] = True
            continue
        scaled[:, j] = (z - z_mean) / z_std
        col_origin[j], col_scale[j], col_mean[j] = float(features[0, j]), s0 * z_std, z_mean * s0

    if alpha is None:
        model = RidgeCV(alphas=_RIDGE_ALPHAS)
        model.fit(scaled, y_centered)
        chosen_alpha = float(model.alpha_)
    else:
        model = Ridge(alpha=chosen_alpha)
        model.fit(scaled, y_centered)

    with np.errstate(all="ignore"):
        std_betas = np.where(constant, 0.0, model.coef_) * y_scale
        raw = std_betas / col_scale
        intercept = y_mean + float(model.intercept_) * y_scale - float(raw @ (col_origin + col_mean))
        r2 = float(model.score(scaled, y_centered))
        if target_scale != 1.0:
            std_betas, raw, intercept = std_betas * target_scale, raw * target_scale, intercept * target_scale
    if not (np.isfinite(intercept) and np.isfinite(raw).all() and np.isfinite(std_betas).all() and np.isfinite(r2)):
        raise ValueError("Ridge regression result is not numerically representable; rescale or aggregate the data first.")

    not_representable = "Ridge regression result is not numerically representable; rescale or aggregate the data first."
    # A non-constant predictor with a non-zero standardized weight must keep a non-zero raw slope.
    if np.any((~constant) & (std_betas != 0.0) & (raw == 0.0)):
        raise ValueError(not_representable)

    # Original-scale intercept subtracts B·center. A center that is huge next to the
    # column scale cancels when users reconstruct predictions as intercept + X @ B.
    large_offset = False
    for j in np.flatnonzero(~constant):
        scale = float(col_scale[j])
        center = float(col_origin[j] + col_mean[j])
        if scale > 0 and np.isfinite(center) and abs(center) / scale > _OFFSET_RATIO:
            large_offset = True
            break

    # The reported original-scale model must reproduce the standardized-model predictions on
    # every training row, measured against the true target scale.
    with np.errstate(all="ignore"):
        standardized_pred = (np.asarray(model.predict(scaled), dtype=float) * y_scale + y_mean) * target_scale
        xb = features @ raw
        original_pred = intercept + xb
        spread = float(y_scale * target_scale)
        scale_ref = np.maximum(np.abs(standardized_pred), spread if (np.isfinite(spread) and spread > 0.0) else 1.0)
        relative = np.abs(original_pred - standardized_pred) / scale_ref
        pred_rel_error = float(np.max(relative)) if relative.size else 0.0
    if (
        not (np.isfinite(xb).all() and np.isfinite(original_pred).all() and np.isfinite(standardized_pred).all()
             and np.isfinite(pred_rel_error))
        or pred_rel_error > _OFFSET_PRED_REL_TOL
    ):
        raise ValueError(not_representable)
    offset_relative_error = pred_rel_error if large_offset else None
    return intercept, raw, std_betas, constant, r2, chosen_alpha, selection, offset_relative_error


def _centered_vif_report(X_raw) -> List[Dict[str, Any]]:
    """Centered VIF. Translation and positive scaling of a predictor do not change it.

    A constant column is exactly collinear with the intercept (vif infinite). Every other
    column is shifted by its first value, then centered and scaled to unit variance, and
    VIF_j = 1 / (1 - R²_j) is solved by least squares on that standardized matrix. The
    shift removes a 1e12-sized offset before it can meet the intercept column of ones.
    """
    names = list(X_raw.columns)
    if len(names) <= 1:
        return []
    values = np.asarray(X_raw.to_numpy(dtype=float), dtype=float)
    n_rows, n_cols = values.shape
    standardized = np.zeros((n_rows, n_cols), dtype=float)
    constant = np.ones(n_cols, dtype=bool)
    for j, name in enumerate(names):
        column = values[:, j]
        if column.size == 0 or not np.isfinite(column).all() or float(np.ptp(column)) == 0.0:
            continue
        try:
            shifted = _shifted(column, name)
        except ValueError:
            continue
        spread = float(np.abs(shifted).max())
        if not (np.isfinite(spread) and spread > 0.0):
            continue
        z = shifted / spread
        center, scale = float(z.mean()), float(z.std())
        if not (np.isfinite(scale) and scale > 0.0):
            continue
        standardized[:, j] = (z - center) / scale
        constant[j] = False

    report: List[Dict[str, Any]] = []
    usable = np.flatnonzero(~constant)
    # Squared machine-precision scale: a full-rank 1e-14 residual ratio stays finite.
    singular_tol = max(
        _VIF_SINGULAR,
        (max(n_rows, int(usable.size) + 1) * np.finfo(float).eps * 16.0) ** 2,
    )
    # Exact rank test: a column that the remaining columns reproduce (removing it leaves the
    # rank unchanged) is perfectly collinear even when lstsq cancellation leaves a finite ratio.
    rank_singular = set()
    if usable.size > 1:
        design_cols = standardized[:, usable]
        r_all = int(np.linalg.matrix_rank(design_cols))
        if r_all < usable.size:
            for pos, col in enumerate(usable):
                keep = [k for k in range(usable.size) if k != pos]
                r_without = int(np.linalg.matrix_rank(design_cols[:, keep])) if keep else 0
                if r_without == r_all:
                    rank_singular.add(int(col))
    for j, name in enumerate(names):
        if constant[j] or j in rank_singular:
            report.append({
                "variable": name,
                "vif": None,
                "multicollinearity_warning": True,
                "vif_infinite": True,
            })
            continue
        others = usable[usable != j]
        y = standardized[:, j]
        one_minus_r2 = 1.0
        if others.size:
            design = np.column_stack([np.ones(n_rows), standardized[:, others]])
            with np.errstate(all="ignore"):
                coef, *_ = np.linalg.lstsq(design, y, rcond=None)
                residual = y - design @ coef
                ss_res = float(np.dot(residual, residual))
                centered = y - float(y.mean())
                ss_tot = float(np.dot(centered, centered))
            one_minus_r2 = ss_res / ss_tot if ss_tot > 0.0 else 0.0
        if not np.isfinite(one_minus_r2) or one_minus_r2 <= singular_tol:
            report.append({
                "variable": name,
                "vif": None,
                "multicollinearity_warning": True,
                "vif_infinite": True,
            })
            continue
        vif_score = 1.0 / one_minus_r2
        if not np.isfinite(vif_score):
            report.append({
                "variable": name,
                "vif": None,
                "multicollinearity_warning": True,
                "vif_infinite": True,
            })
        else:
            report.append({
                "variable": name,
                "vif": round(float(vif_score), 3),
                "multicollinearity_warning": bool(vif_score > 10.0),
            })
    return report


class _ResultCleared(Exception):
    """A concurrent register/query on the shared connection cleared our open result."""


class ConcurrentScanError(RuntimeError):
    """Regression scan kept being interrupted by concurrent queries on the shared connection."""


def _ascii_lower(name: str) -> str:
    """DuckDB identifier folding: only ASCII letters are case-insensitive."""
    return "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in name)


def _temp_lookup_name(dataset_name: str) -> Optional[str]:
    """Bare name that DuckDB resolves against temporary objects, else None.

    `T`, `main.T`, `temp.T` and `temp.main.T` all prefer a temporary view/table named T.
    Any other qualification (e.g. `memory.main.T`) addresses the persistent catalog directly.
    """
    parts = [p.strip().strip('"') for p in dataset_name.split(".")]
    if len(parts) == 1:
        return parts[0]
    if len(parts) == 2 and _ascii_lower(parts[0]) in ("main", "temp"):
        return parts[1]
    if len(parts) == 3 and _ascii_lower(parts[0]) == "temp" and _ascii_lower(parts[1]) == "main":
        return parts[2]
    return None


def _scan_once(c, table_ref: str, all_vars: List[str], max_rows: int):
    """COUNT(*) then bounded SELECT using per-attempt unique aliases.

    A concurrent unlocked query on a shared connection can replace our open result between
    execute() and fetch. Every alias carries a random nonce and is verified on a DataFrame
    (which always carries the real column names), so a foreign result set can never match
    and is retried instead of being returned as if it were our table.
    The returned frame has unique positional column names (dependent first).
    """
    nonce = uuid.uuid4().hex[:12]
    cnt_alias = f"__reg_cnt_{nonce}"
    col_aliases = [f"__reg_{nonce}_{i}" for i in range(len(all_vars))]
    count_sql = f'SELECT COUNT(*) AS "{cnt_alias}" FROM {table_ref}'
    cols = ", ".join(f'{safe_ident(col)} AS "{alias}"' for col, alias in zip(all_vars, col_aliases))
    sql = f"SELECT {cols} FROM {table_ref} LIMIT {max_rows + 1}"
    try:
        cnt_df = c.execute(count_sql).df()
        if cnt_df is None or list(cnt_df.columns) != [cnt_alias] or len(cnt_df) != 1:
            raise _ResultCleared()
        if int(cnt_df.iloc[0, 0]) > max_rows:
            raise ValueError(_CELL_CAP_MESSAGE)
        raw = c.execute(sql).df()
        if raw is None or list(raw.columns) != col_aliases:
            raise _ResultCleared()
        raw.columns = [f"__col_{i}" for i in range(len(all_vars))]
        return raw
    except ValueError:
        raise
    except Exception as exc:
        if isinstance(exc, _ResultCleared) or "No open result set" in str(exc):
            raise _ResultCleared() from exc
        raise


def _query_temp_names(con, sql_template: str) -> Optional[List[str]]:
    """Run a one-column catalog query with a per-attempt nonce alias; None when retries run out.

    sql_template uses {alias} as the output column alias. A foreign result set that replaced
    ours on a shared connection cannot carry the alias, so it is retried, never trusted.
    """
    for _ in range(_SCAN_RETRIES):
        alias = f"__reg_cat_{uuid.uuid4().hex[:12]}"
        try:
            df = con.execute(sql_template.format(alias=alias)).df()
        except Exception as exc:
            if "No open result set" in str(exc):
                continue
            return None
        if df is not None and list(df.columns) == [alias]:
            return [str(v) for v in df[alias].tolist()]
    return None


_TEMP_VIEWS_SQL = 'SELECT view_name AS "{alias}" FROM duckdb_views() WHERE temporary AND NOT internal'
_TEMP_OBJECTS_SQL = (
    _TEMP_VIEWS_SQL
    + ' UNION ALL SELECT table_name AS "{alias}" FROM duckdb_tables() WHERE temporary AND NOT internal'
)


def _find_dataset_meta(sess, con, bare_name: Optional[str]):
    """Latest registration wins among case-variant names (matches the main-connection view).

    The main connection's temporary view keeps the exact spelling of the last register(),
    so it decides between several case variants; no guess from loaded_at ordering.
    """
    if bare_name is None:
        return None
    datasets = getattr(sess, "datasets", None) or {}
    target = _ascii_lower(bare_name)
    candidates = [(key, meta) for key, meta in datasets.items() if _ascii_lower(key) == target
                  and getattr(meta, "table", None) is not None]  # DuckDB-native tables have no Arrow table
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0][1]
    names = _query_temp_names(con, _TEMP_VIEWS_SQL)
    if names is None:
        return None
    for name in names:
        if _ascii_lower(name) == target and name in datasets:
            return datasets[name]
    return None


def _has_temp_object(con, dataset_name: str) -> bool:
    """True when a temporary view or table may shadow a same-named persistent table."""
    bare = _temp_lookup_name(dataset_name)
    if bare is None:
        return False
    names = _query_temp_names(con, _TEMP_OBJECTS_SQL)
    if names is None:
        return True  # cannot tell: stay on the shared connection, which resolves every object
    target = _ascii_lower(bare)
    return any(_ascii_lower(n) == target for n in names)


def _scan_retrying(open_target, table_ref: str, all_vars: List[str], max_rows: int, close: bool):
    for attempt in range(_SCAN_RETRIES):
        target = open_target()
        try:
            return _scan_once(target, table_ref, all_vars, max_rows)
        except _ResultCleared:
            if attempt == _SCAN_RETRIES - 1:
                raise ConcurrentScanError("Concurrent session query interrupted regression scan; please retry.")
        finally:
            if close:
                target.close()


def _scan_table(sess, con, dataset_name: str, table_ref: str, all_vars: List[str], max_rows: int):
    """COUNT(*) then bounded SELECT, serialized with register_dataset/run_duckdb_sql.

    The whole scan holds sess._lock. Registered views shadow same-named persistent tables
    (also under main./temp./temp.main. qualification): a dataset in sess.datasets is
    re-registered zero-copy on an independent cursor; a connection-local view or temp
    table/view is read on the shared connection (a cursor cannot see it); anything else is a
    persistent table read on a cursor. A cleared, None or foreign (nonce-mismatched) result
    from a concurrent call is retried.
    """
    lock = getattr(sess, "_lock", None)
    with lock if lock is not None else contextlib.nullcontext():
        if hasattr(con, "cursor"):
            meta = _find_dataset_meta(sess, con, _temp_lookup_name(dataset_name))
            if meta is not None:
                def open_cursor():
                    cur = con.cursor()
                    try:
                        cur.register(meta.name, meta.table)
                    except Exception:
                        cur.close()
                        raise
                    return cur
                return _scan_retrying(open_cursor, table_ref, all_vars, max_rows, close=True)
            if not _has_temp_object(con, dataset_name):
                try:
                    return _scan_retrying(con.cursor, table_ref, all_vars, max_rows, close=True)
                except duckdb.CatalogException:
                    pass
        return _scan_retrying(lambda: con, table_ref, all_vars, max_rows, close=False)


def run_spss_regression(
    session_id: str,
    dataset_name: str,
    dependent_var: str,
    independent_vars: List[str],
    model_type: str = "ols",
    alpha: Optional[float] = None,
) -> Dict[str, Any]:
    if alpha is not None and (not np.isfinite(alpha) or alpha <= 0):
        raise ValueError("alpha must be finite and greater than 0.")
    mgr = SessionManager()
    sess = mgr.get_session(session_id)
    if not sess:
        raise ValueError(f"Session '{session_id}' not found")
    con = sess.get_duckdb_conn()
    clock = Stopwatch()
    if len(independent_vars) > _MAX_REGRESSORS:
        raise ValueError("请先聚合再回归：自变量超过 40 列。先按业务粒度聚合，再把汇总表送进回归。")

    all_vars = [dependent_var] + independent_vars
    cols_sql = safe_columns(all_vars)
    table_ref = safe_table_ref(dataset_name)
    # Count first so an oversized table is rejected before it is materialized in pandas.
    # LIMIT max_rows+1 closes the gap where rows arrive after COUNT(*): one fetch can
    # materialize at most (_MAX_CELLS // width + 1) * width <= _MAX_CELLS + width cells.
    width = len(independent_vars) + 1
    max_rows = _MAX_CELLS // width
    sql = f"SELECT {cols_sql} FROM {table_ref} LIMIT {max_rows + 1}"
    raw = _scan_table(sess, con, dataset_name, table_ref, all_vars, max_rows)
    if len(raw) > max_rows:
        raise ValueError(_CELL_CAP_MESSAGE)
    # Use the fetched row count so rows_scanned == rows_used + nulls_dropped under concurrent writes.
    rows_scanned = int(len(raw))
    df = raw.dropna()
    nulls_dropped = rows_scanned - int(len(df))

    # Positional slicing: dependent_var may also appear among independent_vars.
    Y = df.iloc[:, 0].rename(dependent_var)
    X_raw = df.iloc[:, 1:].copy()
    X_raw.columns = list(independent_vars)
    kind = model_type.lower()
    if kind == "ridge":
        if len(df) < 2 or not independent_vars:
            raise ValueError("Ridge regression requires at least 2 complete rows and 1 independent variable.")

        features = X_raw.to_numpy(dtype=float)
        target = Y.to_numpy(dtype=float)
        if not (np.isfinite(features).all() and np.isfinite(target).all()):
            raise ValueError("Ridge regression requires finite values; found inf/NaN in the selected columns.")
        (
            intercept, raw_coefficients, scaled_coefficients, constant, r2,
            chosen_alpha, alpha_selection, offset_relative_error,
        ) = _fit_ridge(features, target, alpha)
        # Keep full coefficient precision so predictions can be reconstructed on the raw scale.
        coefficients = [{"variable": "const", "unstandardized_B": intercept, "standardized_beta": None}]
        coefficients.extend(
            {"variable": var, "unstandardized_B": float(raw), "standardized_beta": float(beta)}
            for var, raw, beta in zip(independent_vars, raw_coefficients, scaled_coefficients)
        )
        rows_used = int(len(df))
        caveats = [
            "Predictors were standardized before fitting. The target remains in its original units.",
            "L2 shrinkage biases coefficients. Coefficient inference is not provided (inference='not_provided').",
            "R² measures fit on the training rows.",
        ]
        if constant.any():
            constant_vars = ", ".join(var for var, is_constant in zip(independent_vars, constant) if is_constant)
            caveats.append(f"Constant predictors were set to zero on both coefficient scales: {constant_vars}.")
        if np.all(target == target[0]):
            caveats.append("The target is constant; the exact solution (intercept = target, all slopes 0) was returned.")
        if offset_relative_error is not None:
            caveats.append(
                "Original-scale intercept and coefficients risk floating-point cancellation "
                "because a non-constant predictor has a very large offset relative to its scale. "
                "Original-scale predictions match the standardized-model predictions "
                f"within relative error {offset_relative_error:.6g}."
            )
        if alpha_selection == "not_applicable":
            alpha_clause = "alpha selection = not_applicable because the target is constant"
        else:
            alpha_clause = f"alpha = {chosen_alpha:.6g} ({alpha_selection})"

        return {
            "model_type": "Ridge Regression",
            "alpha": chosen_alpha,
            "alpha_selection": alpha_selection,
            "r_squared": round(r2, 4),
            "inference": "not_provided",
            "sample_size": rows_used,
            "coefficients": coefficients,
            "formal_conclusion": (
                f"Ridge regression fitted with standardized predictors: training R² = {r2:.4f}, "
                f"{alpha_clause}. "
                "Coefficient p-values and confidence intervals are not provided."
            ),
            "rows_used": rows_used,
            "nulls_dropped": nulls_dropped,
            "evidence": evidence(
                operator="regression",
                method="ridge",
                sql=[sql],
                rows_scanned=rows_scanned,
                rows_used=rows_used,
                nulls_dropped=nulls_dropped,
                duration_ms=clock.ms(),
                caveats=caveats,
            ),
        }

    # OLS/Logit stay on the original scale. VIF is computed separately on a shifted,
    # centered, unit-variance copy so a large additive offset cannot ill-condition it.
    X = sm.add_constant(X_raw)

    if kind == "ols":
        model = sm.OLS(Y, X).fit()
        
        coefficients = []
        for var_name in model.params.index:
            coef = float(model.params[var_name])
            se = float(model.bse[var_name])
            t_val = float(model.tvalues[var_name])
            p_val = float(model.pvalues[var_name])
            ci_low, ci_high = model.conf_int().loc[var_name]

            if var_name != "const" and np.std(X_raw[var_name]) > 0:
                beta = float(coef * (np.std(X_raw[var_name]) / np.std(Y)))
            else:
                beta = None

            coefficients.append({
                "variable": var_name,
                "unstandardized_B": round(coef, 4),
                "std_error": round(se, 4),
                "standardized_beta": round(beta, 4) if beta is not None else None,
                "t_statistic": round(t_val, 4),
                "p_value": round(p_val, 6),
                "ci_95_lower": round(float(ci_low), 4),
                "ci_95_upper": round(float(ci_high), 4),
                "significant": bool(p_val < 0.05)
            })

        vif_report = _centered_vif_report(X_raw) if len(independent_vars) > 1 else []

        residuals = model.resid
        dw_stat = float(durbin_watson(residuals))
        jb_stat, jb_p, skew, kurtosis = jarque_bera(residuals)

        r2 = float(model.rsquared)
        adj_r2 = float(model.rsquared_adj)
        f_stat = float(model.fvalue)
        f_p = float(model.f_pvalue)
        f_p_clean = _finite_or_none(model.f_pvalue)

        r2_txt, adj_txt = _fmt(r2, ".4f"), _fmt(adj_r2, ".4f")
        if f_p_clean is None:
            global_clause = "全局显著性 F 检验 p 值不可计算（自由度不足或无法评估），不作显著性判断。"
        else:
            global_clause = (
                f"F({int(model.df_model)}, {int(model.df_resid)}) = {_fmt(f_stat, '.3f')}, p = {f_p_clean:.6f}. "
                f"The overall model is {'statistically significant (p<0.05)' if f_p_clean < 0.05 else 'not statistically significant'}."
            )
        conclusion = (
            f"OLS Regression Model: R² = {r2_txt}, Adjusted R² = {adj_txt}. {global_clause} "
            f"Durbin-Watson residual autocorrelation = {_fmt(dw_stat, '.3f')} (~2 indicates no autocorrelation)."
        )

        result = {
            "model_type": "OLS Multilinear Regression",
            "r_squared": round(r2, 4),
            "adjusted_r_squared": round(adj_r2, 4),
            "f_statistic": round(f_stat, 4),
            "f_p_value": round(f_p, 6),
            "sample_size": int(model.nobs),
            "degrees_of_freedom_model": int(model.df_model),
            "degrees_of_freedom_resid": int(model.df_resid),
            "coefficients": coefficients,
            "multicollinearity_vif": vif_report,
            "residual_diagnostics": {
                "durbin_watson": round(dw_stat, 4),
                "jarque_bera_stat": round(float(jb_stat), 4),
                "jarque_bera_p": round(float(jb_p), 6),
                "residual_normality": bool(jb_p > 0.05)
            },
            "formal_conclusion": conclusion,
            "rows_used": int(len(df)),
            "nulls_dropped": int(nulls_dropped),
            "evidence": evidence(
                operator="regression",
                method="ols",
                sql=[sql],
                rows_scanned=rows_scanned,
                rows_used=int(len(df)),
                nulls_dropped=int(nulls_dropped),
                duration_ms=clock.ms(),
                caveats=["Coefficients come from statsmodels on the rows that survived dropna."],
            ),
        }
        if any(vif["multicollinearity_warning"] for vif in vif_report):
            result["suggested_next"] = {
                "tool": "spss_regression_analysis",
                "endpoint": "/api/v1/tools/spss_regression",
                "model_type": "ridge",
                "dependent_var": dependent_var,
                "independent_vars": list(independent_vars),
                "reason": "VIF > 10 detected; consider Ridge regression to stabilize collinear coefficients.",
            }
        return _json_clean(result)

    elif kind == "logistic":
        logit_model = sm.Logit(Y, X).fit(disp=False)
        params = logit_model.params
        odds_ratios = np.exp(params)
        
        coef_list = []
        for var_name in params.index:
            coef_list.append({
                "variable": var_name,
                "coef": round(float(params[var_name]), 4),
                "odds_ratio": round(float(odds_ratios[var_name]), 4),
                "p_value": round(float(logit_model.pvalues[var_name]), 6),
                "significant": bool(logit_model.pvalues[var_name] < 0.05)
            })

        llr_p_clean = _finite_or_none(logit_model.llr_pvalue)
        if llr_p_clean is None:
            llr_clause = "似然比检验 p 值不可计算（自由度不足或无法评估），不作显著性判断。"
        else:
            llr_clause = f"LLR p = {llr_p_clean:.6f}."
        logit_conclusion = f"Binary Logistic Regression: Pseudo R² = {_fmt(logit_model.prsquared, '.4f')}, {llr_clause}"

        return _json_clean({
            "model_type": "Binary Logistic Regression",
            "pseudo_r_squared": round(float(logit_model.prsquared), 4),
            "llr_p_value": round(float(logit_model.llr_pvalue), 6),
            "coefficients": coef_list,
            "formal_conclusion": logit_conclusion,
            "rows_used": int(len(df)),
            "nulls_dropped": int(nulls_dropped),
            "evidence": evidence(
                operator="regression",
                method="logistic",
                sql=[sql],
                rows_scanned=rows_scanned,
                rows_used=int(len(df)),
                nulls_dropped=int(nulls_dropped),
                duration_ms=clock.ms(),
            ),
        })

    raise ValueError(f"Unsupported model_type: '{model_type}'")
