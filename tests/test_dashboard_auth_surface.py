"""Dashboard API key header and the six generic analyze entries."""

import json
import re
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
KEY = "test-key-12345"
WRONG = "wrong-key-00000"
DASHBOARD = ROOT / "app/web/static/dashboard.js"
HTML = ROOT / "app/web/templates/dashboard.html"
INGEST = ROOT / "app/web/static/sections/ingest.js"
ANALYZE = ROOT / "app/web/static/sections/analyze.js"

PATHS = [
    "/api/v1/tools/sql",
    "/api/v1/tools/correlation",
    "/api/v1/tools/pivot",
    "/api/v1/tools/clustering",
    "/api/v1/tools/rfm",
    "/api/v1/insights/discover",
]

HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const file = process.argv[1];
const sessionState = {};
const localState = {};
const localWrites = [];
const sessionWrites = [];
const leaks = [];
const inputs = {
  'session-id': { value: '' },
  'api-key': {
    value: '',
    listeners: {},
    addEventListener(type, fn) { this.listeners[type] = fn; },
  },
};
function storage(state, writes) {
  return {
    getItem(key) {
      return Object.prototype.hasOwnProperty.call(state, key) ? state[key] : null;
    },
    setItem(key, value) {
      writes.push(key);
      state[key] = String(value);
    },
  };
}
const fetches = [];
const box = { spec: { ok: true, status: 200, body: { status: 'success' }, headers: {} } };
const context = {
  URLSearchParams,
  FormData: globalThis.FormData,
  location: {
    search: '?session_id=from-url_42&dataset=hot_items&api_key=leaked-key',
    hash: '#api_key=hash-key',
    pathname: '/dashboard',
  },
  history: { replaceState() {} },
  localStorage: storage(localState, localWrites),
  sessionStorage: storage(sessionState, sessionWrites),
  document: {
    readyState: 'loading',
    getElementById(id) { return inputs[id] || null; },
    addEventListener() {},
    createElement() { return {}; },
    head: { appendChild() {} },
  },
  window: {},
  console: {
    log(...args) { leaks.push(args.map((item) => String(item)).join(' ')); },
    error(...args) { process.stderr.write(args.join(' ') + '\n'); },
  },
  process,
  fetches,
  inputs,
  sessionState,
  localState,
  localWrites,
  leaks,
  box,
  fetch(url, init) {
    fetches.push({
      url,
      method: init && init.method,
      headers: Object.assign({}, init && init.headers),
    });
    const spec = box.spec;
    return Promise.resolve({
      ok: spec.ok,
      status: spec.status,
      headers: {
        get(name) { return (spec.headers && spec.headers[name]) || null; },
      },
      text: async () => JSON.stringify(spec.body == null ? {} : spec.body),
    });
  },
};
vm.runInNewContext(fs.readFileSync(file, 'utf8'), context, { filename: file });
const driver = `
(async function () {
  const report = {};
  restoreSession();
  restoreApiKey();
  report.ignoredUrl = inputs['api-key'].value === '' && sessionState['das.api_key'] == null;
  report.sessionFromUrl = inputs['session-id'].value === 'from-url_42';
  sessionState['das.api_key'] = 'saved-key';
  restoreApiKey();
  report.restoredFromSession = inputs['api-key'].value === 'saved-key';
  report.notFromUrl = inputs['api-key'].value !== 'leaked-key' && inputs['api-key'].value !== 'hash-key';
  bindApiKey();
  inputs['api-key'].value = '  test-key-12345  ';
  inputs['api-key'].listeners.input();
  report.storedInSession = sessionState['das.api_key'] === 'test-key-12345';
  report.notInLocal = localState['das.api_key'] == null && !localWrites.includes('das.api_key');
  const bare = authHeaders();
  report.headerWhenSet = bare['X-API-Key'] === 'test-key-12345' && !Object.prototype.hasOwnProperty.call(bare, 'Content-Type');
  const extra = authHeaders({ Accept: 'text/plain' });
  report.extraKeepsOwnHeaders = extra.Accept === 'text/plain' && extra['X-API-Key'] === 'test-key-12345' && !Object.prototype.hasOwnProperty.call(extra, 'Content-Type');
  inputs['api-key'].value = '   ';
  inputs['api-key'].listeners.input();
  const empty = authHeaders();
  report.noHeaderWhenEmpty = !Object.prototype.hasOwnProperty.call(empty, 'X-API-Key') && !Object.prototype.hasOwnProperty.call(empty, 'Content-Type');
  await api('/tools/sql', { method: 'POST', body: { sql_query: 'select 1' } });
  const noKeyJson = fetches[fetches.length - 1];
  report.jsonOmitsKey = noKeyJson.headers['Content-Type'] === 'application/json' && !Object.prototype.hasOwnProperty.call(noKeyJson.headers, 'X-API-Key');
  inputs['api-key'].value = 'test-key-12345';
  inputs['api-key'].listeners.input();
  await api('/tools/sql', { method: 'POST', body: { sql_query: 'select 1' } });
  const withKeyJson = fetches[fetches.length - 1];
  report.jsonSendsKey = withKeyJson.url === '/api/v1/tools/sql' && withKeyJson.headers['X-API-Key'] === 'test-key-12345' && withKeyJson.headers['Content-Type'] === 'application/json';
  const fd = new FormData();
  fd.append('file', 'a,b\\n1,2\\n');
  await api('/import/file', { method: 'POST', body: fd });
  const upload = fetches[fetches.length - 1];
  report.formData = upload.url === '/api/v1/import/file' && upload.headers['X-API-Key'] === 'test-key-12345' && !Object.prototype.hasOwnProperty.call(upload.headers, 'Content-Type');
  box.spec = { ok: false, status: 401, body: { detail: 'Missing X-API-Key header', request_id: 'rid-401' }, headers: {} };
  let err401 = null;
  try { await api('/tools/sql', { method: 'POST', body: { sql_query: 'select 1' } }); }
  catch (err) { err401 = { message: err.message, status: err.status, detail: err.detail, request_id: err.request_id }; }
  report.err401 = err401;
  box.spec = { ok: false, status: 403, body: { detail: 'Invalid API key' }, headers: { 'X-Request-ID': 'rid-403' } };
  let err403 = null;
  try { await api('/tools/sql', { method: 'POST', body: { sql_query: 'select 1' } }); }
  catch (err) { err403 = { message: err.message, status: err.status, detail: err.detail, request_id: err.request_id }; }
  report.err403 = err403;
  const ctx = makeCtx({ id: 'sql' });
  report.ctxAuth = ctx.authHeaders === authHeaders;
  report.windowAuth = window.DashboardAuth.getApiKey === apiKey && window.DashboardAuth.authHeaders === authHeaders && window.DashboardAuth.getApiKey() === 'test-key-12345';
  const previousGet = document.getElementById;
  sessionStorage = {
    getItem() { throw new Error('private'); },
    setItem() { throw new Error('private'); },
  };
  document.getElementById = function () { return null; };
  let privateThrew = false;
  try {
    restoreApiKey();
    bindApiKey();
    apiKey();
  } catch (err) {
    privateThrew = true;
  }
  document.getElementById = previousGet;
  inputs['api-key'].value = 'temp-key';
  bindApiKey();
  let writeThrew = false;
  try { inputs['api-key'].listeners.input(); } catch (err) { writeThrew = true; }
  report.privateMode = privateThrew === false && writeThrew === false && apiKey() === 'temp-key';
  report.noConsoleLeak = leaks.length === 0;
  process.stdout.write(JSON.stringify(report));
})().catch(function (err) {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
`;
vm.runInNewContext(driver, context, { filename: 'dashboard-auth-driver.js' });
"""


def _sales_csv() -> bytes:
    lines = ["user_id,order_date,region,amount,qty"]
    regions = ("east", "west", "north", "south")
    for i in range(30):
        lines.append(
            f"u{i % 8},2024-01-{(i % 27) + 1:02d},{regions[i % 4]},{20 + i * 3},{1 + (i % 5)}"
        )
    return ("\n".join(lines) + "\n").encode()


def test_api_key_gates_sql_upload_and_six_tools():
    original = settings.API_KEYS
    settings.API_KEYS = KEY
    upload = Path("data/uploads/p0a_auth_surface.csv")
    try:
        with TestClient(app) as client:
            sql_body = {"session_id": "p0a-auth-surface", "sql_query": "SELECT 1 AS n", "limit": 5}
            files = {"file": ("p0a_auth_surface.csv", _sales_csv(), "text/csv")}
            form = {"dataset_name": "sales", "session_id": "p0a-auth-surface"}
            assert client.post("/api/v1/tools/sql", json=sql_body).status_code == 401
            assert client.post("/api/v1/import/file", files=files, data=form).status_code == 401
            assert client.post(
                "/api/v1/tools/sql", json=sql_body, headers={"X-API-Key": WRONG}
            ).status_code == 403
            assert client.post(
                "/api/v1/import/file", files=files, data=form, headers={"X-API-Key": WRONG}
            ).status_code == 403

            loaded = client.post("/api/v1/import/file", files=files, data=form, headers={"X-API-Key": KEY})
            assert loaded.status_code == 200, loaded.text
            assert loaded.json()["status"] == "success"
            session_id = loaded.json()["session_id"]
            headers = {"X-API-Key": KEY}
            calls = [
                ("/api/v1/tools/sql", {
                    "session_id": session_id,
                    "sql_query": "SELECT region, SUM(amount) AS amount FROM sales GROUP BY region",
                    "limit": 20,
                }),
                ("/api/v1/tools/correlation", {
                    "session_id": session_id,
                    "dataset_name": "sales",
                    "columns": ["amount", "qty"],
                    "method": "pearson",
                }),
                ("/api/v1/tools/pivot", {
                    "session_id": session_id,
                    "dataset_name": "sales",
                    "rows": ["region"],
                    "columns": "user_id",
                    "values": "amount",
                    "agg_func": "SUM",
                    "limit": 20,
                }),
                ("/api/v1/tools/clustering", {
                    "session_id": session_id,
                    "dataset_name": "sales",
                    "feature_cols": ["amount", "qty"],
                    "n_clusters": 2,
                }),
                ("/api/v1/tools/rfm", {
                    "session_id": session_id,
                    "dataset_name": "sales",
                    "user_col": "user_id",
                    "date_col": "order_date",
                    "amount_col": "amount",
                }),
                ("/api/v1/insights/discover", {
                    "session_id": session_id,
                    "dataset_name": "sales",
                    "intent": "趋势",
                    "target_metric": "amount",
                    "category_col": "region",
                    "time_col": "order_date",
                    "max_insights": 4,
                }),
            ]
            assert [path for path, _body in calls] == PATHS
            for path, body in calls:
                res = client.post(path, json=body, headers=headers)
                assert res.status_code == 200, path + " " + res.text
    finally:
        settings.API_KEYS = original
        if upload.exists():
            upload.unlink()


def test_dashboard_js_api_key_behavior():
    result = subprocess.run(
        ["node", "-e", HARNESS, str(DASHBOARD)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["ignoredUrl"] is True
    assert report["sessionFromUrl"] is True
    assert report["restoredFromSession"] is True
    assert report["notFromUrl"] is True
    assert report["storedInSession"] is True
    assert report["notInLocal"] is True
    assert report["headerWhenSet"] is True
    assert report["extraKeepsOwnHeaders"] is True
    assert report["noHeaderWhenEmpty"] is True
    assert report["jsonOmitsKey"] is True
    assert report["jsonSendsKey"] is True
    assert report["formData"] is True
    assert report["err401"] == {
        "message": "需要 API Key（401）：请在顶栏输入 API Key 后重试",
        "status": 401,
        "detail": "Missing X-API-Key header",
        "request_id": "rid-401",
    }
    assert report["err403"] == {
        "message": "API Key 无效（403）：请检查顶栏输入的 API Key 是否正确",
        "status": 403,
        "detail": "Invalid API key",
        "request_id": "rid-403",
    }
    assert report["ctxAuth"] is True
    assert report["windowAuth"] is True
    assert report["privateMode"] is True
    assert report["noConsoleLeak"] is True


def test_static_auth_and_analyze_contract():
    html = HTML.read_text(encoding="utf-8")
    shell = DASHBOARD.read_text(encoding="utf-8")
    ingest = INGEST.read_text(encoding="utf-8")
    analyze = ANALYZE.read_text(encoding="utf-8")
    assert 'id="api-key"' in html
    assert 'class="api-key-field"' in html
    assert not re.search(r"<script\b(?![^>]*\bsrc\s*=)[^>]*>", html, flags=re.I)
    assert 'fetch("/api/v1/import/file"' not in ingest
    assert "fetch('/api/v1/import/file'" not in ingest
    assert 'ctx.api("/import/file"' in ingest
    for path in PATHS:
        assert path in analyze
    sql_block = analyze.split("id: 'sql'", 1)[1].split("id: 'correlation'", 1)[0]
    assert "requiresDataset: false" in sql_block
    assert "dataset_name" not in sql_block
    assert "requiresDataset !== false" in analyze
    assert "function paintDiscover(" in analyze
    assert "narrative.headline" in analyze
    assert "insight_graph" in analyze
    assert "ranking_method" in analyze
    assert "ranking_caveat" in analyze
    assert "查看完整响应与依据" in analyze
    assert "function init() {\n  restoreSession();\n  bindSession();\n  restoreApiKey();\n  bindApiKey();" in shell
    assert "console.log" not in shell
    restore = shell.split("function restoreApiKey()", 1)[1].split("function bindApiKey()", 1)[0]
    assert "location" not in restore
    assert "URLSearchParams" not in restore
    assert "localStorage" not in restore
    for match in re.finditer(r"localStorage\.(?:get|set)Item\(([^)]*)\)", shell):
        assert "api" not in match.group(1).lower()
        assert "API_KEY" not in match.group(1)
