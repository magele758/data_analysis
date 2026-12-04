import re
import shutil
import tempfile
import time
import uuid
import threading
from typing import Dict, Iterable, Optional, Any, List
import duckdb
import pyarrow as pa
from app.engine.arrow_utils import ArrowUtils
from app.config import settings

_DATASET_NAME_RE = re.compile(r"[\x00-\x1f;\"]")

class DatasetMeta:
    def __init__(self, name: str, arrow_table: pa.Table, source_info: Optional[Dict[str, Any]] = None):
        self.name = name
        if isinstance(arrow_table, pa.RecordBatchReader):
            arrow_table = arrow_table.read_all()
        self.table = arrow_table
        self.row_count = len(arrow_table)
        self.column_count = len(arrow_table.schema)
        self.column_names = arrow_table.column_names
        self.memory_bytes = arrow_table.nbytes
        self.loaded_at = time.time()
        self.source_info = source_info or {}

def _release_pending(con) -> None:
    """DuckDB 2 leaves a result open after fetchone(); register() then fails."""
    try:
        con.fetchall()
    except Exception:
        return


class _SessionConn:
    """Session connection that finishes a result before the next register/query."""

    def __init__(self, con):
        self._con = con

    def execute(self, *args, **kwargs):
        _release_pending(self._con)
        self._con.execute(*args, **kwargs)
        return self

    def fetchone(self):
        row = self._con.fetchone()
        _release_pending(self._con)
        return row

    def fetchall(self):
        return self._con.fetchall()

    def register(self, *args, **kwargs):
        _release_pending(self._con)
        return self._con.register(*args, **kwargs)

    def unregister(self, *args, **kwargs):
        _release_pending(self._con)
        return self._con.unregister(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._con, name)


class SessionContext:
    """Isolated in-memory session holding DuckDB connection and loaded Arrow tables."""
    
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.created_at = time.time()
        self.last_accessed_at = time.time()
        self.datasets: Dict[str, DatasetMeta] = {}
        slug = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:12] or "sess"
        self._temp_dir = tempfile.mkdtemp(prefix=f"duckdb-{slug}-")
        self._lock = threading.Lock()
        try:
            self._con = duckdb.connect(":memory:")
            # One session cannot claim the whole machine. Spill lands in temp_directory.
            session_limit = f"{int(settings.MAX_MEMORY_PER_SESSION_MB)}MB"
            self._con.execute(f"SET memory_limit = '{session_limit}'")
            self._con.execute(f"SET threads = {settings.DUCKDB_THREADS}")
            try:
                escaped = self._temp_dir.replace("'", "''")
                self._con.execute(f"SET temp_directory = '{escaped}'")
            except duckdb.Error:
                pass
            self.memory_limit = session_limit
        except Exception:
            shutil.rmtree(self._temp_dir, ignore_errors=True)
            raise

    def touch(self):
        self.last_accessed_at = time.time()

    def is_expired(self, ttl_seconds: int) -> bool:
        return (time.time() - self.last_accessed_at) > ttl_seconds

    def register_dataset(self, name: str, table: Any, source_info: Optional[Dict[str, Any]] = None):
        _validate_dataset_name(name)
        if isinstance(table, pa.RecordBatchReader):
            table = table.read_all()
        with self._lock:
            self.touch()
            new_bytes = int(getattr(table, "nbytes", 0) or 0)
            used = sum(
                meta.memory_bytes for key, meta in self.datasets.items() if key != name
            )
            limit_bytes = int(settings.MAX_MEMORY_PER_SESSION_MB) * 1024 * 1024
            if used + new_bytes > limit_bytes:
                raise ValueError(
                    f"Session '{self.session_id}' memory budget exceeded: "
                    f"{used + new_bytes} bytes > {limit_bytes} bytes "
                    f"({settings.MAX_MEMORY_PER_SESSION_MB} MB). "
                    "Sessions are process-local; extra workers do not share this budget."
                )
            # Register arrow table directly as zero-copy in-memory view
            _release_pending(self._con)
            self._con.register(name, table)
            meta = DatasetMeta(name, table, _redact_source(source_info))
            try:
                summary = self._con.execute(f"SUMMARIZE {_quote_dataset_name(name)}").fetchall()
                meta.summarize = [
                    {"column": r[0], "type": r[1], "approx_unique": r[4], "null_percentage": r[10]}
                    if len(r) > 10 else {"column": r[0]}
                    for r in summary
                ]
            except Exception:
                meta.summarize = None
            try:
                self._con.execute(f"ANALYZE {_quote_dataset_name(name)}")
                meta.stats_collected = True
            except Exception:
                # Views over Arrow often have no persistent-table statistics.
                meta.stats_collected = False
            self.datasets[name] = meta
            return meta

    def get_dataset_meta(self, name: str) -> Optional[DatasetMeta]:
        self.touch()
        return self.datasets.get(name)

    def execute_sql(self, sql: str, limit: Optional[int] = None) -> pa.Table:
        with self._lock:
            self.touch()
            clean_sql = sql.strip().rstrip(";")
            if limit is not None:
                if isinstance(limit, bool) or not isinstance(limit, int):
                    raise ValueError(f"limit must be a non-negative integer, got {limit!r}")
                if limit < 0:
                    raise ValueError("limit must be >= 0")
                if limit and not re.search(r"\bLIMIT\b", clean_sql, re.IGNORECASE):
                    clean_sql += f" LIMIT {limit}"
            res = self._con.execute(clean_sql)
            return ArrowUtils.fetch_table(res)

    def get_duckdb_conn(self) -> duckdb.DuckDBPyConnection:
        self.touch()
        proxy = getattr(self, "_proxy", None)
        if proxy is None or proxy._con is not self._con:
            proxy = _SessionConn(self._con)
            self._proxy = proxy
        return proxy

    def close(self):
        with self._lock:
            try:
                self._con.close()
            except Exception:
                pass
            self.datasets.clear()
            shutil.rmtree(self._temp_dir, ignore_errors=True)


def _validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or not session_id.strip() or len(session_id) > 128:
        raise ValueError("Invalid session_id: expected 1-128 non-blank characters")
    if any(ord(ch) < 32 for ch in session_id) or "/" in session_id or "\\" in session_id or ".." in session_id:
        raise ValueError(
            "Invalid session_id: slashes, control characters, and '..' are not allowed"
        )
    return session_id


def _validate_dataset_name(name: str) -> str:
    if not isinstance(name, str) or not name.strip() or len(name) > 128 or _DATASET_NAME_RE.search(name):
        raise ValueError(
            f"Invalid dataset name {name!r}: use 1-128 characters without quotes, semicolons, or control characters"
        )
    return name


def _quote_dataset_name(name: str) -> str:
    _validate_dataset_name(name)
    return '"' + name + '"'


def _redact_source(source_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    info = dict(source_info or {})
    for key in ("conn_str", "connection_string", "password"):
        if key in info and isinstance(info[key], str):
            info[key] = "***"
    return info

def _evict_session_aux_stores(
    session_id: str,
    active_session_ids: Optional[Iterable[str]] = None,
    *,
    manager: Optional["SessionManager"] = None,
) -> None:
    """Release per-session metadata/trail/DAG/ontology singletons when a session closes.

    Catalog, trail, context, lineage, semantic, and DAG are stored under the exact
    session_id. Only that key is removed, so closing ``" sales "`` cannot drop the
    still-live ``"sales"`` entries. OntologyEngine stores ``session_id.strip()``;
    that shared entry is removed only when no other live session strips to the
    same id. ``_global`` is never removed.
    Lock order is ``aux_lock -> SessionManager._lock``: callers must NOT hold
    ``SessionManager._lock``. Each store's lock is taken first, then the liveness
    check AND ``mapping.pop`` run together inside the leaf ``SessionManager._lock``
    (nanosecond dict ops), so a successor session registered while we waited is
    never evicted and slow aux locks never block unrelated sessions. When no manager is available,
    ``active_session_ids`` (if given) is used for the liveness check.
    """
    if not isinstance(session_id, str) or not session_id or session_id == "_global":
        return
    mgr = manager if manager is not None else SessionManager._instance
    exact_gen: Optional[int] = None
    if mgr is not None:
        with mgr._lock:
            exact_gen = mgr._dirty_exact.get(session_id)
    exact_cleanups = []
    try:
        from app.copilot.analysis_trail import AnalysisTrailLedger
        exact_cleanups.append((AnalysisTrailLedger._lock, AnalysisTrailLedger._session_instances))
    except Exception:
        pass
    try:
        from app.catalog.meta_registry import MetaRegistry
        exact_cleanups.append((MetaRegistry._lock, MetaRegistry._session_instances))
    except Exception:
        pass
    try:
        from app.catalog.context_studio import ContextStudio
        exact_cleanups.append((ContextStudio._lock, ContextStudio._session_instances))
    except Exception:
        pass
    try:
        from app.catalog.lineage_tracker import LineageTracker, _lineage_session_instances
        exact_cleanups.append((LineageTracker._lock, _lineage_session_instances))
    except Exception:
        pass
    try:
        from app.catalog.semantic_store import SemanticMetricStore
        exact_cleanups.append((SemanticMetricStore._lock, SemanticMetricStore._session_instances))
    except Exception:
        pass
    try:
        from app.transform.pipeline_dag import PipelineDAG
        exact_cleanups.append((PipelineDAG._lock, PipelineDAG._session_instances))
    except Exception:
        pass
    for lock, mapping in exact_cleanups:
        # Popped objects are released only after BOTH locks are dropped, so
        # destructors / weakref callbacks never run under aux_lock or mgr._lock.
        removed = None
        try:
            with lock:
                if mgr is not None:
                    # Check + pop in one SessionManager._lock critical section so a
                    # successor registered concurrently can never lose its aux state.
                    with mgr._lock:
                        if session_id not in mgr._sessions:
                            removed = mapping.pop(session_id, None)
                elif active_session_ids is None or session_id not in set(active_session_ids):
                    removed = mapping.pop(session_id, None)
        except Exception:
            pass
        removed = None

    if mgr is not None and exact_gen is not None:
        # Generation check: a late reclaim must not erase a dirty mark written by a
        # newer drop of the same id.
        with mgr._lock:
            if session_id not in mgr._sessions and mgr._dirty_exact.get(session_id) == exact_gen:
                mgr._dirty_exact.pop(session_id, None)

    stripped = session_id.strip()
    if not stripped or stripped == "_global":
        return
    removed = None
    try:
        from app.ontology.ontology_engine import OntologyEngine
        with OntologyEngine._lock:
            if mgr is not None:
                with mgr._lock:
                    # O(1): _stripped_counts mirrors _sessions keyed by strip().
                    if mgr._stripped_counts.get(stripped, 0) <= 0:
                        removed = OntologyEngine._session_instances.pop(stripped, None)
                        mgr._dirty_stripped.pop(stripped, None)
            elif not any(
                isinstance(other, str) and other.strip() == stripped
                for other in (active_session_ids or ())
            ):
                removed = OntologyEngine._session_instances.pop(stripped, None)
    except Exception:
        # Ontology store unavailable: nothing to evict, but never leave the mark
        # behind (get_or_create_session would otherwise retry forever).
        if mgr is not None:
            with mgr._lock:
                if mgr._stripped_counts.get(stripped, 0) <= 0:
                    mgr._dirty_stripped.pop(stripped, None)
    removed = None


class SessionManager:
    """Singleton manager for multi-tenant in-memory analytical sessions with auto TTL eviction."""
    
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        start_thread = False
        with cls._lock:
            if cls._instance is None:
                cls._instance = super(SessionManager, cls).__new__(cls)
                cls._instance._sessions: Dict[str, SessionContext] = {}
                cls._instance._stripped_counts: Dict[str, int] = {}
                # Dirty generations (guarded by _lock): ids whose aux stores still
                # need eviction after the session was popped but not yet reclaimed.
                cls._instance._evict_seq: int = 0
                cls._instance._dirty_exact: Dict[str, int] = {}
                cls._instance._dirty_stripped: Dict[str, int] = {}
                start_thread = True
            inst = cls._instance
        if start_thread:
            # Thread.start() takes interpreter-level locks: never under cls._lock.
            inst._start_cleanup_thread()
        return inst

    def _track_add(self, sid: str) -> None:
        """Count a live session under its stripped id. Caller must hold ``self._lock``."""
        s = sid.strip()
        if s:
            self._stripped_counts[s] = self._stripped_counts.get(s, 0) + 1

    def _track_remove(self, sid: str) -> None:
        """Undo ``_track_add``. Caller must hold ``self._lock``."""
        s = sid.strip()
        if s:
            c = self._stripped_counts.get(s, 0) - 1
            if c <= 0:
                self._stripped_counts.pop(s, None)
            else:
                self._stripped_counts[s] = c

    def _mark_dirty(self, sid: str) -> None:
        """Flag ``sid`` aux stores as pending eviction. Caller must hold ``self._lock``."""
        self._evict_seq += 1
        seq = self._evict_seq
        if sid and sid != "_global":
            self._dirty_exact[sid] = seq
        s = sid.strip()
        if s and s != "_global" and self._stripped_counts.get(s, 0) <= 0:
            self._dirty_stripped[s] = seq

    def _is_dirty(self, sid: str, stripped: str) -> bool:
        """Caller must hold ``self._lock``."""
        return sid in self._dirty_exact or bool(
            stripped and stripped in self._dirty_stripped
            and self._stripped_counts.get(stripped, 0) <= 0
        )

    def get_or_create_session(self, session_id: Optional[str] = None) -> SessionContext:
        sid = session_id or str(uuid.uuid4())
        _validate_session_id(sid)
        stripped = sid.strip()
        with self._lock:
            existing = self._sessions.get(sid)
            if existing is not None:
                existing.touch()
                return existing
            dirty = self._is_dirty(sid, stripped)
        if dirty:
            # A previous incarnation is still being reclaimed: purge its aux state
            # before the new session can see it.
            _evict_session_aux_stores(sid, manager=self)
        # Slow init (mkdtemp, duckdb.connect) runs outside the leaf lock.
        new_sess = SessionContext(sid)
        while True:
            with self._lock:
                winner = self._sessions.get(sid)
                if winner is not None:
                    winner.touch()
                    break
                if not self._is_dirty(sid, stripped):
                    self._sessions[sid] = new_sess
                    self._track_add(sid)
                    return new_sess
            _evict_session_aux_stores(sid, manager=self)
        new_sess.close()
        return winner

    def get_session(self, session_id: str) -> Optional[SessionContext]:
        if session_id is not None:
            _validate_session_id(session_id)
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess:
                sess.touch()
            return sess

    def drop_session(self, session_id: str) -> bool:
        _validate_session_id(session_id)
        with self._lock:
            sess = self._sessions.pop(session_id, None)
            if sess is not None:
                self._track_remove(session_id)
                self._mark_dirty(session_id)
        if sess is None:
            return False
        # SessionManager._lock is a pure leaf lock: released before close() and
        # before waiting on any aux-store lock (order: aux_lock -> _lock).
        try:
            sess.close()
        finally:
            _evict_session_aux_stores(session_id, manager=self)
        return True

    def list_sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                {
                    "session_id": sid,
                    "created_at": sess.created_at,
                    "last_accessed_at": sess.last_accessed_at,
                    "datasets": list(sess.datasets.keys())
                }
                for sid, sess in self._sessions.items()
            ]

    def _cleanup_expired_sessions(self):
        with self._lock:
            expired_ids = [
                sid for sid, sess in self._sessions.items()
                if sess.is_expired(settings.SESSION_TTL_SECONDS)
            ]
            expired_sessions = [(sid, self._sessions.pop(sid)) for sid in expired_ids]
            for sid in expired_ids:
                self._track_remove(sid)
                self._mark_dirty(sid)
        for sid, sess in expired_sessions:
            try:
                sess.close()
            finally:
                _evict_session_aux_stores(sid, manager=self)

    def _start_cleanup_thread(self):
        def _loop():
            while True:
                time.sleep(60)
                try:
                    self._cleanup_expired_sessions()
                except Exception:
                    pass

        t = threading.Thread(target=_loop, daemon=True, name="SessionCleanerThread")
        t.start()
