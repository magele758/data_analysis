import os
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
from app.connectors.base import sql_string_literal

_DATASET_NAME_RE = re.compile(r"[\x00-\x1f;\"]")

class DatasetMeta:
    def __init__(
        self,
        name: str,
        arrow_table: Optional[pa.Table] = None,
        source_info: Optional[Dict[str, Any]] = None,
        *,
        row_count: Optional[int] = None,
        column_names: Optional[List[str]] = None,
        column_types: Optional[List[str]] = None,
        memory_bytes: Optional[int] = None,
        storage_kind: str = "arrow_memory",
    ):
        self.name = name
        self.storage_kind = storage_kind
        if storage_kind in {"parquet_view", "duckdb_table", "duckdb_view"}:
            arrow_table = None
            memory_bytes = 0
        elif isinstance(arrow_table, pa.RecordBatchReader):
            arrow_table = arrow_table.read_all()
        self.table = arrow_table
        if arrow_table is not None:
            row_count = len(arrow_table)
            column_names = arrow_table.column_names
            column_types = [str(field.type) for field in arrow_table.schema]
            memory_bytes = arrow_table.nbytes
        self.row_count = row_count or 0
        self.column_names = column_names or []
        self.column_types = column_types if column_types is not None else [""] * len(self.column_names)
        self.column_count = len(self.column_names)
        self.memory_bytes = memory_bytes or 0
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
    """Isolated workspace with a DuckDB connection, Arrow datasets, and local views."""
    
    def __init__(self, session_id: str):
        self.session_id = session_id
        self.created_at = time.time()
        self.last_accessed_at = time.time()
        self.datasets: Dict[str, DatasetMeta] = {}
        self._parquet_sources: Dict[str, tuple[str, Optional[str]]] = {}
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

    def register_parquet_view(
        self, name: str, parquet_path: str, source_info: Optional[Dict[str, Any]] = None
    ) -> DatasetMeta:
        quoted_name = _quote_dataset_name(name)
        path = os.path.realpath(parquet_path)
        if not os.path.isfile(path):
            raise FileNotFoundError(f"Parquet source for dataset {name!r} was not found")
        with self._lock:
            self.touch()
            con = self.get_duckdb_conn()
            previous = self._parquet_sources.get(name)
            if previous is None and con.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = 'main' "
                "AND table_catalog IN (current_database(), 'temp') AND lower(table_name) = lower(?)",
                [name],
            ).fetchone():
                raise ValueError(f"A workspace table or view named {name!r} already exists")

            external = con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]
            backing = None
            try:
                if external and not any(char in path for char in "*?["):
                    source = f"read_parquet({sql_string_literal(path)})"
                else:
                    backing = self._register_parquet_scan(con, path)
                    source = _quote_dataset_name(backing)
                meta = self._describe_table(name, source, "parquet_view", source_info)
                con.execute(f"CREATE OR REPLACE VIEW main.{quoted_name} AS SELECT * FROM {source}")
            except (OSError, ValueError, duckdb.Error):
                if backing is not None:
                    con.unregister(backing)
                raise ValueError(f"Parquet source for dataset {name!r} could not be read") from None
            self._parquet_sources[name] = (path, backing)
            self.datasets[name] = meta
            if previous and previous[1] is not None:
                con.unregister(previous[1])
            return meta

    def restrict_external_access(self) -> None:
        """Keep mounted Parquet views readable while disabling other external SQL access.

        The caller holds the session lock for this operation and the query.
        """
        con = self.get_duckdb_conn()
        if con.execute("SELECT current_setting('enable_external_access')").fetchone()[0]:
            # An allowed_paths entry would also permit direct file scans outside
            # the view, bypassing table endorsement. Expose only trusted scanners.
            for name, (path, backing) in list(self._parquet_sources.items()):
                if backing is not None:
                    continue
                try:
                    backing = self._register_parquet_scan(con, path)
                    meta = self.datasets[name]
                    projections = ", ".join(
                        f"CAST({_quote_identifier(column)} AS {data_type}) AS {_quote_identifier(column)}"
                        for column, data_type in zip(meta.column_names, meta.column_types)
                    )
                    con.execute(
                        f"CREATE OR REPLACE VIEW main.{_quote_dataset_name(name)} "
                        f"AS SELECT {projections} FROM {_quote_dataset_name(backing)}"
                    )
                except (OSError, ValueError, duckdb.Error):
                    if backing is not None:
                        con.unregister(backing)
                    continue
                self._parquet_sources[name] = (path, backing)
            con.execute("SET enable_external_access = false")

    @staticmethod
    def _register_parquet_scan(con, path: str) -> str:
        from pyarrow.dataset import dataset

        name = f"_parquet_{uuid.uuid4().hex}"
        con.register(name, dataset(path, format="parquet"))
        return name

    def _describe_table(self, name, reference, storage_kind, source_info):
        con = self.get_duckdb_conn()
        columns = con.execute(f"DESCRIBE SELECT * FROM {reference}").fetchall()
        rows = con.execute(f"SELECT count(*) FROM {reference}").fetchone()[0]
        return DatasetMeta(
            name, source_info=_redact_workspace_source(source_info), row_count=rows,
            column_names=[column[0] for column in columns],
            column_types=[column[1] for column in columns], storage_kind=storage_kind,
        )

    def sync_materialized_table(
        self, name: str, source_info: Optional[Dict[str, Any]] = None,
    ) -> Optional[DatasetMeta]:
        """Refresh the workspace and catalog metadata for a DuckDB relation."""
        with self._lock:
            self.touch()
            table = self.get_duckdb_conn().execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'main' AND table_catalog IN (current_database(), 'temp') "
                "AND lower(table_name) = lower(?) ORDER BY (table_catalog = 'temp') DESC",
                [name],
            ).fetchone()
            if table is None:
                return None
            name, table_type = table
            existing = self.datasets.get(name)
            if table_type == "VIEW" and existing is not None and existing.storage_kind in (
                "arrow_memory", "parquet_view"
            ):
                return existing
            if any(backing == name for _, backing in self._parquet_sources.values()):
                return None
            return self._sync_materialized_table(name, table_type, source_info)

    def _sync_materialized_table(self, name, table_type, source_info=None) -> DatasetMeta:
        from app.catalog.meta_registry import ColumnMeta, TableAsset, get_meta_registry

        storage_kind = "duckdb_view" if table_type == "VIEW" else "duckdb_table"
        existing = self.datasets.get(name)
        reference = "main." + _quote_identifier(name)
        meta = self._describe_table(
            name, reference, storage_kind,
            existing.source_info if source_info is None and existing is not None else source_info,
        )
        registry = get_meta_registry(self.session_id)
        asset = registry.get_table(name) or TableAsset(dataset_name=name, display_name=name)
        previous_columns = {column.name: column for column in asset.columns}
        asset.table_type = "VIEW" if table_type == "VIEW" else "TABLE"
        asset.row_count = meta.row_count
        asset.column_count = meta.column_count
        asset.columns = [
            previous_columns[col].model_copy(update={"data_type": dtype})
            if col in previous_columns else ColumnMeta(name=col, data_type=dtype)
            for col, dtype in zip(meta.column_names, meta.column_types)
        ]
        registry.register_table(asset)
        self.datasets[name] = meta
        return meta

    def list_tables_inventory(self) -> List[Dict[str, Any]]:
        with self._lock:
            self.touch()
            tables = self.get_duckdb_conn().execute(
                "SELECT table_name, table_type FROM information_schema.tables "
                "WHERE table_schema = 'main' AND table_catalog IN (current_database(), 'temp') "
                "ORDER BY table_name, (table_catalog = 'temp') DESC"
            ).fetchall()
            backing_tables = {backing for _, backing in self._parquet_sources.values()}
            for name, table_type in tables:
                if name not in self.datasets and name not in backing_tables:
                    self._sync_materialized_table(name, table_type)
            return [
                {
                    "dataset_name": meta.name,
                    "storage_kind": meta.storage_kind,
                    "row_count": meta.row_count,
                    "column_count": meta.column_count,
                    "columns": [
                        {"name": name, "type": dtype}
                        for name, dtype in zip(meta.column_names, meta.column_types)
                    ],
                    "memory_bytes": meta.memory_bytes,
                    "loaded_at": meta.loaded_at,
                    "source_info": meta.source_info,
                }
                for meta in self.datasets.values()
            ]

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
            self._parquet_sources.clear()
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
    return _quote_identifier(name)


def _quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _redact_source(source_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    info = dict(source_info or {})
    for key in ("conn_str", "connection_string", "password"):
        if key in info and isinstance(info[key], str):
            info[key] = "***"
    return info

_WORKSPACE_SENSITIVE_KEYS = {
    "connstr", "connectionstring", "password", "passwd", "dsn", "apikey", "token",
    "accesstoken", "refreshtoken", "secret", "secretkey", "authorization", "parquetpath", "filepath",
}


def _redact_workspace_source(source_info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    def redact(value):
        if isinstance(value, dict):
            return {
                key: "***" if re.sub(r"[^a-z]", "", key.lower()) in _WORKSPACE_SENSITIVE_KEYS else redact(item)
                for key, item in value.items()
            }
        if isinstance(value, (tuple, list)):
            return [redact(item) for item in value]
        if isinstance(value, str) and re.search(r"://[^/\s]*@", value):
            return "***"
        return value

    return ArrowUtils.json_safe_value(redact(source_info or {}))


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
