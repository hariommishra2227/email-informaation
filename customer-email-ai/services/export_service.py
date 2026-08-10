"""Memory-conscious Excel export service."""

from __future__ import annotations

from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable
import csv

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

import config
from excel_exporter import COLUMN_MAPPING, EXCEL_FILE_NAME, WORKSHEET_NAME
from services.customer_service import BUSINESS_COLUMNS, count_customer_export_rows, iter_customer_export_rows


ProgressCallback = Callable[[int], None]


class ExportLimitExceeded(ValueError):
    """Raised when an export would exceed the configured safe maximum."""

    def __init__(self, available: int, maximum: int) -> None:
        self.available = available
        self.maximum = maximum
        super().__init__(
            f"{available:,} records match this export, exceeding the configured maximum of "
            f"{maximum:,}. Use a date filter or raise EXPORT_MAX_RECORDS."
        )


def create_large_excel_export(
    user_id: str,
    *,
    limit: int | None = None,
    progress_callback: ProgressCallback | None = None,
    source: str = "",
    status: str = "",
    search: str = "",
) -> Path:
    """Create a write-only workbook from database chunks and return a temp path."""
    export_limit = int(config.EXPORT_MAX_RECORDS if limit is None else limit)
    available = count_customer_export_rows(user_id, source=source, status=status, search=search)
    if available > export_limit:
        raise ExportLimitExceeded(available, export_limit)
    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet(WORKSHEET_NAME)
    worksheet.append(list(COLUMN_MAPPING.values()))
    written = 0
    with NamedTemporaryFile(prefix="customer_export_", suffix=".xlsx", delete=False) as handle:
        path = Path(handle.name)
    try:
        for chunk in iter_customer_export_rows(
            user_id, chunk_size=config.EXPORT_BATCH_SIZE, limit=None,
            source=source, status=status, search=search,
        ):
            for row in chunk:
                values = [row.get(column, "") for column in BUSINESS_COLUMNS]
                phone_cell = WriteOnlyCell(worksheet, value=str(values[2] or ""))
                phone_cell.number_format = "@"
                values[2] = phone_cell
                worksheet.append(values)
                written += 1
            if progress_callback is not None:
                progress_callback(written)
        workbook.save(path)
    except Exception:
        cleanup_export(path)
        raise
    return path


def create_large_csv_export(
    user_id: str, *, limit: int | None = None, source: str = "", status: str = "", search: str = ""
) -> Path:
    """Write matching business rows incrementally to a bounded temporary CSV."""
    export_limit = int(config.EXPORT_MAX_RECORDS if limit is None else limit)
    available = count_customer_export_rows(user_id, source=source, status=status, search=search)
    if available > export_limit:
        raise ExportLimitExceeded(available, export_limit)
    with NamedTemporaryFile(prefix="customer_export_", suffix=".csv", delete=False, mode="w", newline="", encoding="utf-8-sig") as handle:
        path = Path(handle.name)
        writer = csv.DictWriter(handle, fieldnames=list(BUSINESS_COLUMNS), extrasaction="ignore")
        writer.writeheader()
        for chunk in iter_customer_export_rows(
            user_id, chunk_size=config.EXPORT_BATCH_SIZE, limit=None,
            source=source, status=status, search=search,
        ):
            writer.writerows(chunk)
    return path


def cleanup_export(path: Path) -> None:
    """Delete a temporary export file if it still exists."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


__all__ = ["EXCEL_FILE_NAME", "ExportLimitExceeded", "create_large_excel_export", "create_large_csv_export", "cleanup_export"]
