"""Dashboard report links restore the selected session and dataset."""

import json
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "app/web/static/dashboard.js"
HARNESS = """
const fs = require('node:fs');
const vm = require('node:vm');
const [file, search, saved, privateMode] = process.argv.slice(1);
const input = { value: '' };
const local = { 'das.session_id': saved };
const session = { 'das.report.dataset': 'previous_data' };
const storage = (state) => ({
  getItem(key) { if (privateMode === 'true') throw Error(); return state[key]; },
  setItem(key, value) { if (privateMode === 'true') throw Error(); state[key] = value; },
});
vm.runInNewContext(fs.readFileSync(file, 'utf8') + '\\nrestoreSession();', {
  URLSearchParams,
  location: { search },
  localStorage: storage(local),
  sessionStorage: storage(session),
  document: { readyState: 'loading', getElementById: () => input, addEventListener() {} },
});
console.log(JSON.stringify([input.value, local['das.session_id'], session['das.report.dataset']]));
"""


@pytest.mark.parametrize(
    ("query", "private", "expected"),
    [
        ("?session_id=from-url_42&dataset=hot_items_history", False,
         ["from-url_42", "from-url_42", "hot_items_history"]),
        ("?session_id=bad%2Fid&dataset=bad-name", False,
         ["saved", "saved", "previous_data"]),
        ("?session_id=" + "a" * 65 + "&dataset=valid_name", False,
         ["saved", "saved", "valid_name"]),
        ("?session_id=" + "S" * 64 + "&dataset=" + "D" * 64, False,
         ["S" * 64, "S" * 64, "D" * 64]),
        ("?session_id=other&dataset=" + "d" * 65, False,
         ["other", "other", "previous_data"]),
        ("?session_id=other%0A&dataset=other%20", False,
         ["saved", "saved", "previous_data"]),
        ("?session_id=other&dataset=history", True,
         ["other", "saved", "previous_data"]),
        ("", False, ["saved", "saved", "previous_data"]),
    ],
)
def test_restore_dashboard_session_url(query, private, expected):
    result = subprocess.run(
        ["node", "-e", HARNESS, str(DASHBOARD), query, "saved", str(private).lower()],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == expected


def test_report_deep_link_contract():
    shell = DASHBOARD.read_text(encoding="utf-8")
    template = (ROOT / "app/web/templates/dashboard.html").read_text(encoding="utf-8")
    report = (DASHBOARD.parent / "sections/report.js").read_text(encoding="utf-8")
    assert 'data-section="report" data-view="report"' in template
    assert "function init() {\n  restoreSession();" in shell
    assert "sessionStorage.getItem('das.report.dataset')" in report
