from typing import Dict, Any, List, Optional
import numpy as np
from sklearn.linear_model import Ridge, RidgeCV
import statsmodels.api as sm
from statsmodels.stats.outliers_influence import variance_inflation_factor
from statsmodels.stats.stattools import durbin_watson, jarque_bera
from app.cluster.session_manager import SessionManager
from app.engine.evidence import Stopwatch, evidence
from app.engine.sql_guard import safe_columns, safe_table_ref

_MAX_REGRESSORS = 40
_MAX_CELLS = 5_000_000

_RIDGE_ALPHAS = np.logspace(-3, 3, 25)


def _json_clean(value: Any) -> Any:
    """Replace non-finite floats with None so reports are strict JSON (no NaN/Infinity)."""
    if isinstance(value, (float, np.floating)):
        return float(value) if np.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _json_clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_clean(v) for v in value]
    return value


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
    constant_mask, r2, chosen_alpha, selection).
    """
    n_features = features.shape[1]
    constant = features.min(axis=0) == features.max(axis=0)
    selection = "ridge_cv" if alpha is None else "fixed"
    chosen_alpha = float(_RIDGE_ALPHAS[0]) if alpha is None else float(alpha)

    if np.all(target == target[0]):
        # Exact solution; never push a huge constant target through the solver.
        return (float(target[0]), np.zeros(n_features), np.zeros(n_features), constant, 1.0,
                chosen_alpha, selection)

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
    if not (np.isfinite(intercept) and np.isfinite(raw).all() and np.isfinite(std_betas).all() and np.isfinite(r2)):
        raise ValueError("Ridge regression result is not numerically representable; rescale or aggregate the data first.")
    return intercept, raw, std_betas, constant, r2, chosen_alpha, selection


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
    rows_scanned = int(con.execute(f"SELECT COUNT(*) FROM {table_ref}").fetchone()[0])
    if rows_scanned * (len(independent_vars) + 1) > _MAX_CELLS:
        raise ValueError("请先聚合再回归：扫描单元格超过 5,000,000。先聚合再回归。")
    sql = f"SELECT {cols_sql} FROM {table_ref}"
    raw = con.execute(sql).df()
    df = raw.dropna()
    nulls_dropped = rows_scanned - int(len(df))

    Y = df[dependent_var]
    X_raw = df[independent_vars]
    kind = model_type.lower()
    if kind == "ridge":
        if len(df) < 2 or not independent_vars:
            raise ValueError("Ridge regression requires at least 2 complete rows and 1 independent variable.")

        features = X_raw.to_numpy(dtype=float)
        target = Y.to_numpy(dtype=float)
        if not (np.isfinite(features).all() and np.isfinite(target).all()):
            raise ValueError("Ridge regression requires finite values; found inf/NaN in the selected columns.")
        intercept, raw_coefficients, scaled_coefficients, constant, r2, chosen_alpha, alpha_selection = (
            _fit_ridge(features, target, alpha)
        )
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
                f"alpha = {chosen_alpha:.6g} ({alpha_selection}). "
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

    # Constant column sits at index 0, so VIF below is the centered (textbook) VIF.
    X = sm.add_constant(X_raw, has_constant="add")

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

        vif_report = []
        if len(independent_vars) > 1:
            for idx, col in enumerate(X_raw.columns, start=1):
                try:
                    if np.ptp(X.iloc[:, idx].to_numpy()) == 0:
                        # A constant column is perfectly collinear with the intercept.
                        vif_score = float("inf")
                    else:
                        with np.errstate(all="ignore"):
                            vif_score = float(variance_inflation_factor(X.values, idx))
                except np.linalg.LinAlgError:
                    vif_score = float("inf")
                if np.isfinite(vif_score):
                    vif_report.append({
                        "variable": col,
                        "vif": round(vif_score, 3),
                        "multicollinearity_warning": bool(vif_score > 10.0),
                    })
                else:
                    # Perfect collinearity: strict JSON has no Infinity, so report null.
                    vif_report.append({
                        "variable": col,
                        "vif": None,
                        "multicollinearity_warning": True,
                        "vif_infinite": True,
                    })

        residuals = model.resid
        dw_stat = float(durbin_watson(residuals))
        jb_stat, jb_p, skew, kurtosis = jarque_bera(residuals)

        r2 = float(model.rsquared)
        adj_r2 = float(model.rsquared_adj)
        f_stat = float(model.fvalue)
        f_p = float(model.f_pvalue)

        conclusion = (
            f"OLS Regression Model: R² = {r2:.4f}, Adjusted R² = {adj_r2:.4f}, "
            f"F({int(model.df_model)}, {int(model.df_resid)}) = {f_stat:.3f}, p = {f_p:.6f}. "
            f"The overall model is {'statistically significant (p<0.05)' if f_p < 0.05 else 'not statistically significant'}. "
            f"Durbin-Watson residual autocorrelation = {dw_stat:.3f} (~2 indicates no autocorrelation)."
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

        return _json_clean({
            "model_type": "Binary Logistic Regression",
            "pseudo_r_squared": round(float(logit_model.prsquared), 4),
            "llr_p_value": round(float(logit_model.llr_pvalue), 6),
            "coefficients": coef_list,
            "formal_conclusion": f"Binary Logistic Regression: Pseudo R² = {logit_model.prsquared:.4f}, LLR p = {logit_model.llr_pvalue:.6f}.",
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
