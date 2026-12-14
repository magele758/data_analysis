"""Dashboard assets and API URLs behind a reverse-proxy subpath prefix.

The CGW proxy exposes the app at /aipaas-cgw/ai-data-insight/ and strips that
prefix before uvicorn. HTML and CSS must use paths relative to that URL, and
dashboard.js must prefix /api/v1 and /static from location.pathname.
"""

import json
import re
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "app/web/static"
HTML_PATH = ROOT / "app/web/templates/dashboard.html"
DASHBOARD_JS = STATIC / "dashboard.js"
PREFIX = "/aipaas-cgw/ai-data-insight"

ATTR_RE = re.compile(r"""(?:href|src)\s*=\s*["']([^"']+)["']""", re.I)
CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^)'"]+)\1\s*\)""", re.I)

NODE_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const file = process.argv[1];
const scenario = process.argv[2];
const setups = {
  root: { include: true, location: { pathname: '/dashboard', search: '', hash: '' }, base: '' },
  cgw: {
    include: true,
    location: { pathname: '/aipaas-cgw/ai-data-insight/dashboard', search: '', hash: '' },
    base: '/aipaas-cgw/ai-data-insight',
  },
  nested: {
    include: true,
    location: { pathname: '/proxy/a/b/dashboard/', search: '', hash: '' },
    base: '/proxy/a/b',
  },
  repeated: {
    include: true,
    location: { pathname: '/proxy/dashboard/a/dashboard', search: '', hash: '' },
    base: '/proxy/dashboard/a',
  },
  repeated_slash: {
    include: true,
    location: { pathname: '/proxy/dashboard/a/dashboard/', search: '', hash: '' },
    base: '/proxy/dashboard/a',
  },
  double_slash: {
    include: true,
    location: { pathname: '//evil.com/dashboard', search: '', hash: '' },
    base: '/evil.com',
  },
  triple_slash: {
    include: true,
    location: { pathname: '///dashboard', search: '', hash: '' },
    base: '',
  },
  missing: { include: true, location: { search: '?session_id=s1' }, base: '' },
  absent: { include: false, location: null, base: '' },
};
const setup = setups[scenario];
function element() {
  return {
    textContent: '',
    src: '',
    value: '',
    hidden: false,
    classList: { add() {}, remove() {}, toggle() {} },
    addEventListener() {},
    append() {},
  };
}
function load() {
  const fetches = [];
  const els = {};
  const context = {
    URLSearchParams,
    console: {
      log() {},
      error(...args) { process.stderr.write(args.join(' ') + '\n'); },
    },
    document: {
      readyState: 'loading',
      getElementById(id) {
        if (!els[id]) els[id] = element();
        return els[id];
      },
      addEventListener() {},
      createElement() { return element(); },
      querySelectorAll() { return []; },
      head: { appendChild() {} },
    },
    window: {},
    localStorage: { getItem() { return null; }, setItem() {} },
    sessionStorage: { getItem() { return null; }, setItem() {} },
    history: { replaceState() {} },
    fetch(url) {
      fetches.push(String(url));
      return Promise.resolve({
        ok: true,
        status: 200,
        headers: { get() { return null; } },
        text: async () => '{}',
      });
    },
    fetches,
    els,
  };
  if (setup.include) context.location = setup.location;
  vm.runInNewContext(fs.readFileSync(file, 'utf8'), context, { filename: file });
  context.fetches = fetches;
  context.els = els;
  return context;
}
function rejects(fn, message) {
  try {
    fn();
    return false;
  } catch (err) {
    return !!(err && err.message === message);
  }
}
(async function () {
  const ctx = load();
  const base = setup.base;
  const report = {
    base: ctx.appBasePath(),
    tools: ctx.apiUrl('/tools/sql'),
    full: ctx.apiUrl('/api/v1/tools/sql'),
    bare: ctx.apiUrl('sessions'),
    exact: ctx.apiUrl('/api/v1'),
    cover: ctx.staticUrl('cover/athena.jpg'),
    abs: ctx.staticUrl('/static/cover/athena.jpg'),
    rejectHttps: rejects(() => ctx.apiUrl('https://evil.test/x'), '仅允许同源 /api/v1'),
    rejectProto: rejects(() => ctx.apiUrl('//evil.test/x'), '仅允许同源 /api/v1'),
    rejectEmpty: rejects(() => ctx.apiUrl(''), '缺少 API 路径'),
    rejectType: rejects(() => ctx.apiUrl(null), '缺少 API 路径'),
  };
  await ctx.api('/tools/sql', { method: 'POST', body: { sql_query: 'select 1' } });
  report.fetch = ctx.fetches[ctx.fetches.length - 1];
  ctx.paintPageHeading('eda', 'EDA', 'analyze');
  report.athena = ctx.els['page-sculpture'].src;
  ctx.paintPageHeading('assert', '断言', 'govern');
  report.hermes = ctx.els['page-sculpture'].src;
  ctx.paintPageHeading('import-file', '导入', 'ingest');
  report.apollo = ctx.els['page-sculpture'].src;
  report.expectedBase = base;
  process.stdout.write(JSON.stringify(report));
})().catch((err) => {
  process.stderr.write(String(err && err.stack || err));
  process.exit(1);
});
"""


def _js_code(text: str) -> str:
    """Drop comments so a commented /static/ path is not a live reference."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        if text.startswith("//", i):
            i = text.find("\n", i)
            if i < 0:
                break
            out.append("\n")
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if text[i] in ("'", '"', "`"):
            quote = text[i]
            out.append(text[i])
            i += 1
            while i < n:
                out.append(text[i])
                if text[i] == "\\":
                    i += 1
                    if i < n:
                        out.append(text[i])
                        i += 1
                    continue
                if text[i] == quote:
                    i += 1
                    break
                i += 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _static_file(css_or_html_rel: str, base: Path) -> Path:
    clean = unquote(css_or_html_rel.split("#", 1)[0].split("?", 1)[0])
    return (base / clean).resolve()


def test_no_root_leading_static_urls():
    html = HTML_PATH.read_text(encoding="utf-8")
    assert "/static/" not in html
    assert not re.search(r"<script\b(?![^>]*\bsrc\s*=)", html, flags=re.I)
    for css in STATIC.glob("*.css"):
        assert "/static/" not in css.read_text(encoding="utf-8"), css.name
    for js in STATIC.rglob("*.js"):
        code = _js_code(js.read_text(encoding="utf-8"))
        assert "/static/" not in code, js.relative_to(ROOT)
        for needle in ("fetch('/api", 'fetch("/api', "fetch(`/api"):
            assert needle not in code, js.relative_to(ROOT)


def test_section_scripts_use_self_hosted_fonts():
    for js in sorted((STATIC / "sections").glob("*.js")):
        code = js.read_text(encoding="utf-8")
        assert "fonts.googleapis.com" not in code.lower(), js.relative_to(ROOT)


def test_relative_static_refs_exist_on_disk():
    html = HTML_PATH.read_text(encoding="utf-8")
    refs = [ref for ref in ATTR_RE.findall(html) if not ref.startswith("#")]
    static_refs = [ref for ref in refs if ref.startswith("static/")]
    assert static_refs, "dashboard.html lost its static asset links"
    assert all(not ref.startswith("/static/") for ref in refs)
    for ref in static_refs:
        target = _static_file(ref[len("static/"):], STATIC)
        assert target.is_file(), ref
        target.relative_to(STATIC.resolve())
    for css in STATIC.glob("*.css"):
        for _quote, raw in CSS_URL_RE.findall(css.read_text(encoding="utf-8")):
            raw = raw.strip()
            if not raw or raw.startswith(("data:", "http:", "https:")):
                continue
            assert not raw.startswith("/"), (css.name, raw)
            target = _static_file(raw, css.parent)
            assert target.is_file(), (css.name, raw)
            target.relative_to(STATIC.resolve())


def test_dashboard_js_parses():
    result = subprocess.run(["node", "--check", str(DASHBOARD_JS)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_url_helpers_follow_dashboard_pathname(scenario, base):
    result = subprocess.run(
        ["node", "-e", NODE_HARNESS, str(DASHBOARD_JS), scenario],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["base"] == base
    assert report["tools"] == f"{base}/api/v1/tools/sql"
    assert report["full"] == f"{base}/api/v1/tools/sql"
    assert report["bare"] == f"{base}/api/v1/sessions"
    assert report["exact"] == f"{base}/api/v1"
    assert report["cover"] == f"{base}/static/cover/athena.jpg"
    assert report["abs"] == f"{base}/static/cover/athena.jpg"
    assert report["fetch"] == f"{base}/api/v1/tools/sql"
    assert report["athena"] == f"{base}/static/cover/athena.jpg"
    assert report["hermes"] == f"{base}/static/cover/hermes.jpg"
    assert report["apollo"] == f"{base}/static/cover/apollo.jpg"
    for key in ("tools", "full", "bare", "exact", "cover", "abs", "fetch", "athena", "hermes", "apollo"):
        assert not report[key].startswith("//"), (scenario, key, report[key])
    assert report["rejectHttps"] is True
    assert report["rejectProto"] is True
    assert report["rejectEmpty"] is True
    assert report["rejectType"] is True


def pytest_generate_tests(metafunc):
    if "scenario" in metafunc.fixturenames:
        metafunc.parametrize(
            "scenario,base",
            [
                ("root", ""),
                ("cgw", "/aipaas-cgw/ai-data-insight"),
                ("nested", "/proxy/a/b"),
                ("repeated", "/proxy/dashboard/a"),
                ("repeated_slash", "/proxy/dashboard/a"),
                ("double_slash", "/evil.com"),
                ("triple_slash", ""),
                ("missing", ""),
                ("absent", ""),
            ],
        )


def test_get_dashboard_uses_relative_static_links():
    client = TestClient(app)
    res = client.get("/dashboard")
    assert res.status_code == 200
    assert 'href="static/dashboard.css"' in res.text
    assert 'src="static/dashboard.js' in res.text
    assert "/static/" not in res.text
    assert "<script>" not in res.text.lower()


def test_trailing_slash_redirects_relatively():
    client = TestClient(app)
    bare = client.get("/dashboard/", follow_redirects=False)
    assert bare.status_code == 307
    assert bare.headers["location"] == "../dashboard"
    kept = client.get(
        "/dashboard/",
        params={"session_id": "s1", "dataset": "d1"},
        follow_redirects=False,
    )
    assert kept.status_code == 307
    assert kept.headers["location"] == "../dashboard?session_id=s1&dataset=d1"


def _http_get(url: str) -> tuple[int, str, bytes]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=30) as resp:
            return resp.status, resp.headers.get("Content-Type", ""), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Content-Type", ""), exc.read()


def test_reverse_proxy_serves_relative_assets(monkeypatch):
    """A local proxy strips the CGW prefix, the way Nginx does in test2."""
    monkeypatch.setattr(settings, "REQUIRE_AUTH", False)
    seen: list[str] = []
    with TestClient(app) as upstream:

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt, *args):
                return

            def do_GET(self):
                parsed = urlsplit(self.path)
                path = parsed.path or "/"
                seen.append(path)
                if not (path == PREFIX or path.startswith(PREFIX + "/")):
                    body = b"Not Found"
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                upstream_path = path[len(PREFIX):] or "/"
                if parsed.query:
                    upstream_path = f"{upstream_path}?{parsed.query}"
                response = upstream.request("GET", upstream_path, follow_redirects=False)
                body = response.content
                self.send_response(response.status_code)
                content_type = response.headers.get("content-type")
                if content_type:
                    self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            page_url = f"http://127.0.0.1:{port}{PREFIX}/dashboard"
            queue = [page_url]
            visited: set[str] = set()
            fetched: list[str] = []
            while queue:
                url = queue.pop()
                clean = url.split("#", 1)[0]
                if clean in visited:
                    continue
                visited.add(clean)
                host = urlsplit(clean).hostname
                if host not in {"127.0.0.1", "localhost"}:
                    continue
                status, ctype, body = _http_get(clean)
                assert status == 200, clean
                fetched.append(clean)
                path = urlsplit(clean).path
                if path.endswith(".css") or "text/css" in ctype:
                    text = body.decode("utf-8", "replace")
                    assert "/static/" not in text
                    for _quote, raw in CSS_URL_RE.findall(text):
                        raw = raw.strip()
                        if raw and not raw.startswith(("data:", "http:", "https:")):
                            queue.append(urljoin(clean, raw))
                    continue
                if "text/html" in ctype or path.endswith("/dashboard"):
                    text = body.decode("utf-8")
                    assert "/static/" not in text
                    assert "static/dashboard.css" in text
                    for ref in ATTR_RE.findall(text):
                        if ref.startswith(("#", "mailto:", "javascript:", "data:")):
                            continue
                        queue.append(urljoin(clean, ref))
            assert any(item.endswith(".woff2") for item in seen)
            assert any(item.endswith(".js") for item in seen)
            assert any(item.endswith(".css") for item in seen)
            assert all(not item.startswith("/static/") for item in seen)
            assert all(item.startswith(PREFIX + "/") for item in fetched_paths(fetched))
            assert len(fetched) > 10
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def fetched_paths(urls: list[str]) -> list[str]:
    return [urlsplit(url).path for url in urls]
