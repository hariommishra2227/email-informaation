"""End-to-end regression coverage for chunked customer Excel exports."""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import load_workbook
from sqlalchemy import insert

import config
from database.models import ExtractedContact
from services.export_service import ExportLimitExceeded, cleanup_export, create_large_excel_export
from storage import database


HEADERS = ["Customer Name", "Contact Mail", "Contact No", "Location", "Sender"]


@pytest.fixture()
def isolated_db(monkeypatch: pytest.MonkeyPatch) -> None:
    database.DATABASE_PATH = Path(":memory:")
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "APP_ENV", "test")
    monkeypatch.setattr(config, "EXPORT_BATCH_SIZE", 1000)
    monkeypatch.setattr(config, "EXPORT_MAX_RECORDS", 100000)
    database.initialize_database()


def _bulk_contacts(user_id: str, count: int, *, start: int = 0, source: str = "Outlook") -> None:
    with database.db_session() as session:
        mailbox = database.ensure_mailbox(session, user_id)
        for batch_start in range(start, start + count, 2000):
            batch_end = min(start + count, batch_start + 2000)
            session.execute(
                insert(ExtractedContact),
                [
                    {
                        "mailbox_id": mailbox.id,
                        "email_address": f"person{index:06d}@example.com",
                        "normalized_email": f"person{index:06d}@example.com",
                        "organisation_name": f"Customer {index:06d}",
                        "mobile_phone": "+910012345678" if index == start else "",
                        "location": "" if index == start else "Mumbai",
                        "sender_name": f"Sender {index:06d}",
                        "source": source,
                        "status": "Unique",
                    }
                    for index in range(batch_start, batch_end)
                ],
            )


def _read_export(path: Path):
    workbook = load_workbook(path, read_only=True, data_only=False)
    return workbook, workbook.active


@pytest.mark.parametrize("record_count", [501, 10_000, 20_000])
def test_large_export_has_every_row_once_in_deterministic_order(
    isolated_db: None, record_count: int
) -> None:
    _bulk_contacts("current-user", record_count)
    path = create_large_excel_export("current-user", source="Outlook")
    try:
        workbook, sheet = _read_export(path)
        rows = sheet.iter_rows(values_only=True)
        assert list(next(rows)) == HEADERS
        emails = [row[1] for row in rows]
        assert len(emails) == record_count
        assert len(set(emails)) == record_count
        assert emails == [f"person{index:06d}@example.com" for index in range(record_count)]
        workbook.close()
    finally:
        cleanup_export(path)


def test_schema_phone_text_blanks_user_scope_and_preview_limit_are_independent(
    isolated_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bulk_contacts("current-user", 501)
    _bulk_contacts("other-user", 20, start=10_000)
    monkeypatch.setattr(config, "EMAIL_FETCH_BATCH_SIZE", 50)

    path = create_large_excel_export("current-user", source="Outlook")
    try:
        workbook, sheet = _read_export(path)
        assert [cell.value for cell in next(sheet.iter_rows())] == HEADERS
        first = next(sheet.iter_rows(min_row=2, max_row=2))
        assert first[2].value == "+910012345678"
        assert first[2].data_type == "s"
        assert first[2].number_format == "@"
        assert first[3].value is None
        assert sum(1 for _ in sheet.iter_rows(min_row=2, values_only=True)) == 501
        workbook.close()
    finally:
        cleanup_export(path)


def test_empty_export_and_cleanup(isolated_db: None) -> None:
    path = create_large_excel_export("current-user", source="Outlook")
    assert path.exists()
    workbook, sheet = _read_export(path)
    assert list(sheet.values) == [tuple(HEADERS)]
    workbook.close()
    cleanup_export(path)
    assert not path.exists()
    cleanup_export(path)


def test_configured_maximum_raises_without_silent_truncation(
    isolated_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bulk_contacts("current-user", 501)
    monkeypatch.setattr(config, "EXPORT_MAX_RECORDS", 500)
    with pytest.raises(ExportLimitExceeded, match=r"501 records.*500.*date filter.*EXPORT_MAX_RECORDS"):
        create_large_excel_export("current-user", source="Outlook")
