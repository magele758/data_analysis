import datetime
import decimal
import math
import pyarrow as pa
from typing import List, Dict, Any, Optional

class ArrowUtils:
    """Zero-copy Arrow Table manipulation and conversion utilities."""

    @staticmethod
    def json_safe_value(val: Any) -> Any:
        """Convert Arrow / DuckDB / pandas values into strict JSON-serializable primitives."""
        if val is None or isinstance(val, (bool, int, str)):
            return val
        if isinstance(val, float):
            return val if math.isfinite(val) else None
        if isinstance(val, decimal.Decimal):
            if not val.is_finite():
                return None
            if val == val.to_integral_value():
                return int(val)
            return float(val)
        if isinstance(val, (datetime.datetime, datetime.date, datetime.time)):
            return val.isoformat()
        if isinstance(val, (bytes, bytearray, memoryview)):
            try:
                return bytes(val).decode("utf-8")
            except UnicodeDecodeError:
                return bytes(val).hex()
        if isinstance(val, dict):
            return {str(k): ArrowUtils.json_safe_value(v) for k, v in val.items()}
        if isinstance(val, (list, tuple)):
            return [ArrowUtils.json_safe_value(v) for v in val]
        item = getattr(val, "item", None)
        if callable(item):
            try:
                return ArrowUtils.json_safe_value(item())
            except Exception:
                pass
        return val

    @staticmethod
    def json_safe_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [
            {key: ArrowUtils.json_safe_value(val) for key, val in row.items()}
            for row in records
        ]

    @staticmethod
    def df_to_records(df) -> List[Dict[str, Any]]:
        """DataFrame -> JSON-safe list of dicts.

        pandas turns SQL NULLs in numeric columns (and all-NULL columns) into
        float NaN, and DuckDB integer sums may yield Decimal, which json.dumps
        rejects. Normalize every cell into JSON-compliant primitives.
        """
        return ArrowUtils.json_safe_records(df.to_dict(orient="records"))

    @staticmethod
    def fetch_table(result) -> pa.Table:
        """Materialize a DuckDB execute() result.

        1.x exposed result.arrow(), sometimes as a reader. 2.0 removed arrow()
        and kept to_arrow_table(). Consume the result either way so the
        connection is not left with an unfinished query.
        """
        fetch = getattr(result, "to_arrow_table", None) or getattr(result, "arrow", None)
        if fetch is None:
            raise AttributeError("DuckDB result has neither to_arrow_table nor arrow")
        table = fetch()
        if isinstance(table, pa.RecordBatchReader):
            table = table.read_all()
        return table

    @staticmethod
    def table_to_compact_preview(table: Any, limit: int = 20) -> List[Dict[str, Any]]:
        if isinstance(table, pa.RecordBatchReader):
            table = table.read_all()
        sliced = table.slice(0, limit)
        return ArrowUtils.json_safe_records(sliced.to_pylist())

    @staticmethod
    def split_into_partitions(table: pa.Table, num_partitions: int) -> List[pa.Table]:
        if num_partitions <= 1 or len(table) < num_partitions:
            return [table]
        chunk_size = (len(table) + num_partitions - 1) // num_partitions
        partitions = []
        for i in range(num_partitions):
            start = i * chunk_size
            if start >= len(table):
                break
            length = min(chunk_size, len(table) - start)
            partitions.append(table.slice(start, length))
        return partitions
