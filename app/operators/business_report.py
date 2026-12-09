"""General reports over uploaded session tables; all computation runs in DuckDB.

No generated SQL identifiers from model guesses: validate schema membership, quote
identifiers, bind/escape literals, and use the existing read-only SQL operator.
"""
import json
import re
from contextlib import ExitStack, contextmanager
import duckdb
from app.cluster.session_manager import SessionManager

from app.config import settings
from app.engine.arrow_utils import ArrowUtils
from app.operators.sandbox import run_duckdb_sql
from app.schemas.requests import BusinessReportRequest
from app.nlg.narrative_builder import NarrativeBuilder
from app.engine.evidence import Stopwatch, structured_evidence


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def _query(session_id, sql, limit=2500):
    return run_duckdb_sql(session_id, sql, limit=limit, governed=True, endorsed_only=False, record_trail=False)['data']


def _ascii_lower(name: str) -> str:
    return "".join(chr(ord(c) + 32) if "A" <= c <= "Z" else c for c in name)


def _find_dataset(sess, table):
    """Latest registration among all ASCII-case-variant keys. A dict keeps the original insertion
    slot when `Sales` is re-registered after `sales`, so recency comes from loaded_at, not order."""
    target = _ascii_lower(table)
    best, best_rank = None, None
    for idx, (key, meta) in enumerate(sess.datasets.items()):
        if _ascii_lower(key) != target or getattr(meta, 'table', None) is None:
            continue  # DuckDB-native tables/views (no Arrow table) are read through the connection
        rank = (getattr(meta, 'loaded_at', 0.0), idx)
        if best_rank is None or rank >= best_rank:
            best, best_rank = meta, rank
    return best


_MISSING = "数据表不存在或会话已失效，请重新导入"


def _rows(cur, sql):
    res = cur.execute(sql)
    names = [d[0] for d in res.description]
    return [dict(zip(names, row)) for row in res.fetchall()]


def _exec_view_sql(sb, vsql):
    """Replay one CREATE VIEW statement on the sandbox; anything but a single CREATE is rejected."""
    stmts = duckdb.extract_statements(vsql)
    if len(stmts) != 1 or not vsql.lstrip().upper().startswith('CREATE '):
        raise duckdb.InvalidInputException('unsupported view definition')
    sb.execute(vsql)


_VIEW_HEADER_RE = re.compile(
    r'^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP(?:ORARY)?\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?'
    r'(?:"(?:""|[^"])*"|[^\s(.]+)(?:\s*\.\s*(?:"(?:""|[^"])*"|[^\s(.]+))*\s*(?:\([^)]*\))?\s+AS\b',
    re.IGNORECASE,
)


_TOKEN_RE = re.compile(
    r"(?P<ws>\s+|--[^\n]*|/\*[\s\S]*?\*/)"
    r"|(?P<lit>'(?:''|[^'])*'|\$(?P<tag>(?:[A-Za-z_][A-Za-z0-9_]*)?)\$[\s\S]*?\$(?P=tag)\$)"
    r'|(?P<ident>"(?:""|[^"])*")'
    r"|(?P<word>[A-Za-z_][A-Za-z0-9_$]*)"
    r"|(?P<punct>[\s\S])"
)


def _tokenize_sql(sql):
    """Single linear pass into atomic (kind, value) tokens: whitespace/comments dropped, string
    literals -> ('lit', ''), "quoted idents" -> one ('ident', unescaped-lowered) token, bare words
    -> ('word', lowered), everything else -> ('punct', char). Quoted contents are never re-scanned."""
    tokens, pos, n = [], 0, len(sql)
    while pos < n:
        m = _TOKEN_RE.match(sql, pos)
        if m is None:
            break
        pos = m.end()
        if m.group('ws') is not None:
            continue
        if m.group('lit') is not None:
            tokens.append(('lit', ''))
        elif m.group('ident') is not None:
            tokens.append(('ident', _ascii_lower(m.group('ident')[1:-1].replace('""', '"'))))
        elif m.group('word') is not None:
            tokens.append(('word', _ascii_lower(m.group('word'))))
        else:
            tokens.append(('punct', m.group('punct')))
    return tokens


def _match_temp_rel(tokens, i, target, visible_ctes=()):
    """True when tokens[i:] begins a relation reference that resolves to the temp object `target`:
    `t`, `main.t`, `temp.t`, `temp.main.t` (optionally after LATERAL/ONLY). Other catalogs
    (`memory.main.t`, `analytics.t`) and table-function calls are not temp refs. A bare name shadowed by a
    visible local CTE is not a temp ref; qualified names are never shadowed by CTEs."""
    n = len(tokens)
    while i < n and tokens[i] in (('word', 'lateral'), ('word', 'only')):
        i += 1
    parts = []
    while i < n and tokens[i][0] in ('word', 'ident'):
        parts.append(tokens[i][1])
        i += 1
        if i + 1 < n and tokens[i] == ('punct', '.') and tokens[i + 1][0] in ('word', 'ident'):
            i += 1
            continue
        break
    if not parts or len(parts) > 3 or (i < n and tokens[i] == ('punct', '(')):
        return False
    if len(parts) == 1:
        return parts[0] == target and parts[0] not in visible_ctes
    if len(parts) == 2:
        return parts[0] in ('main', 'temp') and parts[1] == target
    return parts[0] == 'temp' and parts[1] == 'main' and parts[2] == target


_FROM_RESET_KW = frozenset((
    'where', 'group', 'having', 'order', 'limit', 'offset', 'qualify', 'window', 'union',
    'intersect', 'except', 'select', 'values', 'set', 'fetch', 'returning'))
_SUBQUERY_KW = frozenset(('select', 'with', 'values', 'from', 'table'))
_FROM_ITEM_PREV_KW = frozenset(('from', 'join', 'lateral', 'only'))


def _new_frame(mode=False, activate_cte=None, rec_cte=None, rec_split=None):
    return {'mode': mode, 'ctes': set(), 'activate_cte': activate_cte,
            'cte_state': None, 'cte_recursive': False, 'cte_name': None,
            'rec_cte': rec_cte, 'rec_split': rec_split}


def _matching_paren(tokens, open_idx):
    """Index of the ')' paired with tokens[open_idx], or None when unclosed."""
    depth = 0
    for k in range(open_idx, len(tokens)):
        if tokens[k] == ('punct', '('):
            depth += 1
        elif tokens[k] == ('punct', ')'):
            depth -= 1
            if depth == 0:
                return k
    return None


def _find_recursive_split(tokens, open_idx):
    """For a CTE body opened at tokens[open_idx], the index of the first token of the recursive branch:
    right side of the LAST top-level `UNION [ALL|DISTINCT]` (UNION/EXCEPT are left-associative, INTERSECT binds
    tighter). A trailing top-level EXCEPT or UNION ... BY NAME makes the CTE non-recursive -> None."""
    close = _matching_paren(tokens, open_idx)
    if close is None:
        return None
    lo, hi = open_idx + 1, close
    while lo < hi and tokens[lo] == ('punct', '(') and _matching_paren(tokens, lo) == hi - 1:
        lo += 1
        hi -= 1
    split_idx, depth, j = None, 0, lo
    while j < hi:
        tok = tokens[j]
        if tok == ('punct', '('):
            depth += 1
        elif tok == ('punct', ')'):
            depth -= 1
        elif depth == 0 and tok == ('word', 'union'):
            k = j + 1
            if k < hi and tokens[k] in (('word', 'all'), ('word', 'distinct')):
                k += 1
            if tokens[k:k + 2] == [('word', 'by'), ('word', 'name')]:
                split_idx, j = None, k + 2
            else:
                split_idx, j = k, k
            continue
        elif depth == 0 and tok == ('word', 'except'):
            split_idx = None
        j += 1
    return split_idx


def _visible_ctes(frames, idx):
    vis = set()
    for f in frames:
        vis.update(f['ctes'])
        if f['rec_cte'] is not None and idx >= f['rec_split']:
            vis.add(f['rec_cte'])
    return vis


def _view_body_refs_unqualified(vsql, nm):
    """True when a view body reads `nm` as a relation (FROM/JOIN/comma-join/TABLE/PIVOT position)
    that resolves to the temp object: bare, `main.`/`temp.`/`temp.main.` qualified. String literals,
    comments, column names, aliases, quoted-identifier internals and `memory.main.<nm>` refs never match.
    Local CTEs (`WITH nm AS (...)`) shadow bare `nm` within their lexical paren scope (a non-recursive CTE
    is visible only after its own body, a RECURSIVE one inside it too); qualified refs are never shadowed."""
    m = _VIEW_HEADER_RE.match(vsql)
    tokens = _tokenize_sql(vsql[m.end():] if m else vsql)
    target = _ascii_lower(nm)
    frames = [_new_frame()]
    n = len(tokens)
    for i, (kind, val) in enumerate(tokens):
        cur = frames[-1]
        top = cur['mode']
        if top == 'cte_cols':
            if kind == 'punct' and val == '(':
                frames.append(_new_frame('cte_cols'))
            elif kind == 'punct' and val == ')':
                frames.pop()
            continue
        state = cur['cte_state']
        if state == 'after_body':
            if (kind, val) == ('punct', ','):
                cur['cte_state'] = 'name'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'name':
            if (kind, val) == ('word', 'recursive'):
                cur['cte_recursive'] = True
                continue
            if kind in ('word', 'ident'):
                cur['cte_name'], cur['cte_state'] = val, 'before_as'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'before_as':
            if (kind, val) == ('punct', '('):
                frames.append(_new_frame('cte_cols'))
                continue
            if (kind, val) == ('word', 'as'):
                cur['cte_state'] = 'after_as'
                continue
            if (kind, val) == ('word', 'using'):
                cur['cte_state'] = 'using_key'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'using_key':
            if (kind, val) == ('word', 'key'):
                cur['cte_state'] = 'using_key_cols'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'using_key_cols':
            if (kind, val) == ('punct', '('):
                frames.append(_new_frame('cte_cols'))
                cur['cte_state'] = 'expect_as'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'expect_as':
            if (kind, val) == ('word', 'as'):
                cur['cte_state'] = 'after_as'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        elif state == 'after_as':
            if kind == 'word' and val in ('not', 'materialized'):
                continue
            if (kind, val) == ('punct', '('):
                rec_split = _find_recursive_split(tokens, i) if cur['cte_recursive'] else None
                rec_cte = cur['cte_name'] if rec_split is not None else None
                frames.append(_new_frame(activate_cte=cur['cte_name'], rec_cte=rec_cte, rec_split=rec_split))
                cur['cte_state'] = 'after_body'
                continue
            cur['cte_state'], cur['cte_recursive'] = None, False
        if kind == 'punct':
            if val == '(':
                prev = tokens[i - 1] if i else ('', '')
                nxt = tokens[i + 1] if i + 1 < n else ('', '')
                if prev[0] == 'word' and prev[1] in ('extract', 'trim', 'substring', 'overlay'):
                    frames.append(_new_frame('func'))
                elif top is True and not (nxt[0] == 'word' and nxt[1] in _SUBQUERY_KW) and (
                        prev == ('punct', ',') or prev == ('punct', '(')
                        or (prev[0] == 'word' and prev[1] in _FROM_ITEM_PREV_KW)):
                    if _match_temp_rel(tokens, i + 1, target, _visible_ctes(frames, i + 1)):
                        return True
                    frames.append(_new_frame(True))
                else:
                    frames.append(_new_frame())
            elif val == ')':
                if len(frames) > 1:
                    done = frames.pop()
                    if done['activate_cte'] is not None:
                        frames[-1]['ctes'].add(done['activate_cte'])
            elif val == ',' and top is True:
                if _match_temp_rel(tokens, i + 1, target, _visible_ctes(frames, i + 1)):
                    return True
        elif kind == 'word':
            if val == 'with':
                if i and tokens[i - 1] in (('word', 'time'), ('word', 'timestamp')):
                    continue
                cur['cte_state'], cur['cte_recursive'] = 'name', False
            elif val == 'from' and top != 'func':
                if i and tokens[i - 1] == ('word', 'distinct'):
                    continue
                cur['mode'] = True
                if _match_temp_rel(tokens, i + 1, target, _visible_ctes(frames, i + 1)):
                    return True
            elif val in ('join', 'table', 'pivot', 'unpivot'):
                if _match_temp_rel(tokens, i + 1, target, _visible_ctes(frames, i + 1)):
                    return True
            elif val in _FROM_RESET_KW and top != 'func':
                cur['mode'] = False
    return False


def _replay_views_mixed(sb, temp_items, persistent_items, shadowed_names=()):
    """Replay temp (first) and persistent views in one topological fixpoint. Items are (schema, name, sql).
    Returns (failed_temp, failed_persistent). CatalogException waits for the next round; any other
    duckdb.Error is final. A persistent view whose body references a still-pending shadowed temp view by
    word-boundary identifier waits for it (ignoring memory.main.<name>), and a failed temp view drops the
    persistent object it would shadow, so no upper view can silently bind to the persistent base."""
    pending = [(True, *it) for it in temp_items] + [(False, *it) for it in persistent_items]
    failed_t, failed_p, failed_temp_names = [], [], set()
    shadowed = set(shadowed_names)
    while pending:
        pending_temp = {_ascii_lower(it[2]) for it in pending if it[0]}
        waiting, progressed = [], False
        for item in pending:
            is_temp, schema, name, vsql = item
            low = _ascii_lower(name)
            if not is_temp and schema == 'main' and low in failed_temp_names:
                failed_p.append(item)
                progressed = True
                continue
            if any(
                nm in shadowed and not (is_temp and nm == low)
                and _view_body_refs_unqualified(vsql, nm)
                for nm in pending_temp
            ):
                waiting.append(item)
                continue
            try:
                _exec_view_sql(sb, vsql)
            except duckdb.CatalogException:
                waiting.append(item)
                continue
            except duckdb.Error:
                (failed_t if is_temp else failed_p).append(item)
                if is_temp:
                    pending_temp.discard(low)
                    if schema == 'main':
                        failed_temp_names.add(low)
                        for kind in ('VIEW', 'TABLE'):
                            try:
                                sb.execute(f'DROP {kind} IF EXISTS memory.main.{quote(name)}')
                            except duckdb.Error:
                                pass
            else:
                if is_temp:
                    pending_temp.discard(low)
            progressed = True
        if not progressed:
            for item in waiting:
                (failed_t if item[0] else failed_p).append(item)
            break
        pending = waiting
    return failed_t, failed_p


# Types Arrow mirrors lossily (HUGEINT->DECIMAL, TIMETZ->TIME) or cannot export (VARIANT, ...).
_NATIVE_COPY_TYPES = ('VARIANT', 'TIME WITH TIME ZONE', 'TIMETZ', 'HUGEINT', 'UHUGEINT', 'BIT', 'INTERVAL',
                      'UNION', 'BIGNUM', 'VARINT')


def _lex_skip(s, i):
    """End index of the quoted run / comment starting at s[i], or None when s[i] starts neither."""
    c = s[i]
    if c in '"\'':
        j = i + 1
        while j < len(s):
            if s[j] == c:
                if s[j + 1:j + 2] == c:
                    j += 2
                    continue
                return j + 1
            j += 1
        return len(s)
    if s.startswith('--', i):
        nl = s.find('\n', i)
        return len(s) if nl < 0 else nl
    if s.startswith('/*', i):
        end = s.find('*/', i + 2)
        return len(s) if end < 0 else end + 2
    return None


_COLUMN_STOP_WORDS = frozenset(('GENERATED', 'DEFAULT', 'CHECK', 'REFERENCES', 'PRIMARY', 'UNIQUE', 'CONSTRAINT'))
_TABLE_CONSTRAINT_WORDS = frozenset(('PRIMARY', 'UNIQUE', 'CHECK', 'FOREIGN', 'CONSTRAINT'))
_WORD_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_$]*')


def _split_table_defs(tsql):
    """Top-level comma-separated fragments of the outer `(...)` of a CREATE TABLE statement."""
    i, n = 0, len(tsql)
    while i < n and tsql[i] != '(':
        i = _lex_skip(tsql, i) or i + 1
    if i >= n:
        return []
    frags, depth, start = [], 1, i + 1
    i += 1
    while i < n:
        end = _lex_skip(tsql, i)
        if end is not None:
            i = end
            continue
        c = tsql[i]
        if c == '(':
            depth += 1
        elif c == ')':
            depth -= 1
            if depth == 0:
                frags.append(tsql[start:i])
                return frags
        elif c == ',' and depth == 1:
            frags.append(tsql[start:i])
            start = i + 1
        i += 1
    return frags


def _skip_ws_comments(s, i):
    while i < len(s):
        if s[i].isspace():
            i += 1
        elif s.startswith('--', i) or s.startswith('/*', i):
            i = _lex_skip(s, i)
        else:
            break
    return i


def _extract_column_collations(tsql):
    """{ascii_lower(column): collation spec} read lexically from duckdb_tables().sql, the only catalog
    surface that keeps column-level COLLATE. Quotes, comments and nested parens (DEFAULT/CHECK/type
    arguments) are skipped, so a COLLATE inside them is never picked up."""
    collations = {}
    for frag in _split_table_defs(tsql or ''):
        i = _skip_ws_comments(frag, 0)
        if i >= len(frag):
            continue
        if frag[i] == '"':
            end = _lex_skip(frag, i)
            col, i = frag[i + 1:end - 1].replace('""', '"'), end
        else:
            m = re.compile(r'[^\s(),"\']+').match(frag, i)
            if not m:
                continue
            col, i = m.group(0), m.end()
            if col.upper() in _TABLE_CONSTRAINT_WORDS and (i >= len(frag) or frag[i].isspace() or frag[i] == '('):
                continue
        depth = 0
        while i < len(frag):
            end = _lex_skip(frag, i)
            if end is not None:
                i = end
                continue
            c = frag[i]
            if c == '(':
                depth += 1
            elif c == ')':
                depth -= 1
            elif depth == 0 and (c.isalpha() or c == '_') and not (i and (frag[i - 1].isalnum() or frag[i - 1] in '_$.')):
                word = _WORD_RE.match(frag, i).group(0)
                up = word.upper()
                if up in _COLUMN_STOP_WORDS:
                    break
                i += len(word)
                if up == 'COLLATE':
                    i = _skip_ws_comments(frag, i)
                    spec_start = i
                    while i < len(frag):
                        if frag[i] == '"':
                            i = _lex_skip(frag, i)
                        else:
                            m = _WORD_RE.match(frag, i)
                            if not m:
                                break
                            i = m.end()
                        if i < len(frag) and frag[i] == '.':
                            i += 1
                            continue
                        break
                    spec = frag[spec_start:i].strip()
                    if spec:
                        collations[_ascii_lower(col)] = spec
                    break
                continue
            i += 1
    return collations


def _mirror_table(sb, con, db, schema, tname, is_temp, tsql, n):
    """Recreate one base table on the sandbox with plain column definitions from DESCRIBE
    (preserving native DuckDB types and column COLLATE while omitting GENERATED expressions, sequence DEFAULTs,
    and table constraints), then copy evaluated row values. Persistent tables land in
    memory.<schema> (never temp.main); temp tables in temp.main."""
    q_src = f'{quote(db)}.{quote(schema)}.{quote(tname)}'
    q_dst = f'temp.{quote(schema)}.{quote(tname)}' if is_temp else f'memory.{quote(schema)}.{quote(tname)}'
    if not is_temp and schema != 'main':
        sb.execute(f'CREATE SCHEMA IF NOT EXISTS {quote(schema)}')
    cols_info = con.execute(f'DESCRIBE {q_src}').fetchall()
    if not cols_info:
        raise ValueError(_MISSING)
    collations = _extract_column_collations(tsql)
    col_defs = ', '.join(
        f'{quote(str(c[0]))} {c[1]}'
        + (f' COLLATE {collations[_ascii_lower(str(c[0]))]}' if _ascii_lower(str(c[0])) in collations else '')
        for c in cols_info
    )
    create_sql = (
        f'CREATE TEMP TABLE {quote(tname)} ({col_defs})'
        if is_temp
        else f'CREATE TABLE memory.{quote(schema)}.{quote(tname)} ({col_defs})'
    )
    sb.execute(create_sql)
    tmp = f'__mirror_{n}'
    if not any(k in str(c[1]).upper() for c in cols_info for k in _NATIVE_COPY_TYPES):
        try:
            arrow = ArrowUtils.fetch_table(con.execute(f'SELECT * FROM {q_src}'))
            sb.register(tmp, arrow)
            try:
                sb.execute(f'INSERT INTO {q_dst} SELECT * FROM {quote(tmp)}')
            finally:
                sb.unregister(tmp)
            return
        except duckdb.Error:
            sb.execute(f'DELETE FROM {q_dst}')  # fall back to the native row copy
    select_exprs, insert_exprs = [], []
    for cname, ctype, *_ in cols_info:
        qc = quote(str(cname))
        upper = str(ctype).upper()
        if 'TIME WITH TIME ZONE' in upper or 'TIMETZ' in upper:
            select_exprs.append(f'CAST({qc} AS VARCHAR)')
            insert_exprs.append(f'CAST(? AS {ctype})')
        else:
            select_exprs.append(qc)
            insert_exprs.append('?')
    rows = con.execute(f'SELECT {", ".join(select_exprs)} FROM {q_src}').fetchall()
    if rows:
        sb.executemany(f'INSERT INTO {q_dst} VALUES ({", ".join(insert_exprs)})', rows)


def _build_view_sandbox(sess, con, target):
    """Atomic in-memory snapshot of the session's SQL views on a fresh connection with external access
    off. Caller holds sess._lock. The shared connection is never reconfigured: DuckDB cannot turn
    enable_external_access back on, so it must stay True there. Raises ValueError(_MISSING) when the
    target cannot be rebuilt (external/unsafe view, or a bare registered relation)."""
    sb = duckdb.connect(':memory:')
    try:
        sb.execute('SET enable_external_access=false')
        sb.execute(f"SET memory_limit = '{int(settings.MAX_MEMORY_PER_SESSION_MB)}MB'")
        sb.execute(f'SET threads = {settings.DUCKDB_THREADS}')
        cur_db = con.execute('SELECT current_database()').fetchone()[0]
        persistent, temp = [], []
        for db, schema, name, is_temp, vsql in con.execute(
                'SELECT database_name, schema_name, view_name, temporary, sql FROM duckdb_views() WHERE NOT internal').fetchall():
            if not vsql or not str(vsql).strip():
                continue  # register()ed relation: only sess.datasets entries are mirrored, below
            if is_temp:
                temp.append((schema, name, vsql))
            elif db == cur_db:
                persistent.append((schema, name, vsql))
        all_sql = _ascii_lower(' '.join(v[2] for v in persistent + temp))
        for schema in {v[0] for v in persistent if v[0] != 'main'}:
            sb.execute(f'CREATE SCHEMA IF NOT EXISTS {quote(schema)}')

        tables = con.execute('SELECT database_name, schema_name, table_name, temporary, sql FROM duckdb_tables() '
                             'WHERE NOT internal ORDER BY temporary ASC').fetchall()
        dataset_keys = {_ascii_lower(k) for k, m in sess.datasets.items() if getattr(m, 'table', None) is not None}
        persistent_main_names = {_ascii_lower(v[1]) for v in persistent if v[0] == 'main'}
        for n, (db, schema, tname, is_temp, tsql) in enumerate(tables):
            low = _ascii_lower(tname)
            if not is_temp and db == cur_db and schema == 'main':
                persistent_main_names.add(low)
            if low not in all_sql and _ascii_lower(tname.replace('"', '""')) not in all_sql:
                continue  # not referenced by any view: do not copy unrelated tables
            if not is_temp and db != cur_db:
                continue
            if is_temp and low in dataset_keys:
                continue  # an Arrow dataset of the same name wins and is mirrored below
            _mirror_table(sb, con, db, schema, tname, is_temp, tsql, n)
        for _, meta in sorted(((i, m) for i, m in enumerate(sess.datasets.values())
                               if getattr(m, 'table', None) is not None),
                              key=lambda im: (getattr(im[1], 'loaded_at', 0.0), im[0])):
            sb.register(meta.name, meta.table)

        failed_temp, failed_persistent = _replay_views_mixed(sb, temp, persistent, persistent_main_names)
        in_temp = any(v[0] == 'main' and _ascii_lower(v[1]) == target for v in temp)
        failed = failed_temp if in_temp else failed_persistent
        if any(v[1] == 'main' and _ascii_lower(v[2]) == target for v in failed):
            raise ValueError(_MISSING)  # never fall back from a failed temp view to a same-name persistent one
        built = {_ascii_lower(str(r[0])) for r in sb.execute(
            "SELECT view_name FROM duckdb_views() WHERE NOT internal AND schema_name = 'main'").fetchall()}
        if target not in built:
            raise ValueError(_MISSING)
        return sb
    except BaseException:
        sb.close()
        raise


@contextmanager
def _bound_object(session_id, table):
    """Resolve `table` once and yield (run, canonical_name); `run(sql)` returns list-of-dict rows.

    Resolution follows DuckDB precedence: Arrow dataset, temp view, temp table, persistent view,
    persistent table; anything else (file paths, unknown names) raises ValueError before any SQL runs.
    - Arrow dataset: independent cursor, zero-copy register, session lock held.
    - SQL view (temp or persistent): snapshot rebuilt on a private in-memory connection with
      enable_external_access=false (see _build_view_sandbox); lock released once the snapshot exists.
      External CSV/Parquet views fail to rebuild and are rejected. The shared connection is untouched.
    - Temp base table: session connection (cursors cannot see temp objects), lock held.
    - Persistent base table: independent cursor, lock held.
    """
    if not isinstance(table, str) or not table.strip():
        raise ValueError(_MISSING)
    sess = SessionManager().get_session(session_id)
    if not sess:
        raise ValueError('session not found')
    con = sess.get_duckdb_conn()
    target = _ascii_lower(table)
    with ExitStack() as stack:
        lock = stack.enter_context(ExitStack())
        lock.enter_context(sess._lock)  # non-reentrant; released early for the sandbox branch
        meta = _find_dataset(sess, table)
        if meta is not None:
            cur = con.cursor()
            lock.callback(cur.close)
            cur.register(meta.name, meta.table)
            yield (lambda sql: _rows(cur, sql)), meta.name
            return
        cur_db = con.execute('SELECT current_database()').fetchone()[0]
        kinds = {}
        for db, schema, name, is_temp, vsql in con.execute(
                'SELECT database_name, schema_name, view_name, temporary, sql FROM duckdb_views() WHERE NOT internal').fetchall():
            if schema == 'main' and _ascii_lower(str(name)) == target and (is_temp or db == cur_db):
                if is_temp and not (vsql and str(vsql).strip()):
                    raise ValueError(_MISSING)  # bare register()ed relation outside sess.datasets
                kinds['temp_view' if is_temp else 'view'] = True
        for db, schema, name, is_temp in con.execute(
                'SELECT database_name, schema_name, table_name, temporary FROM duckdb_tables() WHERE NOT internal').fetchall():
            if schema == 'main' and _ascii_lower(str(name)) == target and (is_temp or db == cur_db):
                kinds['temp_table' if is_temp else 'table'] = True
        if 'temp_view' in kinds or ('view' in kinds and 'temp_table' not in kinds):
            sb = _build_view_sandbox(sess, con, target)
            stack.callback(sb.close)
            lock.close()
            yield (lambda sql: _rows(sb, sql)), table
            return
        if 'temp_table' in kinds:
            yield (lambda sql: _rows(con, sql)), table
            return
        if 'table' not in kinds:
            raise ValueError(_MISSING)
        cur = con.cursor()
        lock.callback(cur.close)
        yield (lambda sql: _rows(cur, sql)), table


def _check_reserved(schema):
    if any(r['column_name'] in ('__date', '__metric') for r in schema):
        raise ValueError('请先重命名保留字段 __date / __metric')


def _describe(run, safe):
    try:
        schema = run(f'DESCRIBE {safe}')
    except Exception as exc:
        raise ValueError(_MISSING) from exc
    _check_reserved(schema)
    return schema


def _schema(session_id, table):
    if not isinstance(table, str) or not table.strip():
        raise ValueError(_MISSING)
    safe = quote(table)
    try:
        with _bound_object(session_id, table) as (run, _):
            schema = run(f'DESCRIBE {safe}')
    except Exception as exc:
        raise ValueError(_MISSING) from exc
    _check_reserved(schema)
    return safe, schema


# --- discover_report: metric/time candidate ranking and ID-column exclusion ---
_ID_NAME_RULES = (
    re.compile(r'^id$', re.I), re.compile(r'.*_id$', re.I), re.compile(r'^id_.*', re.I),
    re.compile(r'.*_no$', re.I), re.compile(r'.*_code$', re.I), re.compile(r'.*[a-z]Id$'),
    re.compile(r'.*(编号|序号|主键).*'),
)
ID_MIN_NON_NULL_ROWS = 10          # integer uniqueness rule needs at least this many non-null rows
ID_DISTINCT_RATIO = 0.95           # integer column with distinct/non_null >= this is ID-like
MAX_PROFILED_COLUMNS = 200         # bound the single profiling query on very wide tables
_INT_TYPE = re.compile(r'^U?(TINY|SMALL|BIG|HUGE)?INT(EGER)?$')
_FLOAT_TYPE = re.compile(r'^(DOUBLE|FLOAT|REAL|DECIMAL(\(.*\))?|NUMERIC(\(.*\))?)$')
_METRIC_ALIASES = ['profit','利润','毛利','sales','销售额','revenue','收入','amount','金额']
_TIME_ALIASES = ['order_date','date','日期','订单日期','交易日期','timestamp','时间']


def _is_id_name(name):
    return any(rule.match(name) for rule in _ID_NAME_RULES)


def _is_numeric_type(ctype):
    return bool(_INT_TYPE.match(ctype) or _FLOAT_TYPE.match(ctype))


def _is_native_time(ctype):
    return ctype.startswith('DATE') or ctype.startswith('TIMESTAMP')


def _is_text_type(ctype):
    return ctype.startswith('VARCHAR') or ctype.startswith('CHAR') or ctype in ('TEXT', 'STRING')


def _candidate_columns(schema):
    """Numeric measures and potential time columns, in that order. Booleans and other types stay out
    so a DOUBLE sitting past column 200 is still profiled."""
    numeric, temporal, text = [], [], []
    for row in schema:
        ctype = row['column_type'].upper()
        if ctype.startswith('BOOL'):
            continue
        if _is_numeric_type(ctype):
            numeric.append(row)
        elif _is_native_time(ctype):
            temporal.append(row)
        elif _is_text_type(ctype):
            text.append(row)
    return numeric + temporal + text


def _profile_columns(run, table, schema):
    """Profile every numeric and potential time column. Batch only when the candidate set itself exceeds 200."""
    cols = _candidate_columns(schema)
    if not cols:
        return run(f'SELECT COUNT(*) AS total_rows FROM {table}')[0], []
    stats = {}
    for start in range(0, len(cols), MAX_PROFILED_COLUMNS):
        batch = cols[start:start + MAX_PROFILED_COLUMNS]
        parts = ['COUNT(*) AS total_rows'] if start == 0 else []
        for offset, row in enumerate(batch):
            i = start + offset
            q = quote(row['column_name'])
            ctype = row['column_type'].upper()
            parts.append(f'COUNT({q}) AS n{i}')
            parts.append(f'COUNT(DISTINCT {q}) AS d{i}')
            if _is_native_time(ctype) or _is_text_type(ctype):
                parts.append(f'COUNT(TRY_CAST({q} AS DATE)) AS p{i}')
        stats.update(run(f"SELECT {', '.join(parts)} FROM {table}")[0])
    return stats, cols


def _rank_candidates(schema, stats, cols):
    metric, time = [], []
    total = stats['total_rows'] or 0
    metric_lower = [a.lower() for a in _METRIC_ALIASES]
    time_lower = [a.lower() for a in _TIME_ALIASES]
    for i, r in enumerate(cols):
        name, ctype = r['column_name'], r['column_type'].upper()
        nn, dist = stats[f'n{i}'] or 0, stats[f'd{i}'] or 0
        is_int, is_float = bool(_INT_TYPE.match(ctype)), bool(_FLOAT_TYPE.match(ctype))
        if is_int or is_float:
            reasons, score = [], 0.5 if is_float else 0.3
            reasons.append('浮点/定点数值' if is_float else '整型数值')
            if name.lower() in metric_lower:
                score += 0.4; reasons.append('列名匹配常见指标')
            score += 0.2 * (nn / total if total else 0)
            if dist <= 1:
                score *= 0.1; reasons.append('常量列，缺少变化')
            elif dist <= 2:
                score *= 0.3; reasons.append('仅两个取值，疑似标志位')
            by_name = _is_id_name(name)
            by_card = is_int and nn >= ID_MIN_NON_NULL_ROWS and dist / nn >= ID_DISTINCT_RATIO
            excluded = by_name or by_card
            if excluded:
                score = 0.0
                reasons.append('疑似ID列（列名规则）' if by_name else f'疑似ID列（整型且不同值占比≥{ID_DISTINCT_RATIO:.0%}）')
            metric.append({'column': name, 'type': r['column_type'], 'score': round(score, 4), 'reason': '；'.join(reasons),
                           'excluded_as_id': excluded, 'non_null_rows': nn, 'distinct_count': dist})
        elif _is_native_time(ctype) or _is_text_type(ctype):
            parsed = int(stats.get(f'p{i}') or 0)
            named_time = name.lower() in time_lower
            if _is_native_time(ctype):
                if parsed > 0:
                    score, reason = 0.9, '日期/时间类型，且有可解析日期'
                else:
                    score, reason = 0.05, '日期/时间类型，但可解析日期行数为 0'
            else:
                ratio = parsed / nn if nn else 0
                if parsed > 0 and ratio >= 0.9:
                    score, reason = 0.55 * ratio, f'文本列，{ratio:.0%} 可解析为日期'
                elif named_time:
                    score, reason = 0.05, f'列名像时间字段，但可解析日期行数为 {parsed}'
                else:
                    continue
            if named_time and parsed > 0:
                score += 0.15
                reason += '；列名匹配常见时间字段'
            time.append({'column': name, 'type': r['column_type'], 'score': round(score, 4), 'reason': reason,
                         'parseable_dates': parsed})
    metric.sort(key=lambda x: -x['score'])
    time.sort(key=lambda x: ((x.get('parseable_dates') or 0) > 0, x['score']), reverse=True)
    return metric, time


def _endorsement(session_id, dataset_name):
    out = {'registered': False, 'status': 'unregistered', 'note': '', 'endorsed_by': None}
    try:
        from app.catalog.meta_registry import get_meta_registry
        asset = get_meta_registry(session_id).get_table(dataset_name)
        if asset is not None:
            out.update(registered=True, status=asset.endorsement_status, note=asset.endorsement_note, endorsed_by=asset.endorsed_by)
    except Exception:
        pass
    return out


def _context_hints(session_id, dataset_name):
    hints = {'guides': [], 'metrics': []}
    try:
        from app.catalog.context_studio import get_context_studio
        hints['guides'] = [{'name': g.name, 'title': g.title, 'scope': g.scope, 'endorsement_status': g.endorsement_status,
                            'tags': g.tags, 'content': g.content[:300]}
                           for g in get_context_studio(session_id).list_guides(target_name=dataset_name)]
    except Exception:
        pass
    try:
        from app.catalog.semantic_store import get_semantic_store
        hints['metrics'] = [{'name': m.name, 'display_name': m.display_name, 'aggregation_type': m.aggregation_type,
                             'formula': m.formula, 'numerator_metric': m.numerator_metric, 'denominator_metric': m.denominator_metric,
                             'endorsement_status': m.endorsement_status}
                            for m in get_semantic_store(session_id).list_metrics() if m.table_name == dataset_name]
    except Exception:
        pass
    return hints


def _suggest_time(time_candidates):
    parseable = [c for c in time_candidates if (c.get('parseable_dates') or 0) > 0]
    return parseable[0]['column'] if parseable else None


def discover_report(session_id, dataset_name, grain='month'):
    if grain not in ('day','week','month','quarter','year'):
        raise ValueError('未知时间粒度')
    if not isinstance(dataset_name, str) or not dataset_name.strip():
        raise ValueError(_MISSING)
    table = quote(dataset_name)
    # One bound snapshot for DESCRIBE, profiling and periods: a concurrent re-registration of the
    # same name cannot change the schema between steps.
    with _bound_object(session_id, dataset_name) as (run, canonical):
        schema = _describe(run, table)
        stats, profiled = _profile_columns(run, table, schema)
        metric_candidates, time_candidates = _rank_candidates(schema, stats, profiled)
        suggested_time = _suggest_time(time_candidates)
        periods = None
        if suggested_time:
            col = quote(suggested_time)
            periods = run(f"""WITH x AS (SELECT DATE_TRUNC('{grain}',MAX(TRY_CAST({col} AS DATE))) AS d FROM {table})
              SELECT CAST(d-INTERVAL '1 {grain}' AS DATE) AS base_start,CAST(d AS DATE) AS base_end,
              CAST(d AS DATE) AS current_start,CAST(d+INTERVAL '1 {grain}' AS DATE) AS current_end FROM x""")[0]
    names = [r['column_name'] for r in schema]
    numeric = [r['column_name'] for r in schema if any(t in r['column_type'] for t in ('INT','DOUBLE','FLOAT','DECIMAL','REAL'))]
    usable = [c for c in metric_candidates if not c['excluded_as_id']]
    aliases = {'metric':_METRIC_ALIASES, 'time_column':_TIME_ALIASES,
        'product':['product_id','sku','商品编号','商品','产品'], 'quantity':['quantity','qty','数量','销量'],
        'price':['unit_price','list_price','标价','单价'], 'discount':['discount','折扣率','discount_rate'],
        'sales':['sales','revenue','销售额','收入','amount','金额'], 'cost':['cogs','成本','销售成本'],
        'order':['order_id','订单号','订单编号']}
    suggestions={k:next((n for a in values for n in names if n.lower()==a.lower()),None) for k,values in aliases.items()}
    # Alias hits only add score inside _rank_candidates. They must not override excluded_as_id or an unparseable name.
    suggestions['metric'] = usable[0]['column'] if usable else None
    suggestions['time_column'] = suggested_time
    return {'columns':schema,'numeric_columns':numeric,'suggestions':suggestions,'periods':periods,
        'metric_candidates':metric_candidates,'time_candidates':time_candidates,
        'endorsement':_endorsement(session_id,canonical),'context_hints':_context_hints(session_id,canonical),
        'notice':'字段匹配只是候选，请确认业务含义；疑似ID/编号列已排除出首选指标。默认比较最新有记录期间与前一期；最新期间可能不完整。'
                 'generate_business_report 的报告指标按 SUM 计算，只适用于可加流量（sum）。'
                 '余额（closing_balance）与去重人数（distinct_count）不可相加分解，应走 compare_metric，不要使用 decompose_change。'
                 "比率（ratio）可走 compare_metric，或 decompose_change(mode='ratio' | 'ratio_dimension')。"
                 "可加流量（sum）可走 decompose_change(mode='dimension')。"
                 '请显式提供 time.complete_until 完整性水位。'}


def generate_business_report(req: BusinessReportRequest):
    clock=Stopwatch()
    table, schema=_schema(req.session_id,req.dataset_name)
    names={r['column_name'] for r in schema}
    chosen=[req.metric,req.time_column,*req.dimensions,*req.filters.keys(),*[v for k,v in req.mapping.model_dump().items() if k!='discount_scale' and v],req.filter_dimension]
    for col in chosen:
        if col is not None and col not in names:
            raise ValueError(f'字段不存在：{col}')
    metric=quote(req.metric); time=quote(req.time_column)
    filters=dict(req.filters)
    if req.filter_dimension: filters[req.filter_dimension]=req.filter_value
    filter_sql=(' WHERE '+' AND '.join(f'CAST({quote(k)} AS VARCHAR) = {literal(v)}' for k,v in filters.items())) if filters else ''
    source=f"WITH raw AS (SELECT *,TRY_CAST({time} AS DATE) AS __date,TRY_CAST({metric} AS DOUBLE) AS __metric FROM {table}{filter_sql}), valid AS (SELECT * FROM raw WHERE __date IS NOT NULL AND ISFINITE(__metric))"
    b=f"__date >= DATE '{req.base_start}' AND __date < DATE '{req.base_end}'"
    c=f"__date >= DATE '{req.current_start}' AND __date < DATE '{req.current_end}'"
    window=f"__date >= DATE '{req.base_start}' AND __date < DATE '{req.current_end}'"
    queries={}
    def query(key,sql,limit=2500):
        queries[key]=sql
        return _query(req.session_id,sql,limit)
    stats=query('comparison',source+f""", agg AS (SELECT COUNT(*) AS valid_rows,
        COALESCE(SUM(__metric) FILTER(WHERE {b}),0) AS base_value,COALESCE(SUM(__metric) FILTER(WHERE {c}),0) AS current_value,
        COUNT(*) FILTER(WHERE {b}) AS base_rows,COUNT(*) FILTER(WHERE {c}) AS current_rows,
        MIN(__date) AS observed_start,MAX(__date) AS observed_end FROM valid)
      SELECT *,current_value-base_value AS delta,(current_value-base_value)/NULLIF(ABS(base_value),0)*100 AS change_pct,
      (SELECT COUNT(*) FROM raw) AS total_rows,(SELECT COUNT(*) FROM raw WHERE __date IS NULL OR NOT COALESCE(ISFINITE(__metric),FALSE)) AS excluded_rows FROM agg""")[0]
    if not stats['base_rows'] or not stats['current_rows']:
        raise ValueError('基期或当期没有有效记录，请调整比较窗口；不将缺失期间冒充零业务')
    grain=req.grain
    series=query('time',source+f""", calendar AS (SELECT d::DATE AS period FROM GENERATE_SERIES(DATE_TRUNC('{grain}',DATE '{req.base_start}'),DATE_TRUNC('{grain}',DATE '{req.current_end}'-INTERVAL '1 day'),INTERVAL '1 {grain}') AS t(d)),
      g AS (SELECT DATE_TRUNC('{grain}',__date)::DATE AS period,SUM(__metric) AS value,COUNT(*) AS rows FROM valid WHERE {window} GROUP BY 1),
      s AS (SELECT c.period,g.value,COALESCE(g.rows,0) AS rows FROM calendar c LEFT JOIN g USING(period))
      SELECT a.*,a.value-LAG(a.value) OVER(ORDER BY a.period) AS previous_delta,
      (a.value-LAG(a.value) OVER(ORDER BY a.period))/NULLIF(ABS(LAG(a.value) OVER(ORDER BY a.period)),0)*100 AS previous_pct,
      {'NULL' if grain=='week' else 'a.value-b.value'} AS yoy_delta,
      {'NULL' if grain=='week' else '(a.value-b.value)/NULLIF(ABS(b.value),0)*100'} AS yoy_pct
      FROM s a LEFT JOIN s b ON b.period=(a.period-INTERVAL '1 year')::DATE ORDER BY a.period""")
    dims=[]
    for dim in req.dimensions:
        d=quote(dim)
        rows=query('dimension_'+dim,source+f""", g AS (SELECT CAST({d} AS VARCHAR) AS member,
          COALESCE(SUM(__metric) FILTER(WHERE {b}),0) AS base_value,COALESCE(SUM(__metric) FILTER(WHERE {c}),0) AS current_value
          FROM valid WHERE ({b}) OR ({c}) GROUP BY 1), ranked AS (SELECT *,current_value-base_value AS delta FROM g)
          SELECT *,SUM(delta) OVER() AS dimension_delta,COUNT(*) OVER() AS total_members FROM ranked ORDER BY ABS(delta) DESC LIMIT 50""")
        dims.append({'dimension':dim,'rows':rows,'truncated':bool(rows and rows[0]['total_members']>50)})
    anomalies=query('anomalies',source+f""", z AS (SELECT __date AS date,__metric AS value,
        (__metric-AVG(__metric) OVER())/NULLIF(STDDEV_POP(__metric) OVER(),0) AS z_score FROM valid WHERE ({b}) OR ({c}))
        SELECT *,COUNT(*) OVER() AS total_anomalies FROM z WHERE ABS(z_score)>=3 ORDER BY ABS(z_score) DESC LIMIT 20""")
    skipped=[]; checks=[f"排除 {stats['excluded_rows']} 行无法解析的日期/非有限指标值。",'指标采用 SUM；确认是可加总的流量指标，不是比例、快照余额或去重人数。',
        f'基期 {req.base_start} 至 {req.base_end}，当期 {req.current_start} 至 {req.current_end}；结束日不包含。',
        '无记录的时间桶保留为空，不自动补零；首末桶、最新期间及不等长窗口需核对完整性。同比只在报告时间窗含上一年同期时计算，周同比不计算；闰日需谨慎。','维度分别分解同一总变化，不可跨维度重复相加；Top 50 可能截断。']
    next_steps=['先核查日期、金额单位、退货和重复记录，以及两段期间是否完整可比。']
    for group in dims:
        if group['rows']:
            r=group['rows'][0];next_steps.append(f"沿 {group['dimension']} = {r['member']} 下钻：变化 {r['delta']:,.2f}；核对客户/商品/渠道明细。")
    if anomalies:next_steps.append('核查极端记录的原始凭证；|Z|≥3 只是候选异常，重尾数据可能不适用，不自动删除。')
    bridge=[];orders=[]
    mapping=req.mapping
    fields=['product','quantity','price','discount','sales','cost']
    missing=[k for k in fields if not getattr(mapping,k)]
    if missing:
        skipped.append('量价成本分解未执行，缺少字段映射：'+', '.join(missing))
    else:
        bridge,orders,profit_checks=_profit(req,table,filter_sql,b,c,query)
        checks.extend(profit_checks)
        if not bridge:skipped.append('量价分解未启用：映射字段或利润口径未通过校验，请看核查项。')
        else:
            r=next(x for x in bridge if x['scenario']=='reported')
            labels={'volume_effect':'销量','mix_effect':'商品组合','price_effect':'同品标价','discount_effect':'折扣','cost_effect':'单位成本','residual_effect':'金额公式差额'}
            for key in sorted(labels,key=lambda k:r.get(k) or 0)[:2]:
                if (r.get(key) or 0)<-.01:next_steps.append(f"{labels[key]}负向贡献 {r[key]:,.2f}：核对对应交易、合同、折扣审批或成本凭证；这是会计贡献，不是因果效应。")
    summary=NarrativeBuilder.generate_business_report_narrative(stats,req.metric)
    standardized=structured_evidence(
        operator='generate_business_report',method='sum_report_with_optional_profit_midpoint',
        session_id=req.session_id,dataset_name=req.dataset_name,parameters=req.model_dump(mode='json'),
        population={k:stats[k] for k in ['total_rows','valid_rows','excluded_rows','base_rows','current_rows']},
        metric_semantics={'kind':'sum','column':req.metric,'additive_over_time':True,'unit':'caller_defined'},
        time_semantics={'column':req.time_column,'grain':req.grain,'end_exclusive':True,'missing_bucket':'null','completeness':'unknown','contract':'legacy_report'},
        assumptions=['The caller declares an additive metric.'],
        warnings=checks+skipped+['Legacy report does not enforce completeness watermark; use compare_metric for the strict time contract.'],
        truncation={'truncated':any(g['truncated'] for g in dims) or bool(anomalies and anomalies[0]['total_anomalies']>len(anomalies)) or bool(orders and orders[0]['total_orders']>len(orders)),
            'dimension_limit':50,'anomaly_limit':20,'order_limit':20},
        sql=queries.values(),duration_ms=clock.ms())
    return {'session_id':req.session_id,'dataset_name':req.dataset_name,'summary':summary,'statistics':stats,'series':series,'dimensions':dims,
      'anomalies':anomalies,'profit_bridge':bridge,'checks':checks,'next_steps':next_steps,'skipped':skipped,
      'evidence':{**standardized,'request':req.model_dump(mode='json'),'queries':queries,'orders':orders,'method':'SUM contribution; hierarchical midpoint profit decomposition; population Z-score; no causal identification'}}


# Shared independent implementation; preserve the legacy report call signature.
from app.operators.profit_decomposition import profit_bridge as _profit
