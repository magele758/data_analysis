"""Server-configured read-only Parquet datasets for multi-table workspaces."""
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pyarrow.parquet as pq

from app.catalog.meta_registry import ColumnMeta, TableAsset, get_meta_registry
from app.cluster.session_manager import SessionManager
from app.config import settings


class SharedCatalogRegistry:
    def __init__(self, config_path: Optional[str] = None):
        self.config_path = Path(config_path or settings.SHARED_CATALOG_PATH).expanduser()

    def list_shared_tables(self, redact_paths: bool = True) -> List[Dict[str, Any]]:
        """List shared datasets using Parquet footers and filesystem metadata."""
        try:
            with self.config_path.open(encoding="utf-8") as handle:
                tables = json.load(handle)["tables"]
        except FileNotFoundError:
            return []

        results = []
        for table in tables:
            path = Path(table["parquet_path"]).expanduser()
            if not path.is_absolute():
                path = self.config_path.parent / path
            summary = {
                "dataset_name": table["dataset_name"],
                "display_name": table.get("display_name") or table["dataset_name"],
                "description": table.get("description", ""),
                "grain": table.get("grain"),
                "primary_key": table.get("primary_key") or [],
                "tags": table.get("tags") or [],
                "file_name": path.name,
                "available": False,
                "row_count": None,
                "column_count": 0,
                "columns": [],
                "size_bytes": None,
                "updated_at": None,
            }
            if not redact_paths:
                summary["parquet_path"] = str(path.resolve())
            try:
                stat = path.stat()
                summary["size_bytes"] = stat.st_size
                summary["updated_at"] = datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat()
                metadata = pq.read_metadata(path)
                schema = metadata.schema.to_arrow_schema()
                summary.update(
                    available=True,
                    row_count=metadata.num_rows,
                    column_count=len(schema),
                    columns=[{"name": field.name, "type": str(field.type)} for field in schema],
                )
            except (OSError, ValueError):
                pass
            results.append(summary)
        return results

    def mount_shared_tables(
        self,
        session_id: Optional[str] = None,
        dataset_names: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        tables = {table["dataset_name"]: table for table in self.list_shared_tables(redact_paths=False)}
        if not dataset_names or dataset_names == ["*"]:
            names = [name for name, table in tables.items() if table["available"]]
        else:
            names = list(dict.fromkeys(dataset_names))
            for name in names:
                if name not in tables:
                    raise ValueError(f"Unknown shared table {name!r}")
                if not tables[name]["available"]:
                    raise ValueError(f"Shared table {name!r} is unavailable")

        sess = SessionManager().get_or_create_session(session_id)
        registry = get_meta_registry(sess.session_id)
        mounted = []
        for name in names:
            table = tables[name]
            meta = sess.register_parquet_view(
                name,
                table["parquet_path"],
                {
                    "source": "shared_catalog",
                    "file_name": table["file_name"],
                    "grain": table["grain"],
                    "primary_key": table["primary_key"],
                },
            )
            asset = registry.get_table(name) or TableAsset(dataset_name=name)
            asset.display_name = table["display_name"]
            asset.description = table["description"]
            asset.table_type = "VIEW"
            asset.tags = table["tags"]
            asset.row_count = meta.row_count
            asset.column_count = meta.column_count
            previous_columns = {column.name: column for column in asset.columns}
            asset.columns = [
                previous_columns.get(column, ColumnMeta(name=column, data_type=dtype)).model_copy(
                    update={"data_type": dtype, "is_primary_key": column in table["primary_key"]}
                )
                for column, dtype in zip(meta.column_names, meta.column_types)
            ]
            registry.register_table(asset)
            mounted.append(name)
        return {"session_id": sess.session_id, "mounted": mounted, "tables": sess.list_tables_inventory()}


def get_shared_catalog_registry(config_path: Optional[str] = None) -> SharedCatalogRegistry:
    return SharedCatalogRegistry(config_path=config_path)
