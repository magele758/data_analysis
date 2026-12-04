import time

from app.catalog.context_studio import ContextStudio, get_context_studio
from app.catalog.lineage_tracker import _lineage_session_instances, get_lineage_tracker
from app.catalog.meta_registry import MetaRegistry, get_meta_registry
from app.catalog.semantic_store import SemanticMetricStore, get_semantic_store
from app.cluster.session_manager import SessionManager
from app.config import settings
from app.copilot.analysis_trail import AnalysisTrailLedger, get_trail_ledger
from app.ontology.ontology_engine import OntologyEngine, get_ontology_engine
from app.transform.pipeline_dag import PipelineDAG, get_pipeline_engine


def _populate_all_stores(sid: str) -> None:
    get_trail_ledger(sid)
    get_meta_registry(sid)
    get_context_studio(sid)
    get_lineage_tracker(sid)
    get_semantic_store(sid)
    get_pipeline_engine(sid)
    get_ontology_engine(sid)


def _any_store_contains(sid: str) -> bool:
    return any(
        sid in mapping
        for mapping in (
            AnalysisTrailLedger._session_instances,
            MetaRegistry._session_instances,
            ContextStudio._session_instances,
            _lineage_session_instances,
            SemanticMetricStore._session_instances,
            PipelineDAG._session_instances,
            OntologyEngine._session_instances,
        )
    )


def test_drop_session_evicts_all_aux_stores_and_preserves_global():
    mgr = SessionManager()
    sid = "evict-drop-test-session"
    mgr.get_or_create_session(sid)
    _populate_all_stores("_global")
    _populate_all_stores(sid)
    assert _any_store_contains(sid)

    assert mgr.drop_session(sid) is True
    assert not _any_store_contains(sid)
    assert "_global" in MetaRegistry._session_instances


def test_ttl_cleanup_evicts_all_aux_stores():
    mgr = SessionManager()
    sid = "evict-ttl-test-session"
    ctx = mgr.get_or_create_session(sid)
    _populate_all_stores(sid)
    ctx.last_accessed_at = time.time() - (settings.SESSION_TTL_SECONDS + 10)

    mgr._cleanup_expired_sessions()
    assert mgr.get_session(sid) is None
    assert not _any_store_contains(sid)
