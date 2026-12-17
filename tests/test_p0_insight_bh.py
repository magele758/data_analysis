"""Caller-visible BH claims, the ranker guard, and the null false-discovery rate."""

import numpy as np
import pyarrow as pa
import pytest

from app.cluster.session_manager import SessionManager
from app.copilot.insight_engine import _build_narrative, apply_family_bh
from app.copilot.llm_ranker import rank_insights
from app.engine.multiple_testing import benjamini_hochberg
from app.operators.correlation import run_correlation_analysis

_NULL_ROWS = 80
_NULL_COLS = 50
_NULL_SEEDS = range(6)
_PAIRS = _NULL_COLS * (_NULL_COLS - 1) // 2


def _insight(insight_id, insight_type, statement, evidence, severity=0.5, title=None):
    return {
        "id": insight_id,
        "type": insight_type,
        "title": insight_id if title is None else title,
        "statement": statement,
        "severity": severity,
        "evidence": evidence,
    }


def test_benjamini_hochberg_q_values_keep_input_order():
    assert benjamini_hochberg([]) == []
    assert benjamini_hochberg([0.0]) == pytest.approx([0.0])
    assert benjamini_hochberg([1.0]) == pytest.approx([1.0])

    # Raw q for p=0.03 is 0.045. The backward minimum pulls it down to 0.04.
    p_values = [0.01, 0.04, 0.03]
    adjusted = benjamini_hochberg(p_values)
    assert adjusted == pytest.approx([0.03, 0.04, 0.04])
    assert len(adjusted) == len(p_values)
    assert all(0.0 <= q_value <= 1.0 for q_value in adjusted)
    smallest = min(range(len(p_values)), key=lambda index: p_values[index])
    assert adjusted[smallest] == min(adjusted)
    by_p = [adjusted[index] for index in sorted(range(len(p_values)), key=lambda index: p_values[index])]
    assert all(by_p[index] <= by_p[index + 1] + 1e-12 for index in range(len(by_p) - 1))

    # The smaller p would have raw q 0.2, same as its neighbor, not 0.1.
    assert benjamini_hochberg([0.2, 0.1]) == pytest.approx([0.2, 0.2])


def test_apply_family_bh_adjusts_each_type_and_gates_rule_claims():
    low = _insight("c-low", "correlation", "低p显著", {"p_value": 0.01})
    trend = _insight("t-only", "trend", "趋势显著", {"p_value": 0.03})
    high = _insight("c-high", "correlation", "高p显著", {"p_value": 0.04})
    rule = _insight("a-rule", "anomaly", "存在显著异常", {"rows": 3})
    bare = _insight("d-bare", "dominance", "头部显著集中", {"metric": "sales"})
    empty_sql = _insight("d-empty", "dominance", "分布显著不均", {"sql": []})
    with_sql = _insight("d-sql", "dominance", "份额显著偏高", {"sql": ["SELECT 1"]})
    insights = [low, trend, high, rule, bare, empty_sql, with_sql]

    returned = apply_family_bh(insights)

    assert returned is insights
    assert low["selection"] == "bh"
    assert high["selection"] == "bh"
    assert trend["selection"] == "bh"
    assert low["family"] == "correlation"
    assert high["family"] == "correlation"
    assert trend["family"] == "trend"
    assert low["m"] == 2
    assert high["m"] == 2
    assert trend["m"] == 1
    # Pooled across types, the 0.01 q would be 0.03 and the trend q would be 0.04.
    assert low["q_value"] == pytest.approx(0.02)
    assert high["q_value"] == pytest.approx(0.04)
    assert trend["q_value"] == pytest.approx(0.03)
    assert low["claim_eligible"] is True
    assert high["claim_eligible"] is True
    assert trend["claim_eligible"] is True

    assert rule["selection"] == "rule"
    assert rule["q_value"] is None
    assert rule["claim_eligible"] is True
    assert "显著" not in rule["statement"]
    assert "异常" in rule["statement"]

    for blocked in (bare, empty_sql):
        assert blocked["selection"] == "rule"
        assert blocked["q_value"] is None
        assert blocked["claim_eligible"] is False
        assert "显著" not in blocked["statement"]

    assert with_sql["selection"] == "rule"
    assert with_sql["q_value"] is None
    assert with_sql["claim_eligible"] is True
    assert "显著" not in with_sql["statement"]
    assert "份额" in with_sql["statement"]
    assert "偏高" in with_sql["statement"]


def test_q_threshold_is_closed_at_five_percent():
    at_line = _insight("at", "correlation", "刚好显著", {"p_value": 0.05})
    over_line = _insight("over", "trend", "超过显著", {"p_value": 0.06})

    apply_family_bh([at_line, over_line])

    assert at_line["m"] == 1
    assert over_line["m"] == 1
    assert at_line["q_value"] == pytest.approx(0.05)
    assert over_line["q_value"] == pytest.approx(0.06)
    assert at_line["selection"] == "bh"
    assert over_line["selection"] == "bh"
    assert at_line["claim_eligible"] is True
    assert over_line["claim_eligible"] is False
    assert over_line["q_value"] == pytest.approx(over_line["evidence"]["p_value"])


def test_rank_insights_cannot_promote_an_ineligible_id():
    keep = _insight(
        "keep",
        "correlation",
        "KEEP_SIGNAL显著",
        {"p_value": 0.001},
        severity=0.2,
        title="keep",
    )
    drop = _insight(
        "drop",
        "correlation",
        "DROP_SIGNAL显著",
        {"p_value": 0.8},
        severity=0.99,
        title="drop",
    )
    insights = [keep, drop]
    apply_family_bh(insights)
    assert keep["claim_eligible"] is True
    assert drop["claim_eligible"] is False
    assert keep["m"] == 2
    assert drop["m"] == 2
    assert "显著" not in drop["statement"]

    seen = []

    def transport(brief):
        seen.append([item["id"] for item in brief])
        return ["drop", "keep"]

    allowed_ids = [item["id"] for item in insights if item["claim_eligible"]]
    ranked, _meta = rank_insights(insights, transport=transport, allowed_ids=allowed_ids)
    ranked_ids = [item["id"] for item in ranked]

    assert seen == [["keep"]]
    assert ranked_ids == ["keep", "drop"]
    assert ranked_ids[0] == "keep"

    narrative = _build_narrative(
        "sales",
        {"total_rows": 30, "quality_score": 80},
        ranked,
        {"edges": []},
        None,
    )
    recommendation = narrative["recommendation"] or ""
    sections = [str(section) for section in narrative["sections"]]
    claim_sections = [
        section for section in sections if not (section.startswith("附录") or "未进入主张" in section)
    ]
    claim_text = "\n".join([recommendation, *claim_sections])

    assert "优先关注「keep」" in recommendation
    assert "drop" not in recommendation
    assert "DROP_SIGNAL" not in recommendation
    assert "KEEP_SIGNAL" in claim_text
    assert "DROP_SIGNAL" not in claim_text
    assert "优先关注「drop」" not in claim_text
    assert "DROP_SIGNAL显著" not in "\n".join(sections)


def _assert_eligible_prefix(ranked_ids, eligible_ids):
    eligible = set(eligible_ids)
    prefix = ranked_ids[: len(eligible_ids)]
    assert [item_id for item_id in prefix if item_id not in eligible] == []
    if not eligible:
        return
    last_eligible = max(index for index, item_id in enumerate(ranked_ids) if item_id in eligible)
    before_last = ranked_ids[: last_eligible + 1]
    assert [item_id for item_id in before_last if item_id not in eligible] == []


def test_null_correlation_discoveries_stay_inside_fdr_budget():
    columns = [f"x{index:02d}" for index in range(_NULL_COLS)]
    session_id = "p0-insight-bh-fdr"
    manager = SessionManager()
    manager.get_or_create_session(session_id)
    claims = 0
    tested = 0
    try:
        for seed in _NULL_SEEDS:
            generator = np.random.default_rng(seed)
            draws = generator.standard_normal((_NULL_ROWS, _NULL_COLS))
            table = pa.table({name: draws[:, index] for index, name in enumerate(columns)})
            manager.get_session(session_id).register_dataset("null_gauss", table)
            result = run_correlation_analysis(
                session_id,
                "null_gauss",
                columns=columns,
                method="pearson",
            )
            assert result["method"] == "pearson"
            assert result["sample_size"] == _NULL_ROWS
            matrix = result["matrix"]
            assert len(matrix) == _NULL_COLS

            insights = []
            for left in range(_NULL_COLS):
                for right in range(left + 1, _NULL_COLS):
                    insights.append(
                        _insight(
                            f"s{seed}-{left}-{right}",
                            "correlation",
                            f"pair {left} {right}",
                            {"p_value": matrix[left][right]["p_value"]},
                            severity=0.1,
                        )
                    )
            assert len(insights) == _PAIRS
            apply_family_bh(insights)
            assert {item["selection"] for item in insights} == {"bh"}
            assert {item["m"] for item in insights} == {len(insights)}
            assert all(item["family"] == "correlation" for item in insights)

            eligible_ids = [item["id"] for item in insights if item["claim_eligible"]]
            other_ids = [item["id"] for item in insights if not item["claim_eligible"]]
            # Reverse of claim-then-rest, so ineligible ids are offered first.
            claim_first_reversed = list(reversed(eligible_ids + other_ids))

            def transport(_brief, order=claim_first_reversed):
                return order

            ranked, _meta = rank_insights(
                insights,
                transport=transport,
                allowed_ids=eligible_ids,
            )
            _assert_eligible_prefix([item["id"] for item in ranked], eligible_ids)
            claims += len(eligible_ids)
            tested += len(insights)
    finally:
        SessionManager().drop_session(session_id)

    assert tested == _PAIRS * len(_NULL_SEEDS)
    assert claims / tested <= 0.05, f"null discoveries {claims} of {tested}"
