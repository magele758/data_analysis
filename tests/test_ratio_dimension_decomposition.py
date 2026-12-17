"""decompose_change mode=ratio_dimension: exact midpoint rate/mix split by a single dimension."""
import asyncio
import json
import pytest
from pydantic import ValidationError
from app.cluster.session_manager import SessionManager
from app.schemas.requests import DecompositionRequest
from app.schemas.responses import AnalyticalToolResponse
from app.operators.analytical_tools import decompose_change

BASE, CUR = '2024-01-05', '2024-02-05'
RATIO = {'kind': 'ratio', 'numerator': 'n', 'denominator': 'd'}
GOLD = [('A', BASE, 20, 100), ('A', CUR, 60, 200), ('B', BASE, 30, 100), ('B', CUR, 30, 100)]


def load(session, rows):
    c = session.get_duckdb_conn()
    c.execute('DROP TABLE IF EXISTS t')
    c.execute('CREATE TABLE t(dt VARCHAR,g VARCHAR,region VARCHAR,n DOUBLE,d DOUBLE)')
    c.executemany('INSERT INTO t VALUES (?,?,?,?,?)', [(dt, g, 'east', n, d) for g, dt, n, d in rows])


@pytest.fixture
def sess():
    s = SessionManager().get_or_create_session()
    load(s, GOLD)
    yield s
    SessionManager().drop_session(s.session_id)


def args(s, **changes):
    a = dict(session_id=s.session_id, dataset_name='t', metric=RATIO, mode='ratio_dimension', dimension='g', time={
        'column': 'dt', 'base_start': '2024-01-01', 'base_end': '2024-02-01', 'current_start': '2024-02-01',
        'current_end': '2024-03-01', 'complete_until': '2024-03-01'})
    a.update(changes)
    return a


def run(s, **changes):
    return decompose_change(DecompositionRequest(**args(s, **changes)))


def by_member(r):
    return {m['member']: m for m in r['result']['members']}


def test_hand_computed_gold(sess):
    r = run(sess)
    res = r['result']
    assert res['mode'] == 'ratio_dimension' and res['dimension'] == 'g'
    c = res['comparison']
    assert c['base_value'] == pytest.approx(0.25) and c['current_value'] == pytest.approx(0.30)
    assert c['delta'] == pytest.approx(0.05)
    m = by_member(r)
    assert m['A']['rate_effect'] == pytest.approx(7 / 120, abs=1e-9)
    assert m['A']['mix_effect'] == pytest.approx(-1 / 240, abs=1e-9)
    assert m['B']['rate_effect'] == pytest.approx(0.0, abs=1e-12)
    assert m['B']['mix_effect'] == pytest.approx(-1 / 240, abs=1e-9)
    assert m['A']['status'] == m['B']['status'] == 'retained'
    assert m['A']['base_share'] == pytest.approx(0.5) and m['A']['current_share'] == pytest.approx(2 / 3)
    q = res['reconciliation']
    assert abs(q['reconciliation_error']) < 1e-9
    assert q['total_members'] == 2 and q['retained_members'] == 2
    assert q['total_rate_effect'] == pytest.approx(7 / 120, abs=1e-9)
    assert q['total_mix_effect'] == pytest.approx(-1 / 120, abs=1e-9)
    assert [x['member'] for x in res['members']] == ['A', 'B']


def test_member_entered(sess):
    load(sess, GOLD + [('C', CUR, 40, 100)])
    r = run(sess)
    m = by_member(r)['C']
    assert m['status'] == 'entered' and m['base_rate'] is None and m['rate_effect'] == 0.0
    # base 50/200=.25, current 130/400=.325, midpoint .2875, s1=.25, r1=.4
    assert m['mix_effect'] == pytest.approx(0.25 * (0.4 - 0.2875), abs=1e-9)
    q = r['result']['reconciliation']
    assert q['entered_members'] == 1 and abs(q['reconciliation_error']) < 1e-9


def test_member_exited(sess):
    load(sess, GOLD + [('C', BASE, 10, 100)])
    r = run(sess)
    m = by_member(r)['C']
    assert m['status'] == 'exited' and m['current_rate'] is None and m['rate_effect'] == 0.0
    # base 60/300=.2, current 90/300=.3, midpoint .25, s0=1/3, r0=.1
    assert m['mix_effect'] == pytest.approx(-(1 / 3) * (0.1 - 0.25), abs=1e-9)
    q = r['result']['reconciliation']
    assert q['exited_members'] == 1 and abs(q['reconciliation_error']) < 1e-9


def test_double_zero_member_excluded(sess):
    load(sess, GOLD + [('Z', BASE, 0, 0), ('Z', CUR, 0, 0)])
    r = run(sess)
    q = r['result']['reconciliation']
    assert q['zero_denominator_members_excluded'] == 1 and q['total_members'] == 2
    assert 'Z' not in by_member(r) and abs(q['reconciliation_error']) < 1e-9
    assert any('excluded' in w for w in r['evidence']['warnings'])


def test_zero_aggregate_denominator_rejected(sess):
    load(sess, [('A', BASE, 0, 0), ('A', CUR, 60, 200)])
    with pytest.raises(ValueError, match='zero aggregate denominator'):
        run(sess)


def test_negative_denominator_rejected(sess):
    load(sess, GOLD + [('C', CUR, 0, -1)])
    with pytest.raises(ValueError, match='non-negative'):
        run(sess)


def test_member_zero_denominator_nonzero_numerator_rejected(sess):
    load(sess, GOLD + [('C', BASE, 5, 0)])
    with pytest.raises(ValueError, match='zero denominator with non-zero numerator'):
        run(sess)


def test_top_k_truncation_closes(sess):
    load(sess, GOLD + [('C', BASE, 10, 50), ('C', CUR, 30, 60), ('D', BASE, 5, 40), ('D', CUR, 4, 50)])
    r = run(sess, top_k=2)
    res = r['result'];q = res['reconciliation']
    assert len(res['members']) == 2 and q['total_members'] == 4
    assert r['evidence']['truncation']['truncated'] is True
    assert r['evidence']['truncation'] == {'truncated': True, 'returned': 2, 'total': 4}
    assert q['shown_contributions'] + q['omitted_contributions'] == pytest.approx(q['all_contributions'], abs=1e-9)
    assert q['shown_rate_effect'] + q['omitted_rate_effect'] == pytest.approx(q['total_rate_effect'], abs=1e-9)
    assert q['shown_mix_effect'] + q['omitted_mix_effect'] == pytest.approx(q['total_mix_effect'], abs=1e-9)
    assert abs(q['reconciliation_error']) < 1e-9
    abs_effects = [abs(x['total_effect']) for x in res['members']]
    assert abs_effects == sorted(abs_effects, reverse=True)


def test_filters_apply(sess):
    c = sess.get_duckdb_conn()
    c.execute("INSERT INTO t VALUES (?,?,?,?,?),(?,?,?,?,?)", [BASE, 'A', 'west', 1000, 1, CUR, 'A', 'west', 1, 1000])
    r = run(sess, filters={'region': 'east'})
    assert r['result']['comparison']['delta'] == pytest.approx(0.05)
    assert by_member(r)['A']['rate_effect'] == pytest.approx(7 / 120, abs=1e-9)
    assert r['result']['comparison']['base_denominator'] == 200
    assert run(sess)['result']['comparison']['base_denominator'] == 201


def test_invalid_rows_reject_and_exclude(sess):
    sess.get_duckdb_conn().execute("INSERT INTO t VALUES ('bad','A','east',1,1),('2024-01-06','A','east','NaN',1)")
    with pytest.raises(ValueError):
        run(sess)
    r = run(sess, invalid_rows='exclude')
    assert r['evidence']['population']['invalid_time_rows'] == 1
    assert r['evidence']['population']['invalid_metric_rows'] == 1
    assert by_member(r)['A']['rate_effect'] == pytest.approx(7 / 120, abs=1e-9)


@pytest.mark.parametrize('metric', [{'kind': 'sum', 'column': 'n'}, {'kind': 'distinct_count', 'column': 'g'},
                                    {'kind': 'closing_balance', 'column': 'n', 'entity_keys': ['g']}])
def test_non_ratio_rejected(sess, metric):
    with pytest.raises(ValidationError, match='ratio metric and dimension'):
        DecompositionRequest(**args(sess, metric=metric))


def test_missing_dimension_rejected(sess):
    a = args(sess);del a['dimension']
    with pytest.raises(ValidationError, match='ratio metric and dimension'):
        DecompositionRequest(**a)


def test_rest_422_for_invalid_contract(sess):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.config import settings
    old = settings.API_KEYS;settings.API_KEYS = 'test-api-key'
    try:
        client = TestClient(app, headers={'X-API-Key': 'test-api-key'})
        a = args(sess, metric={'kind': 'sum', 'column': 'n'})
        assert client.post('/api/v1/tools/decompose_change', json=a).status_code == 422
        b = args(sess);del b['dimension']
        assert client.post('/api/v1/tools/decompose_change', json=b).status_code == 422
    finally:
        settings.API_KEYS = old


def test_evidence_v2_and_non_causal_language(sess):
    r = run(sess)
    AnalyticalToolResponse(**r)
    e = r['evidence']
    assert e['schema_version'] == '2.0' and e['method'] == 'ratio_dimension_midpoint' and e['causal_claim'] is False
    text = ' '.join(e['warnings'])
    for token in ('accounting', 'not causal', 'not be added across dimensions'):
        assert token in text
    for token in ('中点会计分摊', '不是因果证明', '不可跨维度相加'):
        assert token in r['summary']
    assert not any(w in r['summary'] for w in ('导致', '根本原因', '因为'))


def test_rest_mcp_same_result_and_evidence(sess):
    from fastapi.testclient import TestClient
    from fastmcp import Client
    from app.main import app
    from app.config import settings
    import app.mcp_server as mcp
    old = settings.API_KEYS;settings.API_KEYS = 'test-api-key'
    try:
        req = DecompositionRequest(**args(sess, endorsed_only=False))
        client = TestClient(app, headers={'X-API-Key': 'test-api-key'})
        http = client.post('/api/v1/tools/decompose_change', json=req.model_dump(mode='json'))
        assert http.status_code == 200, http.text
        response = http.json();body = mcp.decompose_change_tool(req)
        assert response['result'] == body['result']
        a = response['evidence'];b = body['evidence'];a.pop('duration_ms');b.pop('duration_ms')
        assert a == b and a['method'] == 'ratio_dimension_midpoint'

        async def via_client():
            async with Client(mcp.mcp) as c:
                res = await c.call_tool('decompose_change', {'request': req.model_dump(mode='json')})
                return json.loads(res.content[0].text)
        data = asyncio.run(via_client())
        assert data['result'] == response['result']
        d = data['evidence'];d.pop('duration_ms')
        assert d == a
    finally:
        settings.API_KEYS = old


def test_legacy_modes_unchanged(sess):
    c = sess.get_duckdb_conn()
    c.execute('DROP TABLE t');c.execute('CREATE TABLE t(dt VARCHAR,g VARCHAR,n DOUBLE,d DOUBLE)')
    c.executemany('INSERT INTO t VALUES (?,?,?,?)', [(BASE, 'A', 10, 2), (BASE, 'B', 20, 4), (CUR, 'A', 30, 3), (CUR, 'B', 400, 4)])
    s = decompose_change(DecompositionRequest(**args(sess, mode='dimension', metric={'kind': 'sum', 'column': 'n'}, top_k=1)))
    assert s['evidence']['method'] == 'additive_dimension'
    assert s['result']['reconciliation']['shown_contributions'] == 380
    r = decompose_change(DecompositionRequest(**args(sess, mode='ratio', dimension=None)))
    assert r['evidence']['method'] == 'ratio_midpoint'
    assert abs(r['result']['effects']['reconciliation_error']) < 1e-10
    with pytest.raises(ValidationError):
        DecompositionRequest(**args(sess, mode='profit', metric={'kind': 'sum', 'column': 'n'}))
    with pytest.raises(ValidationError):
        DecompositionRequest(**args(sess, mode='dimension', metric=RATIO))
