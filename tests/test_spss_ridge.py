import asyncio
import json
import re

import numpy as np
import pandas as pd
import pytest
from sklearn.linear_model import Ridge, RidgeCV
from sklearn.preprocessing import StandardScaler

from app.cluster.session_manager import SessionManager
from app.nlg.narrative_builder import NarrativeBuilder
from app.operators.spss.regression import run_spss_regression


@pytest.fixture
def regression_session():
    manager = SessionManager()
    session = manager.get_or_create_session()
    try:
        yield session
    finally:
        manager.drop_session(session.session_id)


@pytest.fixture
def ridge_sample(regression_session):
    rng = np.random.default_rng(42)
    x1 = rng.normal(-2, 3, 101)
    x2 = rng.normal(350, 5, 101)
    y = 5 + 2.5 * x1 - 1.2 * x2 + rng.normal(0, 0.3, 101)
    y[-1] = np.nan
    binary_y = rng.binomial(1, 1 / (1 + np.exp(-0.2 * x1)))
    frame = pd.DataFrame({"y": y, "x1": x1, "x2": x2, "fixed": 0.1, "binary_y": binary_y})
    regression_session.get_duckdb_conn().register("ridge_data", frame)
    params = {
        "session_id": regression_session.session_id,
        "dataset_name": "ridge_data",
        "dependent_var": "y",
        "independent_vars": ["x1", "x2", "fixed"],
        "model_type": "ridge",
    }
    return params, frame.iloc[:-1]


def without_timing(report):
    return {**report, "evidence": {k: v for k, v in report["evidence"].items() if k != "duration_ms"}}


def test_ridge_stabilizes_coefficients_when_ols_warns_about_collinearity(regression_session):
    rng = np.random.default_rng(17)
    x1 = rng.normal(size=600)
    x2 = x1 + rng.normal(scale=0.002, size=600)
    y = 4 + 1.7 * x1 + 2.1 * x2 + rng.normal(size=600)
    frame = pd.DataFrame({"y": y, "x1": x1, "x2": x2})
    params = {
        "session_id": regression_session.session_id,
        "dataset_name": "collinear_data",
        "dependent_var": "y",
        "independent_vars": ["x1", "x2"],
    }
    con = regression_session.get_duckdb_conn()
    ols_coefficients = []
    ridge_coefficients = []
    for _ in range(12):
        con.register("collinear_data", frame.iloc[rng.choice(len(frame), size=60, replace=False)])
        ols = run_spss_regression(**params)
        ridge = run_spss_regression(**params, model_type="ridge", alpha=1.0)
        assert any(item["multicollinearity_warning"] for item in ols["multicollinearity_vif"])
        assert ols["suggested_next"] == {
            "tool": "spss_regression_analysis",
            "endpoint": "/api/v1/tools/spss_regression",
            "model_type": "ridge",
            "dependent_var": "y",
            "independent_vars": ["x1", "x2"],
            "reason": "VIF > 10 detected; consider Ridge regression to stabilize collinear coefficients.",
        }
        ols_coefficients.append([row["unstandardized_B"] for row in ols["coefficients"][1:]])
        ridge_coefficients.append([row["unstandardized_B"] for row in ridge["coefficients"][1:]])

    ols_variance = np.var(ols_coefficients, axis=0, ddof=1)
    ridge_variance = np.var(ridge_coefficients, axis=0, ddof=1)
    assert np.all(ridge_variance < 0.01 * ols_variance)


@pytest.mark.parametrize("alpha, selection", [(1.23456789, "fixed"), (None, "ridge_cv")])
def test_ridge_matches_reference_and_reconstructs_predictions(ridge_sample, alpha, selection):
    params, frame = ridge_sample
    features = frame[params["independent_vars"]].to_numpy()
    target = frame["y"].to_numpy()
    scaled = StandardScaler().fit_transform(features)
    scaled[:, -1] = 0.0
    reference = RidgeCV(alphas=np.logspace(-3, 3, 25)) if alpha is None else Ridge(alpha=alpha)
    reference.fit(scaled, target)

    report = run_spss_regression(**params, alpha=alpha)
    repeated = run_spss_regression(**(params | {"model_type": "RIDGE"}), alpha=alpha)
    assert without_timing(report) == without_timing(repeated)
    assert report["model_type"] == "Ridge Regression"
    assert report["alpha_selection"] == selection
    assert report["alpha"] == float(reference.alpha_ if alpha is None else alpha)
    assert report["r_squared"] == round(reference.score(scaled, target), 4)
    assert report["sample_size"] == report["rows_used"] == len(frame)
    assert report["nulls_dropped"] == 1

    intercept, *coefs = report["coefficients"]
    assert intercept["variable"] == "const"
    assert intercept["standardized_beta"] is None
    assert [coef["variable"] for coef in coefs] == params["independent_vars"]
    raw_coefs = np.array([coef["unstandardized_B"] for coef in coefs])
    np.testing.assert_allclose(
        intercept["unstandardized_B"] + features @ raw_coefs,
        reference.predict(scaled), rtol=0, atol=1e-12,
    )
    np.testing.assert_allclose([coef["standardized_beta"] for coef in coefs], reference.coef_)
    assert coefs[-1] == {"variable": "fixed", "unstandardized_B": 0.0, "standardized_beta": 0.0}
    assert report["evidence"]["operator"] == "regression"
    assert report["evidence"]["method"] == "ridge"
    assert report["evidence"]["rows_scanned"] == len(frame) + 1
    assert any("Constant predictors" in caveat and "fixed" in caveat for caveat in report["evidence"]["caveats"])
    assert not any("floating-point cancellation" in caveat for caveat in report["evidence"]["caveats"])

    assert report["inference"] == "not_provided"
    assert all(set(row) == {"variable", "unstandardized_B", "standardized_beta"} for row in report["coefficients"])
    conclusion = report["formal_conclusion"]
    assert all(text in conclusion for text in ["training R²", "alpha", "standardized", "p-values", "confidence intervals"])
    assert "significant" not in conclusion.lower()
    narrative = NarrativeBuilder.generate_regression_narrative(report)
    assert all(text in narrative for text in ["训练 R²", "alpha", "L2", "偏置", "p 值", "置信区间"])
    assert ("手动指定" if alpha is not None else "RidgeCV 自动选择") in narrative
    assert "显著" not in narrative
    assert NarrativeBuilder.generate_regression_narrative({**report, "model_type": ""}) == narrative


@pytest.mark.parametrize("alpha", [None, 0.5])
def test_ridge_handles_constant_target_and_predictor(regression_session, alpha):
    con = regression_session.get_duckdb_conn()
    con.execute("CREATE TABLE constants AS SELECT 0.1::DOUBLE AS y, 2.0::DOUBLE AS x FROM range(7)")
    report = run_spss_regression(regression_session.session_id, "constants", "y", ["x"], "ridge", alpha)
    assert report["r_squared"] == 1
    assert report["coefficients"][0]["unstandardized_B"] == pytest.approx(0.1)
    assert report["coefficients"][1] == {"variable": "x", "unstandardized_B": 0.0, "standardized_beta": 0.0}
    narrative = NarrativeBuilder.generate_regression_narrative(report)
    assert "显著" not in narrative
    if alpha is None:
        assert report["alpha"] is None
        assert report["alpha_selection"] == "not_applicable"
        assert "ridge_cv" not in report["formal_conclusion"]
        assert "「目标为常数，无需正则化选参」" in narrative
    else:
        assert report["alpha"] == alpha
        assert report["alpha_selection"] == "fixed"
        assert "手动指定" in narrative
        assert "无需正则化选参" not in narrative


@pytest.mark.parametrize("alpha", [0, -0.5, np.inf, -np.inf, np.nan])
def test_ridge_rejects_nonpositive_or_nonfinite_alpha(ridge_sample, alpha):
    params, _ = ridge_sample
    with pytest.raises(ValueError, match="finite and greater than 0"):
        run_spss_regression(**params, alpha=alpha)


def test_ridge_requires_predictors_and_two_complete_rows(ridge_sample, regression_session):
    params, _ = ridge_sample
    with pytest.raises(ValueError, match="at least 2 complete rows and 1 independent variable"):
        run_spss_regression(**(params | {"independent_vars": []}))
    regression_session.get_duckdb_conn().execute(
        "CREATE TABLE incomplete AS SELECT * FROM ridge_data WHERE y IS NULL "
        "UNION ALL SELECT * FROM (SELECT * FROM ridge_data WHERE y IS NOT NULL LIMIT 1)"
    )
    with pytest.raises(ValueError, match="at least 2 complete rows and 1 independent variable"):
        run_spss_regression(**(params | {"dataset_name": "incomplete"}))


def test_ridge_honors_regressor_and_cell_caps(ridge_sample, monkeypatch):
    from app.operators.spss import regression

    params, _ = ridge_sample
    with pytest.raises(ValueError, match="超过 40 列"):
        run_spss_regression(**(params | {"independent_vars": [f"x{i}" for i in range(41)]}))
    assert regression._MAX_CELLS == 5_000_000
    monkeypatch.setattr(regression, "_MAX_CELLS", 400)
    with pytest.raises(ValueError, match="扫描单元格超过"):
        run_spss_regression(**params)


def test_rest_and_mcp_regression_contracts(ridge_sample, monkeypatch):
    from fastapi.testclient import TestClient
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from app.config import settings
    from app.main import app
    from app.mcp_server import mcp

    params, _ = ridge_sample
    monkeypatch.setattr(settings, "API_KEYS", "test-key-12345")
    path = "/api/v1/tools/spss_regression"
    tool_name = "spss_regression_analysis"
    ols = params | {"model_type": "ols", "independent_vars": ["x1", "x2"]}
    logistic = params | {"model_type": "logistic", "dependent_var": "binary_y", "independent_vars": ["x1"]}
    cases = {
        "fixed": params | {"alpha": 1.25},
        "ridge_cv": params,
        "ols": ols,
        "logistic": logistic,
    }
    with TestClient(app, headers={"X-API-Key": "test-key-12345"}) as http:
        rest = {}
        for name, payload in cases.items():
            response = http.post(path, json=payload)
            assert response.status_code == 200, response.text
            rest[name] = response.json()
        invalid = http.post(path, json=params | {"alpha": 0})
        assert invalid.status_code == 422
        assert invalid.json()["detail"][0]["loc"] == ["body", "alpha"]
        missing_predictors = http.post(path, json=params | {"independent_vars": []})
        assert missing_predictors.status_code == 400
        assert "1 independent variable" in missing_predictors.json()["detail"]

    assert rest["fixed"]["statistics"]["alpha"] == 1.25
    assert rest["fixed"]["statistics"]["alpha_selection"] == "fixed"
    assert rest["ridge_cv"]["statistics"]["alpha_selection"] == "ridge_cv"
    assert "suggested_next" not in rest["ols"]["statistics"]
    assert "f_p_value" in rest["ols"]["statistics"]
    assert "多元线性回归模型诊断" in rest["ols"]["summary_text"]
    assert "llr_p_value" in rest["logistic"]["statistics"]
    assert "二元 Logistic 回归" in rest["logistic"]["summary_text"]

    async def check_mcp():
        async with Client(mcp) as client:
            tool = next(tool for tool in await client.list_tools() if tool.name == tool_name)
            assert "alpha" in tool.inputSchema["properties"]
            assert "alpha" not in tool.inputSchema["required"]
            for name, payload in cases.items():
                response = await client.call_tool(tool_name, payload)
                body = json.loads(response.content[0].text)
                assert body["status"] == rest[name]["status"] == "success"
                assert body["summary"] == rest[name]["summary_text"]
                assert without_timing(body["model_report"]) == without_timing(rest[name]["statistics"])
            with pytest.raises(ToolError, match="greater than 0"):
                await client.call_tool(tool_name, params | {"alpha": 0})

    asyncio.run(check_mcp())


# ---------------- audit fix round 1 ----------------

PATH = "/api/v1/tools/spss_regression"


def _make_table(session, name, **columns):
    session.get_duckdb_conn().register(name, pd.DataFrame(columns))
    return {"session_id": session.session_id, "dataset_name": name}


@pytest.fixture
def http_client(monkeypatch):
    from fastapi.testclient import TestClient
    from app.config import settings
    from app.main import app

    monkeypatch.setattr(settings, "API_KEYS", "test-key-12345")
    with TestClient(app, headers={"X-API-Key": "test-key-12345"}, raise_server_exceptions=False) as client:
        yield client


@pytest.mark.parametrize("literal", ["1e999", "NaN", "Infinity", "-Infinity"])
def test_rest_non_finite_alpha_is_422_not_500(http_client, literal):
    body = (
        '{"session_id":"s","dataset_name":"d","dependent_var":"y","independent_vars":["x"],'
        '"model_type":"ridge","alpha":%s}' % literal
    )
    response = http_client.post(PATH, content=body, headers={"Content-Type": "application/json"})
    assert response.status_code == 422, response.text
    detail = json.loads(response.text)["detail"]
    assert detail[0]["loc"] == ["body", "alpha"]


def test_ols_vif_is_centered_and_ignores_constant_offsets(regression_session):
    rng = np.random.default_rng(3)
    x1 = rng.normal(size=400)
    x2 = -0.1533 * x1 + np.sqrt(1 - 0.1533**2) * rng.normal(size=400)
    y = 1 + x1 + x2 + rng.normal(size=400)
    indep = ["x1", "x2"]
    for offset in (100.0, 1e12):
        name = "vif_off_100" if offset == 100.0 else "vif_off_1e12"
        base = _make_table(regression_session, name, y=y, x1=x1 + offset, x2=x2 + offset)
        report = run_spss_regression(**base, dependent_var="y", independent_vars=indep, model_type="ols")
        vif_report = report["multicollinearity_vif"]
        assert len(vif_report) == len(indep)
        vifs = [row["vif"] for row in vif_report]
        assert all(v is not None and 1.0 <= v < 1.3 for v in vifs), (offset, vifs)
        assert not any(row["multicollinearity_warning"] for row in vif_report)
        assert "suggested_next" not in report

    base = _make_table(regression_session, "vif_col", y=y, x1=x1 + 100, x2=x1 + 100 + rng.normal(scale=0.01, size=400))
    report = run_spss_regression(**base, dependent_var="y", independent_vars=indep, model_type="ols")
    vif_report = report["multicollinearity_vif"]
    assert len(vif_report) == len(indep)
    assert all(row["vif"] is not None and row["vif"] > 10 for row in vif_report)
    assert report["suggested_next"]["model_type"] == "ridge"


def test_small_alpha_keeps_full_precision_everywhere(ridge_sample):
    params, _ = ridge_sample
    report = run_spss_regression(**params, alpha=1e-7)
    assert report["alpha"] == 1e-7
    assert "alpha = 1e-07" in report["formal_conclusion"]
    assert "alpha=1e-07" in NarrativeBuilder.generate_regression_narrative(report)


def test_huge_constants_never_produce_nan(regression_session):
    n = 20
    i = np.arange(n, dtype=float)
    for name, columns, deps in [
        ("huge_x", {"y": i * 2 + 1, "x": np.full(n, 1e308), "z": i}, ["x", "z"]),
        ("huge_y", {"y": np.full(n, 1e308), "x": i, "z": np.full(n, 3.0)}, ["x", "z"]),
    ]:
        base = _make_table(regression_session, name, **columns)
        for alpha in (None, 0.5):
            report = run_spss_regression(**base, dependent_var="y", independent_vars=deps, model_type="ridge", alpha=alpha)
            json.dumps(report, allow_nan=False)
            values = [report["r_squared"]] + [
                v for row in report["coefficients"] for k, v in row.items() if k != "variable" and v is not None
            ]
            assert np.isfinite(values).all()
    assert report["coefficients"][0]["unstandardized_B"] == 1e308
    assert report["r_squared"] == 1
    assert all(row["unstandardized_B"] == 0 for row in report["coefficients"][1:])
    assert report["alpha"] == 0.5


def test_large_offset_features_reconstruct_predictions(regression_session):
    i = np.arange(200, dtype=float)
    rng = np.random.default_rng(5)
    x1 = 1e12 + 0.25 * i
    x2 = 1e12 + 0.5 * ((i * 7) % 13) + rng.normal(scale=0.01, size=200)
    y = 3 + 4 * (x1 - 1e12) - 2 * (x2 - 1e12)
    base = _make_table(regression_session, "offset", y=y, x1=x1, x2=x2)
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["x1", "x2"], model_type="ridge", alpha=1e-6)
    coefs = report["coefficients"]
    slopes = np.array([row["unstandardized_B"] for row in coefs[1:]])
    pred = coefs[0]["unstandardized_B"] + np.column_stack([x1, x2]) @ slopes
    assert np.abs(pred - y).max() < 1e-2
    np.testing.assert_allclose(slopes, [4, -2], rtol=1e-3)
    assert report["r_squared"] > 0.9999

    def shift_standardize(columns):
        scaled_cols = []
        for col in columns:
            shifted = col - col[0]
            z = shifted / np.abs(shifted).max()
            scaled_cols.append((z - z.mean()) / z.std())
        return np.column_stack(scaled_cols)

    scaled = shift_standardize([x1, x2])
    shifted_y = y - y[0]
    y_scale = np.abs(shifted_y).max()
    y_mean = y[0] + shifted_y.mean()
    reference = Ridge(alpha=1e-6).fit(scaled, (shifted_y - shifted_y.mean()) / y_scale)
    standardized_pred = reference.predict(scaled) * y_scale + y_mean
    relative = np.abs(pred - standardized_pred) / np.maximum(np.abs(standardized_pred), 1.0)
    assert float(np.max(relative)) < 1e-4

    caveat = next(
        item for item in report["evidence"]["caveats"]
        if "floating-point cancellation" in item and "large offset" in item
    )
    reported = float(re.search(r"relative error ([0-9]+(?:\.[0-9]+)?(?:[eE][+-]?\d+)?)", caveat).group(1))
    assert reported < 1e-4
    assert "Original-scale intercept and coefficients" in caveat


def test_perfect_collinearity_is_strict_json_on_rest_and_mcp(regression_session, http_client):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from app.mcp_server import mcp

    x = np.arange(50, dtype=float)
    rng = np.random.default_rng(1)
    base = _make_table(regression_session, "perfect", y=3 * x + rng.normal(size=50), a=x, b=2 * x, c=rng.normal(size=50))
    payload = base | {"dependent_var": "y", "independent_vars": ["a", "b", "c"], "model_type": "ols"}

    def no_constant(token):
        raise AssertionError(f"non-standard JSON constant {token}")

    response = http_client.post(PATH, json=payload)
    assert response.status_code == 200, response.text
    rest = json.loads(response.text, parse_constant=no_constant)["statistics"]
    json.dumps(rest, allow_nan=False)
    vif_report = rest["multicollinearity_vif"]
    assert len(vif_report) == len(payload["independent_vars"])
    by_name = {row["variable"]: row for row in vif_report}
    for name in ("a", "b"):
        row = by_name[name]
        assert row["vif"] is None
        assert row["vif_infinite"] is True
        assert row["multicollinearity_warning"] is True
    assert by_name["c"]["vif"] is not None
    assert by_name["c"].get("vif_infinite") is not True
    assert rest["suggested_next"]["tool"] == "spss_regression_analysis"
    assert rest["suggested_next"]["endpoint"] == PATH

    async def check_mcp():
        async with Client(mcp) as client:
            names = {tool.name for tool in await client.list_tools()}
            assert rest["suggested_next"]["tool"] in names
            response = await client.call_tool("spss_regression_analysis", payload)
            body = json.loads(response.content[0].text, parse_constant=no_constant)
            assert without_timing(body["model_report"]) == without_timing(rest)
            for model_type in ("ols", "logistic", "ridge"):
                with pytest.raises(ToolError, match="greater than 0"):
                    await client.call_tool("spss_regression_analysis", payload | {"model_type": model_type, "alpha": 0})

    asyncio.run(check_mcp())
    for model_type in ("ols", "logistic", "ridge"):
        assert http_client.post(PATH, json=payload | {"model_type": model_type, "alpha": 0}).status_code == 422


def test_perfect_collinearity_reports_null_vif_with_flags(regression_session):
    x = np.arange(30, dtype=float)
    base = _make_table(regression_session, "const_col", y=x**2, a=x, b=np.full(30, 5.0))
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["a", "b"], model_type="ols")
    json.dumps(report, allow_nan=False)
    vif_report = report["multicollinearity_vif"]
    assert len(vif_report) == 2
    by_name = {row["variable"]: row for row in vif_report}
    assert by_name["b"]["vif"] is None
    assert by_name["b"]["vif_infinite"] is True
    assert by_name["b"]["multicollinearity_warning"] is True
    assert by_name["a"]["vif"] is not None
    assert "suggested_next" in report


def _fake_count(sql, value):
    """Stand-in COUNT(*) result whose DataFrame carries the query's real nonce alias."""
    alias = re.search(r'AS "(__reg_cnt_\w+)"', sql).group(1)

    class CountResult:
        def df(self):
            return pd.DataFrame({alias: [value]})

    return CountResult()


def test_cell_cap_is_checked_by_count_before_materializing(ridge_sample, monkeypatch):
    from app.operators.spss import regression

    params, _ = ridge_sample
    monkeypatch.setattr(regression, "_MAX_CELLS", 400)
    seen = []

    class Spy:
        def __init__(self, con):
            self.con = con

        def execute(self, sql, *args):
            seen.append(sql)
            if "COUNT(*)" not in sql:
                raise AssertionError(f"table was materialized before the cap check: {sql}")
            return self.con.execute(sql, *args)

    session = SessionManager().get_session(params["session_id"])
    monkeypatch.setattr(session, "get_duckdb_conn", lambda real=session.get_duckdb_conn(): Spy(real))
    with pytest.raises(ValueError, match="扫描单元格超过"):
        run_spss_regression(**params)
    assert len(seen) == 1 and seen[0].startswith("SELECT COUNT(*)")


def test_cell_cap_limit_blocks_rows_added_after_count(regression_session, monkeypatch):
    from app.operators.spss import regression

    width = 3
    monkeypatch.setattr(regression, "_MAX_CELLS", 30)
    max_rows = regression._MAX_CELLS // width
    n = max_rows + 25
    values = np.arange(n, dtype=float)
    base = _make_table(regression_session, "grew_after_count", y=values, x1=values + 1.0, x2=values * 0.5)
    session = SessionManager().get_session(base["session_id"])
    real = session.get_duckdb_conn()
    fetched = []
    queries = []

    class Connection:
        def execute(self, sql, *args):
            queries.append(sql)
            if "COUNT(*)" in sql:
                return _fake_count(sql, 2)
            result = real.execute(sql, *args)

            class FrameResult:
                def df(self):
                    frame = result.df()
                    fetched.append(frame)
                    return frame

            return FrameResult()

    monkeypatch.setattr(session, "get_duckdb_conn", lambda: Connection())
    with pytest.raises(ValueError, match="扫描单元格超过"):
        run_spss_regression(**base, dependent_var="y", independent_vars=["x1", "x2"], model_type="ols")
    assert len(queries) == 2
    assert queries[0].startswith("SELECT COUNT(*)")
    assert f"LIMIT {max_rows + 1}" in queries[1]
    assert len(fetched) == 1
    assert len(fetched[0]) == max_rows + 1
    assert len(fetched[0]) < n


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_rows_scanned_uses_fetched_rows_when_count_is_stale(regression_session, model_type):
    rng = np.random.default_rng(7)
    n = 40
    x1, x2 = rng.normal(size=n), rng.normal(size=n)
    y = 2 * x1 - x2 + rng.normal(size=n)
    x2[:5] = np.nan
    base = _make_table(regression_session, "stale_count", y=y, x1=x1, x2=x2)
    session = SessionManager().get_session(base["session_id"])
    real = session.get_duckdb_conn()

    class Connection:
        def execute(self, sql, *args):
            if "COUNT(*)" in sql:
                return _fake_count(sql, 3)  # stale: far smaller than the 40 rows actually fetched
            return real.execute(sql, *args)

    session.get_duckdb_conn = lambda: Connection()
    res = run_spss_regression(**base, dependent_var="y", independent_vars=["x1", "x2"], model_type=model_type)
    assert res["nulls_dropped"] >= 0
    assert res["evidence"]["rows_scanned"] == n
    assert res["evidence"]["rows_scanned"] == res["rows_used"] + res["nulls_dropped"]
    assert res["rows_used"] == n - 5


@pytest.mark.parametrize("model_type", ["logistic", "ols"])
def test_constant_independent_column_does_not_break_fit(regression_session, model_type):
    rng = np.random.default_rng(11)
    n = 200
    x = rng.normal(size=n)
    if model_type == "logistic":
        y = (x + rng.normal(scale=0.8, size=n) > 0).astype(float)
    else:
        y = 3 * x + rng.normal(size=n)
    base = _make_table(regression_session, f"const_{model_type}", y=y, x=x, one=np.ones(n))
    res = run_spss_regression(**base, dependent_var="y", independent_vars=["x", "one"], model_type=model_type)
    assert res["rows_used"] == n
    assert {c["variable"] for c in res["coefficients"]} >= {"x", "one"}


@pytest.mark.parametrize("persistent", [False, True])
@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_count_and_select_survive_concurrent_register_on_main_connection(regression_session, model_type, persistent):
    rng = np.random.default_rng(3)
    n = 60
    x1, x2 = rng.normal(size=n), rng.normal(size=n)
    name = f"cursor_iso_{int(persistent)}"
    base = _make_table(regression_session, name, y=2 * x1 - x2 + rng.normal(size=n), x1=x1, x2=x2)
    session = SessionManager().get_session(base["session_id"])
    real = session.get_duckdb_conn()
    if persistent:  # cursor-visible table: exercises the independent-cursor path
        real.execute(f"CREATE TABLE persisted AS SELECT * FROM {name}")
        real.unregister(name)
        base["dataset_name"] = "persisted"
    interleaved = []

    def interfere():
        if interleaved:
            return
        interleaved.append(1)
        real.register("late_table", pd.DataFrame({"v": [1.0]}))
        real.execute("SELECT 1").fetchone()

    class Result:
        def __init__(self, inner, hook):
            self.inner, self.hook = inner, hook

        def df(self):
            if self.hook:
                self.hook()
            return self.inner.df()

    class Handle:
        def __init__(self, target):
            self.target = target

        def execute(self, sql, *args):
            return Result(self.target.execute(sql, *args), interfere if "COUNT(*)" in sql else None)

        def cursor(self):
            return Handle(self.target.cursor())

        def close(self):
            self.target.close()

    session.get_duckdb_conn = lambda: Handle(real)
    res = run_spss_regression(**base, dependent_var="y", independent_vars=["x1", "x2"], model_type=model_type)
    assert interleaved == [1]
    assert res["rows_used"] == n
    assert res["evidence"]["rows_scanned"] == n


def _near_collinear_table(session, name, x2_fn):
    x = np.tile([-1.0, -1.0, 1.0, 1.0], 20)
    z = np.tile([-1.0, 1.0, -1.0, 1.0], 20)
    rng = np.random.default_rng(5)
    y = x + 0.5 * z + rng.normal(scale=0.1, size=x.size)
    return _make_table(session, name, y=y, x=x, x2=x2_fn(x, z))


def test_full_rank_near_collinearity_keeps_finite_vif(regression_session):
    base = _near_collinear_table(regression_session, "near_collinear", lambda x, z: x + 1e-7 * z)
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["x", "x2"], model_type="ols")
    json.dumps(report, allow_nan=False)
    for row in report["multicollinearity_vif"]:
        assert row["vif"] is not None and 1e13 < row["vif"] < 1e15
        assert row["multicollinearity_warning"] is True
        assert row.get("vif_infinite") is not True


@pytest.mark.parametrize("x2_fn", [lambda x, z: 2 * x + 5, lambda x, z: x + 1e12])
def test_exact_collinearity_still_reports_infinite_vif(regression_session, x2_fn):
    base = _near_collinear_table(regression_session, f"exact_{id(x2_fn)}", x2_fn)
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["x", "x2"], model_type="ols")
    rows = {row["variable"]: row for row in report["multicollinearity_vif"]}
    assert rows["x2"]["vif"] is None
    assert rows["x2"]["vif_infinite"] is True
    assert rows["x2"]["multicollinearity_warning"] is True


def test_ols_zero_residual_df_summary_does_not_fabricate_p_value(regression_session, http_client):
    base = _make_table(regression_session, "zero_df", x=[0.0, 1.0], y=[1.0, 4.0])
    payload = base | {"dependent_var": "y", "independent_vars": ["x"], "model_type": "ols"}
    response = http_client.post("/api/v1/tools/spss_regression", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["statistics"]["f_p_value"] is None
    text = body["summary_text"]
    for forbidden in ("1.0000e+00", "不显著", "显著有效"):
        assert forbidden not in text
    assert "F 检验 p 值不可计算" in text


def test_logistic_missing_p_values_are_reported_as_not_computable():
    text = NarrativeBuilder.generate_regression_narrative(
        {"model_type": "logistic", "pseudo_r_squared": None, "llr_p_value": None, "coefficients": []}
    )
    assert "不可计算" in text
    for forbidden in ("1.0000e+00", "0.0000", "不显著", "显著有效"):
        assert forbidden not in text


def _slope_of(report, name="x"):
    key = "unstandardized_B"
    return next(c[key] for c in report["coefficients"] if c["variable"] == name)


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
@pytest.mark.parametrize("via", ["register_dataset", "con_register"])
def test_registered_view_shadows_same_named_persistent_table(regression_session, model_type, via):
    import pyarrow as pa

    x = np.arange(30, dtype=float)
    con = regression_session.get_duckdb_conn()
    name = f"dup_{via}"
    # Persistent table has slope -3; the registered view has slope +2. The view must win.
    con.execute(f"CREATE TABLE {name} AS SELECT * FROM (SELECT i::DOUBLE AS x, -3.0 * i + 1 AS y FROM range(30) t(i))")
    good = pd.DataFrame({"x": x, "y": 2.0 * x + 5.0 + np.sin(x)})
    if via == "register_dataset":
        regression_session.register_dataset(name, pa.Table.from_pandas(good))
    else:
        con.register(name, good)
    report = run_spss_regression(
        session_id=regression_session.session_id, dataset_name=name, dependent_var="y",
        independent_vars=["x"], model_type=model_type, alpha=1e-6 if model_type == "ridge" else None,
    )
    assert 1.9 < _slope_of(report) < 2.1
    assert report["rows_used"] == 30


def test_scan_holds_session_lock_and_retries_none_result(regression_session):
    import threading
    import time
    from app.operators.spss import regression

    base = _make_table(regression_session, "lock_scan", y=np.arange(20.0) * 2, x=np.arange(20.0))
    session = SessionManager().get_session(base["session_id"])
    params = base | {"dependent_var": "y", "independent_vars": ["x"], "model_type": "ols"}

    done = threading.Event()
    errors = []

    def worker():
        try:
            run_spss_regression(**params)
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)
        finally:
            done.set()

    with session._lock:
        thread = threading.Thread(target=worker)
        thread.start()
        time.sleep(0.3)
        assert not done.is_set()  # the scan waits for register_dataset/run_duckdb_sql
    thread.join(timeout=10)
    assert done.is_set() and not errors

    real = session.get_duckdb_conn()
    calls = {"df": 0}

    class Handle:
        def execute(self, sql, *args):
            result = real.execute(sql, *args)
            if "COUNT(*)" in sql:
                return result

            class Frame:
                def df(self_inner):
                    calls["df"] += 1
                    return None if calls["df"] == 1 else result.df()

            return Frame()

    session.get_duckdb_conn = lambda: Handle()
    report = run_spss_regression(**params)
    assert calls["df"] == 2
    assert report["rows_used"] == 20
    assert regression._SCAN_RETRIES >= 2


def _collinear_report(session, name, build, independent):
    x = np.tile([-1.0, -1.0, 1.0, 1.0], 20)
    z = np.tile([-1.0, 1.0, -1.0, 1.0], 20)
    cols = build(x, z)
    y = x + 0.5 * z + np.random.default_rng(5).normal(scale=0.1, size=x.size)
    base = _make_table(session, name, y=y, **cols)
    report = run_spss_regression(**base, dependent_var="y", independent_vars=independent, model_type="ols")
    return {row["variable"]: row for row in report["multicollinearity_vif"]}


def test_rank_deficient_three_columns_are_all_infinite_vif(regression_session):
    rows = _collinear_report(
        regression_session, "rank3", lambda x, z: {"x": x, "z": z, "x2": x + 2.0 ** -30 * z}, ["x", "z", "x2"]
    )
    for name in ("x", "z", "x2"):
        assert rows[name]["vif"] is None
        assert rows[name]["vif_infinite"] is True
        assert rows[name]["multicollinearity_warning"] is True


def test_rank_deficient_group_leaves_independent_column_finite(regression_session):
    rng = np.random.default_rng(9)
    rows = _collinear_report(
        regression_session, "rank4",
        lambda x, z: {"x": x, "z": z, "x2": x + 2.0 ** -30 * z, "w": rng.normal(size=x.size)},
        ["x", "z", "x2", "w"],
    )
    for name in ("x", "z", "x2"):
        assert rows[name]["vif"] is None and rows[name]["vif_infinite"] is True
    assert rows["w"]["vif"] is not None and rows["w"]["vif"] < 10
    assert rows["w"].get("vif_infinite") is not True


def test_zero_df_formal_conclusion_has_no_nan_or_significance_claim(regression_session, http_client):
    base = _make_table(regression_session, "zero_df_fc", x=[0.0, 1.0], y=[1.0, 4.0])
    payload = base | {"dependent_var": "y", "independent_vars": ["x"], "model_type": "ols"}
    response = http_client.post("/api/v1/tools/spss_regression", json=payload)
    assert response.status_code == 200, response.text
    body = response.json()
    for text in (body["summary_text"], body["statistics"]["formal_conclusion"]):
        for forbidden in ("nan", "NaN", "不显著", "显著有效", "not statistically", "statistically significant"):
            assert forbidden not in text
    assert "不可计算" in body["statistics"]["formal_conclusion"]


@pytest.mark.parametrize("r2", [None, float("nan"), float("inf")])
def test_ridge_narrative_marks_non_finite_r_squared_not_computable(r2):
    for extra in ({"alpha": 1.0, "alpha_selection": "fixed"}, {"alpha": None, "alpha_selection": "not_applicable"},
                  {"alpha": float("nan"), "alpha_selection": "fixed"}):
        text = NarrativeBuilder.generate_regression_narrative(
            {"model_type": "Ridge Regression", "inference": "not_provided", "r_squared": r2, **extra}
        )
        assert "不可计算" in text
        for forbidden in ("0.0000", "nan", "inf"):
            assert forbidden not in text


def test_ridge_huge_target_scales_without_overflow(regression_session):
    x = np.array([0.0, 1, 1, 1, 1, 1, 1, 1])
    base = _make_table(regression_session, "huge_y", x=x, y=1e308 * x)
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["x"], model_type="ridge", alpha=1.0)
    json.dumps(report, allow_nan=False)
    intercept = report["coefficients"][0]["unstandardized_B"]
    slope = _slope_of(report)
    assert np.isfinite(intercept) and np.isfinite(slope)
    assert np.isfinite(intercept + slope)


# ---------------- focused fix: shadowing, case variants, nonce isolation, Ridge prediction ----------------

def _line_frame(n, slope, intercept=3.0):
    x = np.arange(n, dtype=float)
    return pd.DataFrame({"x": x, "y": slope * x + intercept + 0.1 * np.sin(x)})


def _ridge_or_ols(session, name, model_type):
    return run_spss_regression(
        session_id=session.session_id, dataset_name=name, dependent_var="y",
        independent_vars=["x"], model_type=model_type, alpha=1e-6 if model_type == "ridge" else None,
    )


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_temp_table_shadows_same_named_persistent_table(regression_session, model_type):
    con = regression_session.get_duckdb_conn()
    con.register("_persisted_src", _line_frame(8, -3.0))
    con.register("_temp_src", _line_frame(5, 2.0))
    con.execute("CREATE TABLE shadowed AS SELECT * FROM _persisted_src")
    con.execute("CREATE TEMP TABLE shadowed AS SELECT * FROM _temp_src")
    report = _ridge_or_ols(regression_session, "Shadowed", model_type)
    assert report["rows_used"] == 5
    assert 1.8 < _slope_of(report) < 2.2


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_case_variant_registration_latest_wins(regression_session, model_type):
    import pyarrow as pa

    def register(name, slope):
        regression_session.register_dataset(name, pa.Table.from_pandas(_line_frame(12, slope)))

    register("CaseFold", 2.0)
    register("casefold", -7.0)
    assert -7.2 < _slope_of(_ridge_or_ols(regression_session, "CaseFold", model_type)) < -6.8
    register("CaseFold", 5.0)
    for name in ("casefold", "CaseFold"):
        assert 4.8 < _slope_of(_ridge_or_ols(regression_session, name, model_type)) < 5.2


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_nonce_aliases_reject_foreign_result_from_interleaved_query(regression_session, model_type):
    con = regression_session.get_duckdb_conn()
    con.register("mine", _line_frame(8, 2.0))
    con.register("foreign_t", _line_frame(12, -7.0))
    session = SessionManager().get_session(regression_session.session_id)
    injected = {"count": 0, "data": 0}

    class Handle:
        def execute(self, sql, *args):
            if "__reg_cnt_" in sql and not injected["count"]:
                injected["count"] += 1
                con.execute(sql)
                return con.execute('SELECT COUNT(*) AS n FROM foreign_t')  # unlocked foreign query
            if "LIMIT" in sql and not injected["data"]:
                injected["data"] += 1
                con.execute(sql)
                return con.execute("SELECT x, y FROM foreign_t")
            return con.execute(sql, *args)

        def cursor(self):
            return con.cursor()

    session.get_duckdb_conn = lambda: Handle()
    report = _ridge_or_ols(regression_session, "mine", model_type)
    assert injected == {"count": 1, "data": 1}
    assert report["rows_used"] == 8
    assert 1.8 < _slope_of(report) < 2.2


def test_exhausted_scan_retries_raise_instead_of_returning_foreign_rows(regression_session):
    con = regression_session.get_duckdb_conn()
    con.register("mine2", _line_frame(8, 2.0))
    con.register("foreign_t2", _line_frame(12, -7.0))
    session = SessionManager().get_session(regression_session.session_id)

    class Handle:
        def execute(self, sql, *args):
            if "LIMIT" in sql:
                con.execute(sql)
                return con.execute("SELECT x, y FROM foreign_t2")
            return con.execute(sql, *args)

    session.get_duckdb_conn = lambda: Handle()
    with pytest.raises(RuntimeError, match="Concurrent session query interrupted"):
        _ridge_or_ols(regression_session, "mine2", "ols")


def test_ridge_original_scale_overflow_is_rejected_on_rest_and_mcp(regression_session, http_client):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from app.mcp_server import mcp

    base = _make_table(regression_session, "ridge_overflow", x=[-1.0, 0.0, 1.0], y=[-1.7e308, 1.7e308, 1.7e308])
    payload = base | {"dependent_var": "y", "independent_vars": ["x"], "model_type": "ridge", "alpha": 0.1}
    with pytest.raises(ValueError, match="not numerically representable"):
        run_spss_regression(**payload)
    response = http_client.post(PATH, json=payload)
    assert response.status_code == 400, response.text

    async def check_mcp():
        async with Client(mcp) as client:
            with pytest.raises(ToolError, match="not numerically representable"):
                await client.call_tool("spss_regression_analysis", payload)

    asyncio.run(check_mcp())


# ---------------- focused fix round 2 ----------------

def _shadow_pair(session):
    con = session.get_duckdb_conn()
    con.register("_persisted_src", _line_frame(8, -3.0))
    con.register("_temp_src", _line_frame(5, 2.0))
    con.execute("CREATE TABLE Shadowed AS SELECT * FROM _persisted_src")
    con.execute("CREATE TEMP TABLE Shadowed AS SELECT * FROM _temp_src")
    return con


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
@pytest.mark.parametrize(
    "name, rows, slope",
    [
        ("Shadowed", 5, 2.0), ("main.Shadowed", 5, 2.0), ("temp.Shadowed", 5, 2.0),
        ("temp.main.Shadowed", 5, 2.0), ("memory.main.Shadowed", 8, -3.0),
    ],
)
def test_qualified_names_resolve_temp_first_except_explicit_catalog(regression_session, model_type, name, rows, slope):
    _shadow_pair(regression_session)
    report = _ridge_or_ols(regression_session, name, model_type)
    assert report["rows_used"] == rows
    assert abs(_slope_of(report) - slope) < 0.2


class _Interposer:
    """Shared-connection stand-in: `hook(sql)` may return a foreign SQL/result run after ours."""

    def __init__(self, con, hook):
        self.con, self.hook = con, hook

    def execute(self, sql, *args):
        foreign = self.hook(sql)
        result = self.con.execute(sql, *args)
        if foreign is None:
            return result
        return self.con.execute(foreign) if isinstance(foreign, str) else foreign

    def cursor(self):
        return self.con.cursor()


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_catalog_probe_is_nonce_checked_and_never_misroutes_to_persistent_table(regression_session, model_type):
    con = _shadow_pair(regression_session)
    session = SessionManager().get_session(regression_session.session_id)
    injected = []

    def hook(sql):
        if "__reg_cat_" in sql and len(injected) < 2:
            injected.append(sql)
            return "SELECT 'unrelated' AS view_name"
        return None

    session.get_duckdb_conn = lambda: _Interposer(con, hook)
    report = _ridge_or_ols(regression_session, "Shadowed", model_type)
    assert len(injected) == 2
    assert report["rows_used"] == 5 and abs(_slope_of(report) - 2.0) < 0.2


def test_exhausted_catalog_probe_fails_safe_to_shared_connection(regression_session):
    con = _shadow_pair(regression_session)
    session = SessionManager().get_session(regression_session.session_id)
    seen = {"foreign": 0}

    def hook(sql):
        if "duckdb_views()" in sql and "__reg_cat_" in sql:
            seen["foreign"] += 1
            return "SELECT 1 AS other"
        return None

    session.get_duckdb_conn = lambda: _Interposer(con, hook)
    report = _ridge_or_ols(regression_session, "Shadowed", "ols")
    assert seen["foreign"] >= 5
    assert report["rows_used"] == 5 and abs(_slope_of(report) - 2.0) < 0.2


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_count_is_nonce_checked_even_when_description_is_missing(regression_session, model_type):
    con = regression_session.get_duckdb_conn()
    con.register("count_probe", _line_frame(5, 2.0))
    session = SessionManager().get_session(regression_session.session_id)
    injected = []

    class Foreign:
        description = None  # a concurrent query cleared the description and returned 3M rows

        def fetchone(self):
            return (3_000_000,)

        def df(self):
            return pd.DataFrame({"n": [3_000_000]})

    def hook(sql):
        if "__reg_cnt_" in sql and not injected:
            injected.append(sql)
            return Foreign()
        return None

    session.get_duckdb_conn = lambda: _Interposer(con, hook)
    report = _ridge_or_ols(regression_session, "count_probe", model_type)
    assert len(injected) == 1
    assert report["rows_used"] == 5


def test_rest_returns_503_with_retry_after_when_concurrent_scan_retries_are_exhausted(regression_session, http_client):
    con = regression_session.get_duckdb_conn()
    con.register("busy_t", _line_frame(8, 2.0))
    session = SessionManager().get_session(regression_session.session_id)

    def hook(sql):
        return "SELECT x, y FROM busy_t" if "LIMIT" in sql else None

    session.get_duckdb_conn = lambda: _Interposer(con, hook)
    payload = {"session_id": regression_session.session_id, "dataset_name": "busy_t", "dependent_var": "y",
               "independent_vars": ["x"], "model_type": "ols"}
    response = http_client.post(PATH, json=payload)
    assert response.status_code == 503, response.text
    assert response.headers["retry-after"] == "1"
    assert "Concurrent session query interrupted" in response.json()["detail"]


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_case_variant_latest_wins_with_frozen_clock(regression_session, model_type, monkeypatch):
    import pyarrow as pa
    import time

    monkeypatch.setattr(time, "time", lambda: 1_700_000_000.0)

    def register(name, slope):
        regression_session.register_dataset(name, pa.Table.from_pandas(_line_frame(12, slope)))

    register("CaseFold", 2.0)
    register("casefold", -7.0)
    register("CaseFold", 5.0)
    for name in ("CaseFold", "casefold", "main.CaseFold"):
        assert 4.8 < _slope_of(_ridge_or_ols(regression_session, name, model_type)) < 5.2, name


@pytest.mark.parametrize("model_type", ["ols", "ridge"])
def test_dependent_variable_may_also_be_the_only_predictor(regression_session, http_client, model_type):
    base = _make_table(regression_session, "y_on_y", y=np.arange(12.0) + np.sin(np.arange(12.0)))
    payload = base | {"dependent_var": "y", "independent_vars": ["y"], "model_type": model_type}
    if model_type == "ridge":
        payload["alpha"] = 1.0
    response = http_client.post(PATH, json=payload)
    assert response.status_code == 200, response.text


def test_ridge_coefficient_underflow_is_rejected_on_rest_and_mcp(regression_session, http_client):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from app.mcp_server import mcp

    base = _make_table(regression_session, "ridge_underflow", x=[-1e200, 0.0, 1e200], y=[-1e-150, 0.0, 1e-150])
    payload = base | {"dependent_var": "y", "independent_vars": ["x"], "model_type": "ridge", "alpha": 0.1}
    response = http_client.post(PATH, json=payload)
    assert response.status_code == 400, response.text
    assert "not numerically representable" in response.text

    async def check_mcp():
        async with Client(mcp) as client:
            with pytest.raises(ToolError, match="not numerically representable"):
                await client.call_tool("spss_regression_analysis", payload)

    asyncio.run(check_mcp())


def test_ridge_tiny_but_representable_target_still_fits(regression_session):
    base = _make_table(regression_session, "tiny_y", x=[1.0, 2.0, 3.0], y=[1e-6, 2e-6, 3e-6])
    report = run_spss_regression(**base, dependent_var="y", independent_vars=["x"], model_type="ridge", alpha=1e-6)
    assert abs(_slope_of(report) - 1e-6) < 1e-9
