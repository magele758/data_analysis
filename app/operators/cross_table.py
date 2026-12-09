"""L2 Cross-table relationship discovery, fan-out safety guard, reconciliation, and join OLAP.

Design rule: every cross-table aggregate is computed after collapsing the *right* side to
one row per normalized key, so a duplicated dimension key can never multiply left-grain
measures (fan-out). Everything is deterministic DuckDB SQL; results are strict-JSON safe.
"""
import difflib
import math
import re
from typing import Any, Dict, List, Optional, Tuple

from app.cluster.session_manager import SessionManager
from app.engine.arrow_utils import ArrowUtils
from app.engine.sql_guard import safe_ident, safe_predicate, safe_table_ref

_NORMALIZE_MODES = ("exact", "lower_trim", "domain")
_AGGS = ("count", "sum", "avg", "min", "max", "count_distinct")
_MAX_EVAL_PAIRS = 15
_MAX_TOPICS = 25
_AUTO_TOPICS = 12
_TEXT_COL_HINTS = ("title", "name", "topic", "description")
_DOMAIN_NAME_RE = re.compile(r"domain|url|website|site|host", re.IGNORECASE)
_STOPWORDS = (
    "the", "and", "for", "are", "but", "not", "you", "all", "any", "can", "had", "her", "was",
    "one", "our", "out", "day", "get", "has", "him", "his", "how", "man", "new", "now", "old",
    "see", "two", "way", "who", "boy", "did", "its", "let", "put", "say", "she", "too", "use",
    "with", "that", "this", "from", "have", "they", "will", "your", "what", "when", "which",
    "their", "about", "into", "than", "then", "them", "these", "some", "would", "there", "could",
    "just", "like", "over", "also", "more", "most", "very", "been", "were", "why", "does",
    "http", "https", "www", "com", "after", "before", "here", "best", "top", "via", "says",
)


# --------------------------------------------------------------------------- helpers

def _js(obj: Any) -> Any:
    return ArrowUtils.json_safe_value(obj)


def _num(val: Any) -> Any:
    """Normalize DuckDB numeric (Decimal/HugeInt) to int/float for arithmetic."""
    return ArrowUtils.json_safe_value(val)


def _resolve(con_or_session: Any) -> Tuple[Any, Any]:
    """Return (duckdb_con, session_or_None) from a con, SessionContext, or session_id."""
    if isinstance(con_or_session, str):
        sess = SessionManager().get_session(con_or_session)
        if sess is None:
            raise ValueError(f"Session not found: {con_or_session}")
        return sess.get_duckdb_conn(), sess
    if hasattr(con_or_session, "get_duckdb_conn"):
        return con_or_session.get_duckdb_conn(), con_or_session
    return con_or_session, None


def _rows(con: Any, sql: str) -> List[tuple]:
    return con.execute(sql).fetchall()


def _records(con: Any, sql: str) -> List[Dict[str, Any]]:
    cur = con.execute(sql)
    cols = [d[0] for d in cur.description]
    return ArrowUtils.json_safe_records([dict(zip(cols, r)) for r in cur.fetchall()])


def _describe(con: Any, ref: str) -> List[Tuple[str, str]]:
    try:
        return [(r[0], str(r[1])) for r in _rows(con, f"DESCRIBE {ref}")]
    except Exception as exc:
        raise ValueError(f"Table not found or unreadable: {ref} ({exc})") from exc


_INT_RE = re.compile(r"^U?(TINYINT|SMALLINT|INTEGER|BIGINT|HUGEINT|INT)\b", re.IGNORECASE)


def _kind(type_name: str) -> str:
    t = type_name.strip().upper()
    if t.startswith(("VARCHAR", "TEXT", "STRING", "CHAR", "BPCHAR")):
        return "str"
    if _INT_RE.match(t):
        return "int"
    if t.startswith(("DOUBLE", "FLOAT", "REAL", "DECIMAL", "NUMERIC")):
        return "float"
    if t.startswith(("DATE", "TIMESTAMP", "TIME")):
        return "time"
    if t.startswith("BOOL"):
        return "bool"
    return "other"


def _check_mode(mode: str) -> str:
    if mode not in _NORMALIZE_MODES:
        raise ValueError(f"Invalid normalize_key {mode!r}: expected one of {list(_NORMALIZE_MODES)}")
    return mode


def _find_col(cols: List[Tuple[str, str]], name: str, what: str, table: str) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError(f"{what} must be a non-empty column name")
    for c, _ in cols:
        if c == name:
            return c
    for c, _ in cols:
        if c.lower() == name.lower():
            return c
    raise ValueError(f"{what} column '{name}' not found in table '{table}'")


def _pct(num: Any, den: Any) -> float:
    return round(float(num) * 100.0 / max(1.0, float(den)), 2)


def _sql_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# --------------------------------------------------------------------------- key normalization

def normalize_key_sql(col_expr: str, mode: str = "exact") -> str:
    """Return a DuckDB SQL expression normalizing a join key ('exact', 'lower_trim', 'domain')."""
    _check_mode(mode)
    base = f"CAST({col_expr} AS VARCHAR)"
    if mode == "exact":
        return base
    if mode == "lower_trim":
        return f"NULLIF(LOWER(TRIM({base})), '')"
    s = f"LOWER(TRIM({base}))"
    s = f"regexp_replace({s}, '^([a-z][a-z0-9+.-]*:)?//', '')"
    s = f"regexp_replace({s}, '^[^/?#]*@', '')"
    s = f"regexp_replace({s}, '(?s)[/?#:].*$', '')"
    s = f"regexp_replace({s}, '^www\\.', '')"
    s = f"regexp_replace({s}, '^\\.+|\\.+$', '', 'g')"
    return f"NULLIF({s}, '')"


# --------------------------------------------------------------------------- relation discovery

def _singular(name: str) -> str:
    n = name.lower()
    if n.endswith("ies") and len(n) > 3:
        return n[:-3] + "y"
    if n.endswith("s") and not n.endswith("ss") and len(n) > 1:
        return n[:-1]
    return n


def _name_score(lc: str, rc: str, ltab: str, rtab: str) -> float:
    ln, rn = lc.lower(), rc.lower()
    lt, rt = ltab.split(".")[-1].lower(), rtab.split(".")[-1].lower()
    if ln == rn:
        return 1.0 if ln.endswith("id") else 0.9
    if ln == "id" and rn.endswith("_id"):
        return 1.0 if rn[:-3] in (_singular(lt), lt) else 0.7
    if rn == "id" and ln.endswith("_id"):
        return 1.0 if ln[:-3] in (_singular(rt), rt) else 0.7
    if ln.endswith("_id") and rn.endswith("_id"):
        return 0.6
    return round(difflib.SequenceMatcher(None, ln, rn).ratio() * 0.5, 4)


def _measure_pair(con: Any, lref: str, rref: str, lcol: str, rcol: str, mode: str) -> Dict[str, Any]:
    nl = normalize_key_sql(safe_ident(lcol), mode)
    nr = normalize_key_sql(safe_ident(rcol), mode)
    sql = f"""
    WITH l AS (SELECT {nl} AS k FROM {lref}),
         r AS (SELECT {nr} AS k FROM {rref}),
         lk AS (SELECT k, COUNT(*) AS c FROM l WHERE k IS NOT NULL GROUP BY k),
         rk AS (SELECT k, COUNT(*) AS c FROM r WHERE k IS NOT NULL GROUP BY k)
    SELECT
      (SELECT COUNT(*) FROM l),
      (SELECT COUNT(*) FROM r),
      (SELECT COALESCE(SUM(c), 0) FROM lk),
      (SELECT COALESCE(SUM(c), 0) FROM rk),
      (SELECT COUNT(*) FROM lk),
      (SELECT COUNT(*) FROM rk),
      (SELECT COUNT(*) FROM lk JOIN rk ON lk.k = rk.k),
      (SELECT COALESCE(SUM(lk.c), 0) FROM lk JOIN rk ON lk.k = rk.k),
      (SELECT COALESCE(SUM(rk.c), 0) FROM lk JOIN rk ON lk.k = rk.k),
      (SELECT COALESCE(SUM(lk.c * rk.c), 0) FROM lk JOIN rk ON lk.k = rk.k)
    """
    (l_rows, r_rows, l_nn, r_nn, l_d, r_d, inter, l_matched, r_matched, inner_rows) = [
        _num(v) for v in _rows(con, sql)[0]
    ]
    joined_rows = inner_rows + (l_rows - l_matched)
    left_dup_free = l_nn == l_d
    right_dup_free = r_nn == r_d
    if inter == 0:
        cardinality = "disjoint"
    elif left_dup_free and right_dup_free:
        cardinality = "1:1"
    elif right_dup_free:
        cardinality = "N:1"
    elif left_dup_free:
        cardinality = "1:N"
    else:
        cardinality = "M:N"
    return {
        "left_col": lcol,
        "right_col": rcol,
        "left_key": lcol,
        "right_key": rcol,
        "normalize_key": mode,
        "left_rows": l_rows,
        "right_rows": r_rows,
        "left_non_null": l_nn,
        "right_non_null": r_nn,
        "left_distinct": l_d,
        "right_distinct": r_d,
        "intersection_distinct": inter,
        "jaccard": round(inter / max(1, l_d + r_d - inter), 4),
        "left_row_coverage_pct": _pct(l_matched, l_rows),
        "left_orphan_pct": _pct(l_rows - l_matched, l_rows),
        "right_row_coverage_pct": _pct(r_matched, r_rows),
        "right_orphan_pct": _pct(r_rows - r_matched, r_rows),
        "left_key_unique": bool(l_nn == l_rows and l_d == l_rows and left_dup_free),
        "right_key_unique": bool(r_nn == r_rows and r_d == r_rows and right_dup_free),
        "cardinality": cardinality,
        "joined_rows": joined_rows,
        "estimated_row_fanout": round(joined_rows / max(1, l_rows), 4),
        "fanout_risk": "high_inflation_risk" if joined_rows > l_rows else "safe",
    }


def discover_table_relations(
    session_id: str,
    left_table: str,
    right_table: str,
    max_candidates: int = 8,
) -> Dict[str, Any]:
    """Empirically discover and score candidate join keys, cardinality, coverage, orphan rate, and fan-out risk."""
    con, _ = _resolve(session_id)
    lref, rref = safe_table_ref(left_table), safe_table_ref(right_table)
    if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
        raise ValueError("max_candidates must be a positive integer")
    lcols, rcols = _describe(con, lref), _describe(con, rref)
    left_rows = _num(_rows(con, f"SELECT COUNT(*) FROM {lref}")[0][0])
    right_rows = _num(_rows(con, f"SELECT COUNT(*) FROM {rref}")[0][0])

    # (name_score, l_col, r_col, mode)  -- evaluation plan
    plan: List[Tuple[float, str, str, str]] = []
    for lc, lt in lcols:
        lk = _kind(lt)
        if lk not in ("str", "int"):
            continue
        for rc, rt in rcols:
            rk = _kind(rt)
            if rk not in ("str", "int"):
                continue
            score = _name_score(lc, rc, left_table, right_table)
            if lk == "str" and rk == "str" and _DOMAIN_NAME_RE.search(lc) and _DOMAIN_NAME_RE.search(rc):
                plan.append((1.1, lc, rc, "domain"))
                continue
            if lk != rk and score < 0.6:
                continue
            plan.append((score, lc, rc, "exact"))
    plan.sort(key=lambda p: (-p[0], p[1], p[2]))
    plan = plan[: max(_MAX_EVAL_PAIRS, max_candidates)]

    candidates: List[Dict[str, Any]] = []
    for name_score, lc, rc, mode in plan:
        try:
            m = _measure_pair(con, lref, rref, lc, rc, mode)
            lkind, rkind = _kind(dict(lcols)[lc]), _kind(dict(rcols)[rc])
            if mode == "exact" and lkind == "str" and rkind == "str" and m["left_row_coverage_pct"] < 100.0:
                alt = _measure_pair(con, lref, rref, lc, rc, "lower_trim")
                if alt["intersection_distinct"] > m["intersection_distinct"] or (
                    alt["left_row_coverage_pct"] > m["left_row_coverage_pct"]
                ):
                    m = alt
        except Exception:
            continue
        cov = m["left_row_coverage_pct"] / 100.0
        m["name_match_score"] = round(min(1.0, name_score), 4)
        m["match_score"] = round(0.45 * cov + 0.30 * m["jaccard"] + 0.25 * min(1.0, name_score), 4)
        candidates.append(m)

    candidates.sort(key=lambda c: (c["intersection_distinct"] > 0, c["match_score"], c["jaccard"]), reverse=True)
    candidates = candidates[:max_candidates]

    has_key = any(c["intersection_distinct"] > 0 for c in candidates)
    result: Dict[str, Any] = {
        "left_table": left_table,
        "right_table": right_table,
        "left_rows": left_rows,
        "right_rows": right_rows,
        "status": "ok" if has_key else "no_direct_key",
        "candidates": candidates,
    }
    if has_key:
        best = candidates[0]
        result["best_candidate"] = best
        result["recommended_join"] = {
            "left_key": best["left_col"],
            "right_key": best["right_col"],
            "normalize_key": best["normalize_key"],
            "cardinality": best["cardinality"],
            "left_join_safe": best["fanout_risk"] == "safe",
            "advice": (
                "LEFT JOIN is row-safe."
                if best["fanout_risk"] == "safe"
                else "Right key repeats: raw LEFT JOIN would inflate rows; use cross_table_join_olap(mode='key_join') or reconcile_tables, which dedupe the right side first."
            ),
        }
    else:
        result["recommended_mode"] = "keyword_alignment"
        result["advice"] = "No candidate key pair shares any value; align the tables by text/keywords (cross_table_join_olap mode='keyword_alignment')."
    return _js(result)


# --------------------------------------------------------------------------- join safety

def check_join_safety(
    con_or_session: Any,
    fact_table: str,
    dimension_joins: List[Dict[str, Any]],
    metric_col: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify row and metric fan-out before or during wide-table / star-join execution."""
    con, _ = _resolve(con_or_session)
    fact_ref = safe_table_ref(fact_table)
    joins: List[Tuple[str, str, str, str]] = []  # (name, dim_ref, bare, on)
    for j in dimension_joins or []:
        if not isinstance(j, dict) or "dim_table" not in j or "on" not in j:
            raise ValueError("dimension join requires 'dim_table' and 'on'")
        joins.append((j["dim_table"], safe_table_ref(j["dim_table"]), j["dim_table"].split(".")[-1], safe_predicate(j["on"])))

    fact_cols = _describe(con, fact_ref)
    metric: Optional[str] = None
    if metric_col:
        bare = metric_col.split(".")[-1]
        metric = _find_col(fact_cols, bare, "metric_col", fact_table)
        if _kind(dict(fact_cols)[metric]) not in ("int", "float"):
            raise ValueError(f"metric_col '{metric_col}' must be numeric")
    else:
        for c, t in fact_cols:
            if _kind(t) in ("int", "float") and c.lower() != "id" and not c.lower().endswith("_id"):
                metric = c
                break
    metric_expr = f"SUM({fact_ref}.{safe_ident(metric)})" if metric else "NULL"

    def probe(join_sql: str) -> Tuple[Any, Any]:
        row = _rows(con, f"SELECT COUNT(*), {metric_expr} FROM {fact_ref} {join_sql}")[0]
        return _num(row[0]), _num(row[1])

    base_rows, base_sum = probe("")
    clauses = [f"LEFT JOIN {ref} ON {on}" for _, ref, _, on in joins]
    joined_rows, joined_sum = probe(" ".join(clauses)) if clauses else (base_rows, base_sum)

    per_join: List[Dict[str, Any]] = []
    inflating: List[str] = []
    prev_rows = base_rows
    for idx, (name, ref, bare, on) in enumerate(joins):
        if len(joins) == 1:
            single_rows, cumulative = joined_rows, joined_rows
        else:
            try:
                single_rows = probe(clauses[idx])[0]
            except Exception:
                single_rows = None  # e.g. snowflake ON referencing another dimension
            cumulative = probe(" ".join(clauses[: idx + 1]))[0]
        matched = None
        try:
            matched = _num(_rows(
                con,
                f'SELECT COUNT(*) FILTER (WHERE "{bare}"."__cj_m") FROM {fact_ref} '
                f'LEFT JOIN (SELECT *, TRUE AS "__cj_m" FROM {ref}) AS "{bare}" ON {on}',
            )[0][0])
        except Exception:
            pass
        inflates = (single_rows is not None and single_rows > base_rows) or (
            single_rows is None and cumulative > prev_rows
        )
        if inflates:
            inflating.append(name)
        per_join.append({
            "dim_table": name,
            "single_join_rows": single_rows,
            "cumulative_rows": cumulative,
            "matched_rows": matched,
            "fanout_ratio": round(single_rows / max(1, base_rows), 4) if single_rows is not None else None,
            "inflating": bool(inflates),
        })
        prev_rows = cumulative

    metric_ratio = None
    if metric and base_sum not in (None, 0) and joined_sum is not None:
        metric_ratio = round(float(joined_sum) / float(base_sum), 4)
    safe = joined_rows == base_rows
    return _js({
        "safe": safe,
        "verdict": "safe" if safe else "fanout_detected",
        "fact_table": fact_table,
        "base_rows": base_rows,
        "joined_rows": joined_rows,
        "fanout_ratio": round(joined_rows / max(1, base_rows), 4),
        "metric_col": metric,
        "base_metric_sum": base_sum,
        "joined_metric_sum": joined_sum,
        "metric_inflation_ratio": metric_ratio,
        "inflating_joins": inflating,
        "joins": per_join,
    })


# --------------------------------------------------------------------------- reconciliation

def reconcile_tables(
    session_id: str,
    left_table: str,
    right_table: str,
    left_key: str,
    right_key: str,
    normalize_key: str = "exact",
    left_metric: Optional[str] = None,
    right_metric: Optional[str] = None,
    right_select_cols: Optional[List[str]] = None,
    amount_tolerance: float = 0.01,
    sample_limit: int = 20,
    materialize_matched_as: Optional[str] = None,
) -> Dict[str, Any]:
    """Reconcile two tables by exact/normalized/domain key with zero fan-out and optional enrichment materialization."""
    con, sess = _resolve(session_id)
    _check_mode(normalize_key)
    lref, rref = safe_table_ref(left_table), safe_table_ref(right_table)
    lcols, rcols = _describe(con, lref), _describe(con, rref)
    lk = _find_col(lcols, left_key, "left_key", left_table)
    rk = _find_col(rcols, right_key, "right_key", right_table)
    tol = float(amount_tolerance)
    if not math.isfinite(tol) or tol < 0:
        raise ValueError("amount_tolerance must be a finite number >= 0")
    if isinstance(sample_limit, bool) or not isinstance(sample_limit, int) or not 0 < sample_limit <= 1000:
        raise ValueError("sample_limit must be an integer in 1..1000")
    has_amount = bool(left_metric and right_metric)
    lm = _find_col(lcols, left_metric, "left_metric", left_table) if has_amount else None
    rm = _find_col(rcols, right_metric, "right_metric", right_table) if has_amount else None
    attrs = [_find_col(rcols, c, "right_select_cols", right_table) for c in (right_select_cols or [])]

    nl = normalize_key_sql(safe_ident(lk), normalize_key)
    nr = normalize_key_sql(safe_ident(rk), normalize_key)
    l_extra = f", CAST({safe_ident(lm)} AS DOUBLE) AS m" if has_amount else ""
    r_extra = f", CAST({safe_ident(rm)} AS DOUBLE) AS m" if has_amount else ""
    r_extra += "".join(f", {safe_ident(c)} AS a{i}" for i, c in enumerate(attrs))
    l_agg = ", SUM(m) AS s" if has_amount else ""
    r_agg = (", SUM(m) AS s" if has_amount else "") + "".join(f", ANY_VALUE(a{i}) AS a{i}" for i in range(len(attrs)))
    cte = f"""
    WITH lraw AS (SELECT {nl} AS k, CAST({safe_ident(lk)} AS VARCHAR) AS raw{l_extra} FROM {lref}),
         rraw AS (SELECT {nr} AS k, CAST({safe_ident(rk)} AS VARCHAR) AS raw{r_extra} FROM {rref}),
         lk AS (SELECT k, ANY_VALUE(raw) AS raw, COUNT(*) AS c{l_agg} FROM lraw WHERE k IS NOT NULL GROUP BY k),
         rk AS (SELECT k, ANY_VALUE(raw) AS raw, COUNT(*) AS c{r_agg} FROM rraw WHERE k IS NOT NULL GROUP BY k)
    """
    stats = [_num(v) for v in _rows(con, cte + """
    SELECT
      (SELECT COUNT(*) FROM lraw), (SELECT COUNT(*) FROM rraw),
      (SELECT COUNT(*) FROM lraw WHERE k IS NULL), (SELECT COUNT(*) FROM rraw WHERE k IS NULL),
      (SELECT COUNT(*) FROM lk), (SELECT COUNT(*) FROM rk),
      (SELECT COUNT(*) FROM lk WHERE c > 1), (SELECT COUNT(*) FROM rk WHERE c > 1),
      (SELECT COUNT(*) FROM lk JOIN rk ON lk.k = rk.k),
      (SELECT COALESCE(SUM(lk.c), 0) FROM lk JOIN rk ON lk.k = rk.k),
      (SELECT COALESCE(SUM(rk.c), 0) FROM lk JOIN rk ON lk.k = rk.k)
    """)[0]]
    (l_rows, r_rows, l_null, r_null, l_d, r_d, l_dup, r_dup, matched, l_matched_rows, r_matched_rows) = stats

    result: Dict[str, Any] = {
        "left_table": left_table,
        "right_table": right_table,
        "left_key": lk,
        "right_key": rk,
        "normalize_key": normalize_key,
        "left_rows": l_rows,
        "right_rows": r_rows,
        "left_distinct_keys": l_d,
        "right_distinct_keys": r_d,
        "left_null_keys": l_null,
        "right_null_keys": r_null,
        "left_duplicate_keys": l_dup,
        "right_duplicate_keys": r_dup,
        "matched_distinct_keys": matched,
        "left_matched_rows": l_matched_rows,
        "right_matched_rows": r_matched_rows,
        "left_only_distinct_keys": l_d - matched,
        "right_only_distinct_keys": r_d - matched,
        "match_rate_left_pct": _pct(matched, l_d),
        "match_rate_right_pct": _pct(matched, r_d),
        "left_row_match_rate_pct": _pct(l_matched_rows, l_rows),
        "right_row_match_rate_pct": _pct(r_matched_rows, r_rows),
    }

    if has_amount:
        totals = [_num(v) for v in _rows(con, cte + "SELECT (SELECT SUM(m) FROM lraw), (SELECT SUM(m) FROM rraw)")[0]]
        j = f"""{cte},
        j AS (SELECT COALESCE(lk.k, rk.k) AS k, lk.raw AS lraw, rk.raw AS rraw, lk.c AS lc, rk.c AS rc,
                     lk.s AS ls, rk.s AS rs
              FROM lk FULL OUTER JOIN rk ON lk.k = rk.k)
        """
        both = "lc IS NOT NULL AND rc IS NOT NULL"
        diff = "ABS(COALESCE(ls, 0) - COALESCE(rs, 0))"
        agg = [_num(v) for v in _rows(con, j + f"""
        SELECT COUNT(*) FILTER (WHERE {both} AND {diff} <= {tol!r}),
               COUNT(*) FILTER (WHERE {both} AND {diff} > {tol!r}),
               COALESCE(SUM(ls) FILTER (WHERE rc IS NULL), 0),
               COALESCE(SUM(rs) FILTER (WHERE lc IS NULL), 0)
        FROM j""")[0]]
        tl, tr = totals[0] or 0, totals[1] or 0
        result.update({
            "left_metric": lm,
            "right_metric": rm,
            "amount_tolerance": tol,
            "total_left_sum": round(float(tl), 6),
            "total_right_sum": round(float(tr), 6),
            "net_diff": round(float(tl) - float(tr), 6),
            "exact_amount_match_keys": agg[0],
            "amount_mismatch_keys": agg[1],
            "left_only_amount": round(float(agg[2]), 6),
            "right_only_amount": round(float(agg[3]), 6),
            "amount_mismatches_sample": _records(con, j + f"""
            SELECT k AS key, lraw AS left_value, rraw AS right_value, ls AS left_sum, rs AS right_sum,
                   ROUND(ls - rs, 6) AS diff
            FROM j WHERE {both} AND {diff} > {tol!r}
            ORDER BY {diff} DESC, k LIMIT {sample_limit}"""),
        })

    taken = {"key", "left_value", "left_rows", "right_rows"}
    attr_sel = ""
    for i, c in enumerate(attrs):
        alias = c if c not in taken else f"right_{c}"
        taken.add(alias)
        attr_sel += f", rk.a{i} AS {safe_ident(alias)}"
    result["matched_sample"] = _records(con, cte + f"""
        SELECT lk.k AS key, lk.raw AS left_value, lk.c AS left_rows, rk.c AS right_rows{attr_sel}
        FROM lk JOIN rk ON lk.k = rk.k ORDER BY lk.c DESC, lk.k LIMIT {sample_limit}""")
    result["left_only_sample"] = _records(con, cte + f"""
        SELECT lk.k AS key, lk.raw AS left_value, lk.c AS left_rows
        FROM lk WHERE NOT EXISTS (SELECT 1 FROM rk WHERE rk.k = lk.k)
        ORDER BY lk.c DESC, lk.k LIMIT {sample_limit}""")
    result["right_only_sample"] = _records(con, cte + f"""
        SELECT rk.k AS key, rk.raw AS right_value, rk.c AS right_rows{attr_sel}
        FROM rk WHERE NOT EXISTS (SELECT 1 FROM lk WHERE lk.k = rk.k)
        ORDER BY rk.c DESC, rk.k LIMIT {sample_limit}""")

    if materialize_matched_as:
        target_ref = safe_table_ref(materialize_matched_as)
        if target_ref.lower() in (lref.lower(), rref.lower()):
            raise ValueError("materialize_matched_as must differ from left_table and right_table")
        lnames = {c.lower() for c, _ in lcols}
        if "_reconcile_matched" in lnames:
            raise ValueError("left_table already has a '_reconcile_matched' column")
        used = set(lnames)
        r_sel, r_cols = "", ""
        for i, c in enumerate(attrs):
            alias = c
            if alias.lower() in used:
                alias = f"{right_table.split('.')[-1]}_{c}"
            n = 2
            while alias.lower() in used:
                alias = f"{right_table.split('.')[-1]}_{c}_{n}"
                n += 1
            used.add(alias.lower())
            r_cols += f", ANY_VALUE({safe_ident(c)}) AS {safe_ident(alias)}"
            r_sel += f", \"_rk\".{safe_ident(alias)}"
        lkey_expr = normalize_key_sql(f'"_l".{safe_ident(lk)}', normalize_key)
        con.execute(f"""
        CREATE OR REPLACE TABLE {target_ref} AS
        WITH _rk AS (
          SELECT {nr} AS "_k"{r_cols} FROM {rref} WHERE {nr} IS NOT NULL GROUP BY 1
        )
        SELECT "_l".*{r_sel}, ("_rk"."_k" IS NOT NULL) AS "_reconcile_matched"
        FROM {lref} AS "_l" LEFT JOIN _rk AS "_rk" ON {lkey_expr} = "_rk"."_k"
        """)
        m_rows, m_matched = [_num(v) for v in _rows(
            con, f'SELECT COUNT(*), COUNT(*) FILTER (WHERE "_reconcile_matched") FROM {target_ref}')[0]]
        if m_rows != l_rows:
            con.execute(f"DROP TABLE IF EXISTS {target_ref}")
            raise ValueError(f"Fan-out detected while materializing: {l_rows} -> {m_rows} rows")
        sync = getattr(sess, "sync_materialized_table", None)
        if callable(sync):
            sync(materialize_matched_as)
        result["materialized"] = {
            "table": materialize_matched_as,
            "rows": m_rows,
            "matched_rows": m_matched,
            "unmatched_rows": m_rows - m_matched,
            "fanout_ratio": round(m_rows / max(1, l_rows), 4),
            "columns": [r[0] for r in _rows(con, f"DESCRIBE {target_ref}")],
        }
    return _js(result)


# --------------------------------------------------------------------------- cross-table OLAP

def _resolve_ref(token: str, lcols, rcols, left_table: str, right_table: str, what: str) -> Tuple[str, str]:
    """Resolve 'tld' / 'right.tld' / 'left.stage' to (side, actual_column)."""
    t = (token or "").strip()
    if not t:
        raise ValueError(f"{what} must be a non-empty column name")
    if "." in t:
        prefix, col = t.split(".", 1)
        p = prefix.lower()
        if p in ("left", "l") or prefix == left_table.split(".")[-1]:
            return "left", _find_col(lcols, col, what, left_table)
        if p in ("right", "r") or prefix == right_table.split(".")[-1]:
            return "right", _find_col(rcols, col, what, right_table)
        raise ValueError(f"{what} {token!r}: unknown prefix {prefix!r} (use 'left.' or 'right.')")
    lower_l = {c.lower() for c, _ in lcols}
    if t.lower() in lower_l:
        return "left", _find_col(lcols, t, what, left_table)
    if t.lower() in {c.lower() for c, _ in rcols}:
        return "right", _find_col(rcols, t, what, right_table)
    raise ValueError(f"{what} column '{token}' not found in '{left_table}' or '{right_table}'")


def _key_join_olap(con, left_table, right_table, left_key, right_key, normalize_key, join_type,
                   dimensions, metrics, left_filter_sql, right_filter_sql, limit) -> Dict[str, Any]:
    if not left_key or not right_key:
        raise ValueError("key_join mode requires left_key and right_key")
    _check_mode(normalize_key)
    jt = (join_type or "left").lower()
    if jt not in ("left", "inner"):
        raise ValueError("join_type must be 'left' or 'inner'")
    lref, rref = safe_table_ref(left_table), safe_table_ref(right_table)
    lcols, rcols = _describe(con, lref), _describe(con, rref)
    lk = _find_col(lcols, left_key, "left_key", left_table)
    rk = _find_col(rcols, right_key, "right_key", right_table)

    dim_specs: List[Tuple[str, str, str]] = []  # side, col, alias
    used_alias: set = set()
    for d in dimensions or []:
        side, col = _resolve_ref(d, lcols, rcols, left_table, right_table, "dimension")
        alias = col if col.lower() not in used_alias else f"{side}_{col}"
        used_alias.add(alias.lower())
        dim_specs.append((side, col, alias))

    metric_specs: List[Tuple[str, Optional[str], str, str]] = []  # side, col, agg, alias
    metric_items = list((metrics or {}).items()) or [("*", "count")]
    for col_token, agg in metric_items:
        a = str(agg).lower()
        if a not in _AGGS:
            raise ValueError(f"Unsupported aggregation {agg!r}: expected one of {list(_AGGS)}")
        if col_token == "*":
            if a != "count":
                raise ValueError("'*' metric only supports 'count'")
            metric_specs.append(("left", None, "count", "row_count"))
            continue
        side, col = _resolve_ref(col_token, lcols, rcols, left_table, right_table, "metric")
        alias = f"{a}_{col}"
        metric_specs.append((side, col, a, alias))

    lpred = safe_predicate(left_filter_sql) if left_filter_sql else None
    rpred = safe_predicate(right_filter_sql) if right_filter_sql else None
    nl = normalize_key_sql(safe_ident(lk), normalize_key)
    nr = normalize_key_sql(safe_ident(rk), normalize_key)

    right_needed: List[str] = []
    for side, col in [(s, c) for s, c, _ in dim_specs] + [(s, c) for s, c, _, _ in metric_specs if c]:
        if side == "right" and col not in right_needed:
            right_needed.append(col)

    l_sql = f'SELECT *, {nl} AS "_lk" FROM {lref}' + (f" WHERE {lpred}" if lpred else "")
    r_cols_sql = "".join(f", ANY_VALUE({safe_ident(c)}) AS {safe_ident(c)}" for c in right_needed)
    r_where = f"({rpred}) AND " if rpred else ""
    r_sql = f'SELECT {nr} AS "_jk"{r_cols_sql} FROM {rref} WHERE {r_where}{nr} IS NOT NULL GROUP BY 1'
    from_sql = f'FROM ({l_sql}) AS "l" {jt.upper()} JOIN ({r_sql}) AS "r" ON "l"."_lk" = "r"."_jk"'

    sel: List[str] = []
    for side, col, alias in dim_specs:
        sel.append(f'"{"l" if side == "left" else "r"}".{safe_ident(col)} AS {safe_ident(alias)}')
    for side, col, a, alias in metric_specs:
        q = f'"{"l" if side == "left" else "r"}".{safe_ident(col)}' if col else "*"
        expr = "COUNT(DISTINCT " + q + ")" if a == "count_distinct" else f"{a.upper()}({q})"
        sel.append(f"{expr} AS {safe_ident(alias)}")
    k = len(dim_specs)
    group = ("GROUP BY " + ", ".join(str(i + 1) for i in range(k))) if k else ""
    if k:
        order = f"ORDER BY {k + 1} DESC NULLS LAST, 1"
    else:
        order = ""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 0 < limit <= 100000:
        raise ValueError("limit must be an integer in 1..100000")
    body = f"SELECT {', '.join(sel)} {from_sql} {group}"
    cur = con.execute(f"{body} {order} LIMIT {limit}")
    columns = [d[0] for d in cur.description]
    out_rows = ArrowUtils.json_safe_records([dict(zip(columns, r)) for r in cur.fetchall()])
    group_count = _num(_rows(con, f"SELECT COUNT(*) FROM ({body}) AS g")[0][0]) if k else 1

    left_rows = _num(_rows(con, f'SELECT COUNT(*) FROM ({l_sql}) AS "l"')[0][0])
    joined, matched = [_num(v) for v in _rows(
        con, f'SELECT COUNT(*), COUNT("r"."_jk") FROM ({l_sql}) AS "l" LEFT JOIN ({r_sql}) AS "r" ON "l"."_lk" = "r"."_jk"')[0]]
    r_total, r_distinct = [_num(v) for v in _rows(
        con, f"SELECT COUNT(*), COUNT(DISTINCT {nr}) FROM {rref}" + (f" WHERE {rpred}" if rpred else ""))[0]]
    return _js({
        "mode": "key_join",
        "left_table": left_table,
        "right_table": right_table,
        "left_key": lk,
        "right_key": rk,
        "normalize_key": normalize_key,
        "join_type": jt,
        "fanout_ratio": round(joined / max(1, left_rows), 4),
        "left_rows": left_rows,
        "matched_left_rows": matched,
        "unmatched_left_rows": left_rows - matched,
        "match_rate_pct": _pct(matched, left_rows),
        "right_duplicate_rows_collapsed": max(0, r_total - r_distinct),
        "group_count": group_count,
        "rows": out_rows,
        "columns": columns,
    })


def _pick_text_col(cols: List[Tuple[str, str]], table: str) -> str:
    strs = [c for c, t in cols if _kind(t) == "str"]
    for hint in _TEXT_COL_HINTS:
        for c in strs:
            if c.lower() == hint:
                return c
    for hint in _TEXT_COL_HINTS:
        for c in strs:
            if hint in c.lower():
                return c
    raise ValueError(f"No text column (title/name/topic/description) found in '{table}'; pass left_text_col/right_text_col")


def _keyword_alignment(con, left_table, right_table, left_text_col, right_text_col,
                       left_weight_col, topics, limit) -> Dict[str, Any]:
    lref, rref = safe_table_ref(left_table), safe_table_ref(right_table)
    lcols, rcols = _describe(con, lref), _describe(con, rref)
    lt = _find_col(lcols, left_text_col, "left_text_col", left_table) if left_text_col else _pick_text_col(lcols, left_table)
    rt = _find_col(rcols, right_text_col, "right_text_col", right_table) if right_text_col else _pick_text_col(rcols, right_table)
    wcol = _find_col(lcols, left_weight_col, "left_weight_col", left_table) if left_weight_col else None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        raise ValueError("limit must be a positive integer")

    caveats: List[str] = []
    topic_source = "provided"
    specs: List[Dict[str, Any]] = []
    if topics:
        for t in topics:
            if not isinstance(t, dict):
                raise ValueError("each topic must be an object {'topic': str, 'keywords': [str]}")
            name = str(t.get("topic") or "").strip()
            kws = [str(k).strip().lower() for k in (t.get("keywords") or []) if str(k).strip()]
            if not kws and name:
                kws = [name.lower()]
            if not name and kws:
                name = kws[0]
            if not name:
                raise ValueError("topic requires a 'topic' name or 'keywords'")
            specs.append({"topic": name, "keywords": list(dict.fromkeys(kws))})
        if len(specs) > _MAX_TOPICS:
            caveats.append(f"topics truncated to the first {_MAX_TOPICS}")
            specs = specs[:_MAX_TOPICS]
    else:
        topic_source = "auto_extracted"
        stop = ", ".join(_sql_str(w) for w in _STOPWORDS)
        toks = _rows(con, f"""
        SELECT w, COUNT(*) AS df FROM (
          SELECT DISTINCT rn, w FROM (
            SELECT rn, UNNEST(regexp_extract_all(LOWER(CAST(txt AS VARCHAR)), '[a-z][a-z0-9]{{2,}}')) AS w
            FROM (SELECT ROW_NUMBER() OVER () AS rn, {safe_ident(lt)} AS txt FROM {lref})
          )
        ) WHERE w NOT IN ({stop}) GROUP BY w ORDER BY df DESC, w LIMIT {_AUTO_TOPICS * 4}""")
        picked = [r for r in toks if r[1] >= 2] or list(toks)
        for w, _df in picked[:_AUTO_TOPICS]:
            specs.append({"topic": w, "keywords": [w]})
        if not specs:
            caveats.append("No latin keywords could be auto-extracted from left_text_col (CJK text needs explicit topics).")

    def stats(ref: str, col: str, weight: Optional[str]):
        if not specs:
            return {"n": 0, "w": None, "d": [], "dw": []}
        flags = [
            "(" + " OR ".join(f"contains(t, {_sql_str(k)})" for k in s["keywords"]) + ")" for s in specs
        ]
        sel = ["COUNT(t)"]
        sel.append("SUM(wt)" if weight else "NULL")
        sel += [f"SUM(CASE WHEN {f} THEN 1 ELSE 0 END)" for f in flags]
        if weight:
            sel += [f"SUM(CASE WHEN {f} THEN wt ELSE 0 END)" for f in flags]
        wexpr = f", CAST({safe_ident(weight)} AS DOUBLE) AS wt" if weight else ""
        row = [_num(v) for v in _rows(
            con, f"SELECT {', '.join(sel)} FROM (SELECT LOWER(CAST({safe_ident(col)} AS VARCHAR)) AS t{wexpr} FROM {ref})")[0]]
        k = len(specs)
        return {"n": row[0] or 0, "w": row[1], "d": row[2:2 + k], "dw": row[2 + k:2 + 2 * k] if weight else []}

    ls, rs = stats(lref, lt, wcol), stats(rref, rt, None)
    out: List[Dict[str, Any]] = []
    for i, s in enumerate(specs):
        demand = ls["d"][i] or 0
        supply = rs["d"][i] or 0
        d_share = round(demand * 100.0 / max(1, ls["n"]), 3)
        s_share = round(supply * 100.0 / max(1, rs["n"]), 3)
        row: Dict[str, Any] = {
            "topic": s["topic"],
            "keywords": s["keywords"],
            "demand_rows": demand,
            "supply_rows": supply,
            "demand_share_pct": d_share,
            "supply_share_pct": s_share,
        }
        basis_share = d_share
        if wcol:
            w = ls["dw"][i] or 0
            w_share = round(float(w) * 100.0 / max(1e-9, float(ls["w"] or 0)), 3) if ls["w"] else 0.0
            row["demand_weight"] = round(float(w), 4)
            row["demand_weight_share_pct"] = w_share
            basis_share = w_share
        row["opportunity_gap_index"] = round(basis_share / max(0.05, s_share), 3)
        out.append(row)
    out.sort(key=lambda r: (r["opportunity_gap_index"], r["demand_rows"]), reverse=True)
    return _js({
        "mode": "keyword_alignment",
        "left_table": left_table,
        "right_table": right_table,
        "left_text_col": lt,
        "right_text_col": rt,
        "left_weight_col": wcol,
        "demand_basis": "weight" if wcol else "rows",
        "topic_source": topic_source,
        "left_rows": ls["n"],
        "right_rows": rs["n"],
        "topics_evaluated": len(specs),
        "top_opportunity": out[0]["topic"] if out and out[0]["demand_rows"] > 0 else None,
        "rows": out[:limit],
        "columns": list(out[0].keys()) if out else [],
        "caveats": caveats,
    })


def cross_table_join_olap(
    session_id: str,
    mode: str = "key_join",
    left_table: str = "",
    right_table: str = "",
    left_key: Optional[str] = None,
    right_key: Optional[str] = None,
    normalize_key: str = "exact",
    join_type: str = "left",
    dimensions: Optional[List[str]] = None,
    metrics: Optional[Dict[str, str]] = None,
    left_filter_sql: Optional[str] = None,
    right_filter_sql: Optional[str] = None,
    left_text_col: Optional[str] = None,
    right_text_col: Optional[str] = None,
    left_weight_col: Optional[str] = None,
    topics: Optional[List[Dict[str, Any]]] = None,
    limit: int = 50,
) -> Dict[str, Any]:
    """Execute fan-out-proof cross-table OLAP ('key_join' or 'keyword_alignment' supply-demand gap)."""
    con, _ = _resolve(session_id)
    if mode == "key_join":
        return _key_join_olap(con, left_table, right_table, left_key, right_key, normalize_key, join_type,
                              dimensions, metrics, left_filter_sql, right_filter_sql, limit)
    if mode == "keyword_alignment":
        return _keyword_alignment(con, left_table, right_table, left_text_col, right_text_col,
                                  left_weight_col, topics, limit)
    raise ValueError(f"Unknown mode {mode!r}: expected 'key_join' or 'keyword_alignment'")


# --------------------------------------------------------------------------- star table (multi-table insight base)

def build_star_table(
    con_or_session: Any,
    target_name: str,
    fact_table: str,
    dimension_joins: List[Dict[str, Any]],
    allow_fanout: bool = False,
) -> Dict[str, Any]:
    """Materialize a fact x dimensions star table with zero fan-out.

    Accepts Materializer-style joins ({'dim_table','on','select_cols'}, guarded by check_join_safety)
    or safe-key joins ({'right_table','left_key','right_key','normalize_key','select_cols'}, right side
    is deduplicated per key so it cannot inflate the fact grain).
    """
    con, _ = _resolve(con_or_session)
    if not dimension_joins:
        raise ValueError("dimension_joins must contain at least one join")
    styles = {("dim_table" in j) for j in dimension_joins if isinstance(j, dict)}
    if len(styles) != 1 or not all(isinstance(j, dict) for j in dimension_joins):
        raise ValueError("dimension_joins must all use the same style: {'dim_table','on'} or {'right_table','left_key','right_key'}")
    fact_cols = [c for c, _ in _describe(con, safe_table_ref(fact_table))]

    if styles == {True}:
        from app.transform.materializer import Materializer

        res = Materializer.create_wide_table(con, target_name, fact_table, dimension_joins, allow_fanout=allow_fanout)
        return {
            "target_name": target_name,
            "source_tables": [fact_table] + [j["dim_table"] for j in dimension_joins],
            "dimension_columns": [c for c in res["columns"] if c not in fact_cols],
            "row_count": res["row_count"],
            "columns": res["columns"],
            "join_safety": res["join_safety"],
        }

    target_ref, fact_ref = safe_table_ref(target_name), safe_table_ref(fact_table)
    used = {c.lower() for c in fact_cols}
    joins_sql: List[str] = []
    selects: List[str] = []
    dim_cols: List[str] = []
    sources = [fact_table]
    for i, j in enumerate(dimension_joins):
        for req in ("right_table", "left_key", "right_key"):
            if req not in j:
                raise ValueError(f"dimension join requires '{req}'")
        mode = _check_mode(j.get("normalize_key", "exact"))
        rref = safe_table_ref(j["right_table"])
        bare_t = j["right_table"].split(".")[-1]
        rcols = _describe(con, rref)
        lk = _find_col([(c, "") for c in fact_cols], j["left_key"], "left_key", fact_table)
        rk = _find_col(rcols, j["right_key"], "right_key", j["right_table"])
        wanted = [_find_col(rcols, c.split(".")[-1], "select_cols", j["right_table"]) for c in (j.get("select_cols") or [])]
        if not wanted:
            wanted = [c for c, _ in rcols if c != rk]
        alias_t = f'"_d{i}"'
        lkey = f'"_f".{safe_ident(lk)}'
        cols_sql = "".join(f", ANY_VALUE({safe_ident(c)}) AS {safe_ident(c)}" for c in wanted)
        nr = normalize_key_sql(safe_ident(rk), mode)
        joins_sql.append(
            f'LEFT JOIN (SELECT {nr} AS "_jk"{cols_sql} FROM {rref} WHERE {nr} IS NOT NULL GROUP BY 1) AS {alias_t} '
            f'ON {normalize_key_sql(lkey, mode)} = {alias_t}."_jk"'
        )
        for c in wanted:
            alias = c
            n = 2
            if alias.lower() in used:
                alias = f"{bare_t}_{c}"
            while alias.lower() in used:
                alias = f"{bare_t}_{c}_{n}"
                n += 1
            used.add(alias.lower())
            dim_cols.append(alias)
            selects.append(f"{alias_t}.{safe_ident(c)} AS {safe_ident(alias)}")
        sources.append(j["right_table"])
    con.execute(
        f'CREATE OR REPLACE TABLE {target_ref} AS SELECT "_f".*, {", ".join(selects) or "NULL AS _none"} '
        f'FROM {fact_ref} AS "_f" {" ".join(joins_sql)}'
    )
    base = _num(_rows(con, f"SELECT COUNT(*) FROM {fact_ref}")[0][0])
    joined = _num(_rows(con, f"SELECT COUNT(*) FROM {target_ref}")[0][0])
    if joined != base:
        con.execute(f"DROP TABLE IF EXISTS {target_ref}")
        raise ValueError(f"Fan-out detected: {base} -> {joined} rows after key join")
    return _js({
        "target_name": target_name,
        "source_tables": sources,
        "dimension_columns": dim_cols,
        "row_count": joined,
        "columns": [r[0] for r in _rows(con, f"DESCRIBE {target_ref}")],
        "join_safety": {
            "safe": True,
            "verdict": "safe",
            "base_rows": base,
            "joined_rows": joined,
            "fanout_ratio": round(joined / max(1, base), 4),
            "dedup_applied": True,
            "inflating_joins": [],
        },
    })
