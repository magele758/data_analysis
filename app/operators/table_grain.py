"""Profile table grain and measure additivity from full-table DuckDB counts."""
import re
from dataclasses import dataclass
from itertools import chain, combinations, islice, product, zip_longest
from math import prod
from typing import Any, Dict

from app.cluster.session_manager import SessionManager

_TIME_NAME = re.compile(
    r"(?:^|_)(?:date|time|timestamp|ts|datetime|period|day|week|month|quarter|year|ds)(?:_|$)"
    r"|时间|日期|周期|月份|季度|年份", re.IGNORECASE
)
_PERIOD_NAME = re.compile(
    r"(?:^|_)(?:period|day|week|month|quarter|year)(?:_|$)|日期|周期|账期|月份|季度|年份",
    re.IGNORECASE,
)
_IDENTIFIER_NAME = re.compile(
    r"(?:^|_)(?:id|key|code|uuid|sku|identifier|no)(?:_|$)"
    r"|^(?:customer|entity|account|user|merchant|client|product|company)$|编号|编码|标识|主键|外键",
    re.IGNORECASE,
)
_DOMAIN_NAME = re.compile(r"domain|url|website|host|site|域名|网址|网站", re.IGNORECASE)
_DOMAIN_VALUE = re.compile(
    r"(?:https?://)?(?:[\w-]+\.)+(?:[^\W\d_][\w-]*)(?::[0-9]+)?(?:[/?#][^\s]*)?",
    re.IGNORECASE,
)
_PERIOD_VALUE = re.compile(r"(?:19|20)[0-9]{2}-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12][0-9]|3[01]))?")
_TIMESTAMP_VALUE = re.compile(r"(?:19|20)[0-9]{2}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}.*")
_NUMERIC_TYPE = re.compile(r"U?(?:TINY|SMALL|BIG|HUGE)?INT(?:EGER)?$|DECIMAL\(|FLOAT|DOUBLE|REAL")
_DIMENSION_NAME = re.compile(
    r"(?:^|_)(?:category|channel|country|region|segment|status|type)(?:_|$)|类别|地区|渠道|状态",
    re.IGNORECASE,
)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@dataclass
class _Column:
    name: str
    data_type: str
    non_null: int = 0
    distinct: int = 0
    null_rate: float = 0
    temporal: bool = False
    period: bool = False
    domain: bool = False

    @property
    def identifier(self) -> bool:
        return not self.temporal and (self.domain or bool(_IDENTIFIER_NAME.search(self.name)))

    @property
    def measure(self) -> bool:
        return (
            not (self.temporal or self.identifier or _DIMENSION_NAME.search(self.name))
            and bool(_NUMERIC_TYPE.match(self.data_type))
        )

    @property
    def role(self) -> str:
        if self.temporal:
            return "temporal"
        if self.identifier:
            return "domain" if self.domain else "identifier"
        return "measure" if self.measure else "attribute"


def _classify_columns(con, reference, columns, counts, row_count):
    text_columns = [column for column in columns if column.data_type == "VARCHAR"]
    samples = con.execute(
        f"SELECT {', '.join(_quoted(column.name) for column in text_columns)} FROM {reference} LIMIT 256"
    ).fetchall() if text_columns and row_count else []
    sample_values = {
        column.name: [str(val).strip() for val in values if val is not None and str(val).strip()]
        for column, values in zip(text_columns, zip(*samples))
    }
    for index, column in enumerate(columns):
        column.non_null, column.distinct, midnight_count = counts[1 + 3 * index:4 + 3 * index]
        column.null_rate = (row_count - column.non_null) / row_count if row_count else 0.0
        values = sample_values.get(column.name, [])
        period_values = bool(values) and all(_PERIOD_VALUE.fullmatch(value) for value in values)
        timestamp_values = bool(values) and all(_TIMESTAMP_VALUE.fullmatch(value) for value in values)
        domain_values = bool(values) and all(_DOMAIN_VALUE.fullmatch(value) for value in values)
        column.domain = bool(_DOMAIN_NAME.search(column.name)) or domain_values
        column.period = (
            column.data_type == "DATE"
            or bool(_PERIOD_NAME.search(column.name))
            or period_values
            or (midnight_count is not None and midnight_count == column.non_null > 0)
        )
        column.temporal = column.period or column.data_type.startswith(("TIME", "DATE")) or (
            bool(_TIME_NAME.search(column.name)) or timestamp_values
        )


def _candidate_combos(columns, keys, row_count, max_combo_size):
    if max_combo_size < 2 or not row_count:
        return []
    eligible = [
        column for column in columns
        if column.name not in keys and not column.measure
        and column.distinct > 1 and (row_count - column.non_null) * 100 < row_count * 2
    ]
    eligible.sort(key=lambda col: (not col.identifier, not col.temporal, -col.distinct))

    # Check entity-period pairs even when a few duplicate rows make exact uniqueness impossible.
    snapshot_pairs = list(islice(
        (
            (entity.name, period.name)
            for entity, period in product(
                (col for col in eligible if col.identifier),
                (col for col in eligible if col.period),
            )
            if row_count * 2 >= entity.distinct * 3
            and entity.distinct * period.distinct * 100 >= row_count * 98
        ),
        4,
    ))
    seen = {frozenset(pair) for pair in snapshot_pairs}

    def eligible_combinations(size):
        for combo in combinations(eligible, size):
            if prod(column.distinct for column in combo) >= row_count:
                names = tuple(column.name for column in combo)
                if frozenset(names) not in seen:
                    yield names

    combos_by_size = [eligible_combinations(size) for size in range(2, max_combo_size + 1)]
    other_combos = (combo for combo in chain.from_iterable(zip_longest(*combos_by_size)) if combo)
    return list(islice(chain(snapshot_pairs, other_combos), 10))


def profile_table_grain(
    session_id: str,
    dataset_name: str,
    max_combo_size: int = 2,
) -> Dict[str, Any]:
    """Find exact candidate keys and classify the table from its schema and grain."""
    if max_combo_size not in (1, 2, 3):
        raise ValueError("max_combo_size must be between 1 and 3")
    sess = SessionManager().get_session(session_id)
    if sess is None:
        raise ValueError(f"Session {session_id!r} not found")
    if not sess.get_dataset_meta(dataset_name) and not sess.sync_materialized_table(dataset_name):
        raise ValueError(f"Dataset {dataset_name!r} not found in session {session_id!r}")

    reference = _quoted(dataset_name)
    con = sess.get_duckdb_conn()
    with sess._lock:
        columns = [
            _Column(name, data_type)
            for name, data_type, *_ in con.execute(f"DESCRIBE SELECT * FROM {reference}").fetchall()
        ]
        aggregates = ["count(*)"]
        for column in columns:
            q = _quoted(column.name)
            midnight_count = (
                f"count(*) FILTER (WHERE CAST({q} AS TIME) = TIME '00:00:00')"
                if column.data_type.startswith("TIMESTAMP") else "NULL"
            )
            aggregates.extend((f"count({q})", f"count(DISTINCT {q})", midnight_count))
        counts = con.execute(f"SELECT {', '.join(aggregates)} FROM {reference}").fetchone()
        row_count = counts[0]
        _classify_columns(con, reference, columns, counts, row_count)

        keys = [
            column.name for column in columns
            if row_count and column.non_null == column.distinct == row_count
        ]
        combos = _candidate_combos(columns, keys, row_count, max_combo_size)
        unique_counts = ()
        if combos:
            composite_aggregates = []
            for combo in combos:
                fields = ", ".join(f"k{i} := {_quoted(name)}" for i, name in enumerate(combo))
                non_null = " AND ".join(f"{_quoted(name)} IS NOT NULL" for name in combo)
                composite_aggregates.append(
                    f"count(DISTINCT struct_pack({fields})) FILTER (WHERE {non_null})"
                )
            unique_counts = con.execute(
                f"SELECT {', '.join(composite_aggregates)} FROM {reference}"
            ).fetchone()

    composite_keys = [list(combo) for combo, count in zip(combos, unique_counts) if count == row_count]
    by_name = {column.name: column for column in columns}
    periods = [column.name for column in columns if column.temporal]
    domains = [column.name for column in columns if column.domain]
    measures = [column.name for column in columns if column.measure]
    repeated_entities = {
        column.name for column in columns
        if column.identifier and column.distinct and row_count * 2 >= column.distinct * 3
    }
    snapshot = next(
        (
            (entity, period)
            for combo, count in zip(combos, unique_counts)
            if len(combo) == 2 and count * 100 >= row_count * 98
            for entity, period in (combo, combo[::-1])
            if entity in repeated_entities and by_name[period].period
        ),
        None,
    )

    additivity_hints = []
    if snapshot and measures:
        role = "periodic_snapshot"
        entity, period = snapshot
        grain = f"每个 {entity} 在每个 {period} 周期约一行"
        additivity_hints.append(
            f"快照度量 {', '.join(measures)} 不可按 {entity} 跨 {period} 周期直接 SUM。"
            f"应固定 {period}，或先为每个 {entity} 选定期末记录。"
        )
    else:
        non_temporal_keys = [key for key in keys if not by_name[key].temporal]
        if periods and repeated_entities:
            role = "event_stream"
        elif non_temporal_keys and len(measures) * 2 < len(columns):
            role = "dimension_or_entity"
        elif measures and (composite_keys or any(column.identifier for column in columns)):
            role = "fact"
        elif row_count <= 500:
            role = "summary_or_lookup"
        else:
            role = "fact" if measures else "dimension_or_entity"

        if keys:
            grain = f"每个 {keys[0]} 一行"
        elif composite_keys:
            grain = f"每个 ({', '.join(composite_keys[0])}) 组合一行"
        else:
            grain = "未找到唯一行粒度"

    return {
        "dataset_name": dataset_name,
        "row_count": row_count,
        "column_count": len(columns),
        "table_role": role,
        "grain_summary": grain,
        "primary_key_candidates": keys,
        "composite_key_candidates": composite_keys,
        "domain_columns": domains,
        "temporal_columns": periods,
        "additivity_hints": additivity_hints,
        "columns": [
            {
                "name": column.name,
                "type": column.data_type,
                "role": column.role,
                "non_null_count": column.non_null,
                "distinct_count": column.distinct,
                "null_rate": column.null_rate,
            }
            for column in columns
        ],
    }
