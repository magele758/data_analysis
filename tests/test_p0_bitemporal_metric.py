"""As-of compilation keeps every endorsed definition that covers the instant."""

from app.catalog.metadata_db import MetadataDB
from app.catalog.semantic_store import MetricDefinition, SemanticMetricStore

T1 = "2024-03-01T00:00:00Z"


def _open_store(path):
    return SemanticMetricStore(persistent=True, db=MetadataDB(str(path)))


def _version(name, formula, valid_from, valid_to, known_at):
    return MetricDefinition(
        name=name,
        table_name="orders",
        formula=formula,
        endorsement_status="endorsed",
        valid_from=valid_from,
        valid_to=valid_to,
        known_at=known_at,
    )


def _assert_revenue_conflict(result):
    assert result["status"] == "UNDETERMINED"
    assert result["sql"] == []
    assert isinstance(result["sql"], list)
    hashes = []
    for row in result["conflicts"]:
        assert row.get("metric_id") == "revenue" or row.get("name") == "revenue"
        digest = row["definition_hash"]
        assert isinstance(digest, str) and digest
        hashes.append(digest)
    assert len(hashes) >= 2
    assert len(set(hashes)) >= 2


def test_overlapping_revenue_versions_conflict_and_survive_sqlite_restart(tmp_path):
    path = tmp_path / "metrics.db"
    store = _open_store(path)
    store.register_metric(_version(
        "revenue",
        "SUM(amount_a)",
        "2024-01-01T00:00:00Z",
        "2024-06-01T00:00:00Z",
        "2024-01-01T00:00:00Z",
    ))

    first = store.query_as_of(["revenue"], T1)
    assert first["status"] == "ANSWERABLE"
    assert isinstance(first["sql"], str) and first["sql"]
    assert "SUM(amount_a)" in first["sql"]
    assert "amount_a" in first["sql"]

    store.register_metric(_version(
        "revenue",
        "SUM(amount_b)",
        "2024-01-01T00:00:00Z",
        "2024-06-01T00:00:00Z",
        "2024-02-01T00:00:00Z",
    ))
    _assert_revenue_conflict(store.query_as_of(["revenue"], T1))

    restarted = _open_store(path)
    _assert_revenue_conflict(restarted.query_as_of(["revenue"], T1))


def test_draft_metric_is_unanswerable():
    store = SemanticMetricStore(persistent=False)
    store.register_metric(MetricDefinition(
        name="revenue",
        table_name="orders",
        formula="SUM(amount_a)",
        valid_from="2024-01-01T00:00:00Z",
        valid_to="2024-06-01T00:00:00Z",
        known_at="2024-01-01T00:00:00Z",
    ))
    answer = store.check_answerable("revenue")
    assert answer["status"] == "UNANSWERABLE"
    assert answer["sql"] == ""


def test_later_definition_does_not_cover_an_earlier_as_of(tmp_path):
    store = _open_store(tmp_path / "cost.db")
    store.register_metric(_version(
        "cost",
        "SUM(amount_a)",
        "2024-01-01T00:00:00Z",
        "2024-02-01T00:00:00Z",
        "2024-01-01T00:00:00Z",
    ))
    store.register_metric(_version(
        "cost",
        "SUM(amount_b)",
        "2024-02-01T00:00:00Z",
        None,
        "2024-01-01T00:00:00Z",
    ))

    compiled = store.query_as_of(["cost"], "2024-01-15T00:00:00Z")
    assert compiled["status"] == "ANSWERABLE"
    assert isinstance(compiled["sql"], str) and compiled["sql"]
    assert "amount_a" in compiled["sql"]
    assert "amount_b" not in compiled["sql"]
