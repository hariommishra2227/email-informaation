"""Streamlit Outlook Connector page."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import re
import traceback
from urllib.parse import urlparse
from uuid import NAMESPACE_URL, uuid5

import pandas as pd
import streamlit as st

IMPORT_ERROR: Exception | None = None
try:
    import config
    from excel_exporter import EXCEL_FILE_NAME, export_customers_to_excel
    from page_context import initialize_outlook_session_state
    from repository import EmailSyncRepository
    from services import graph_auth, graph_client
    from services.customer_service import get_customer_page, get_customers, to_export_rows, to_business_output, BUSINESS_COLUMNS
    from services.export_service import ExportLimitExceeded, cleanup_export, create_large_excel_export
    from services.email_processor import process_outlook_message
    from storage import database
    from workers.job_handler import enqueue_email_sync
except Exception as exc:  # pragma: no cover
    IMPORT_ERROR = exc


LOGGER = logging.getLogger(__name__)


def _date_value(value: str) -> date:
    """Parse an Outlook timestamp for date filters."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        return date.min


def _format_received(value: str) -> str:
    """Return an Outlook timestamp as a readable business date."""
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.strftime("%d %b %Y, %I:%M %p").lstrip("0")
    except ValueError:
        return value


def render(user_id: str) -> None:
    """Render the Outlook Inbox page."""
    initialize_outlook_session_state()
    _ensure_refresh_session_defaults()
    st.title("Customer Email Extraction")
    st.caption("Outlook Connection -> Inbox Emails -> Select Emails -> Extract Customer Information -> Review Extracted Records -> Save to Customer Registry -> Download Excel")
    if IMPORT_ERROR is not None:
        LOGGER.exception("Outlook connector import failed.")
        st.error("Outlook Connector could not load. Please check the application setup.")
        return

    can_load_inbox = _render_connection_panel()
    if not can_load_inbox:
        st.session_state["outlook_messages_cache"] = []
        st.session_state["selected_outlook_messages"] = []
        st.session_state["outlook_selected_messages"] = []
        return

    st.write("")
    try:
        folder, date_filter, date_range, limit, search_text, skip_internal, received_after, received_before = _render_filters()
    except Exception as exc:
        LOGGER.exception("Outlook filters failed to render.")
        st.error(_safe_render_exception_message(exc, "Outlook filters"))
        return

    try:
        extraction_enabled = folder not in {"Sent Items", "Drafts"}
        refresh_clicked, import_selected_clicked, import_unread_clicked, sync_clicked = _render_quick_actions(
            user_id, extraction_enabled=extraction_enabled
        )
        if not extraction_enabled:
            st.info(f"{folder} is preview-only. Customer extraction is disabled because the external customer cannot be identified safely from the internal sender.")
    except Exception as exc:
        LOGGER.exception("Outlook quick actions failed to render.")
        st.error(_safe_render_exception_message(exc, "Outlook quick actions"))
        return

    if sync_clicked:
        _sync_mailbox(user_id)

    cache_signature = _message_cache_signature(folder, received_after, received_before, limit, skip_internal)
    cached_messages = st.session_state.get("outlook_messages_cache", [])
    cached_signature = st.session_state.get("outlook_messages_cache_signature")
    if can_load_inbox and (refresh_clicked or not cached_messages or cached_signature != cache_signature):
        try:
            messages = graph_client.list_inbox_messages(
                user_id, limit=int(limit), received_after=received_after,
                received_before=received_before, folder=folder, skip_internal=skip_internal,
            )
            st.session_state["outlook_messages_cache"] = messages
            st.session_state["outlook_messages_cache_signature"] = cache_signature
        except Exception as exc:
            LOGGER.exception("Outlook inbox refresh failed.")
            st.error(_friendly_exception_message(exc))
            messages = []
    else:
        messages = cached_messages[: int(limit)]

    for message in messages:
        try:
            database.upsert_outlook_message(message)
        except Exception:
            LOGGER.exception("Could not cache Outlook message metadata.")

    try:
        status_rows = database.message_statuses_for_ids(
            user_id, [message.message_id for message in messages]
        )
    except Exception as exc:
        LOGGER.exception("Could not read Outlook message status rows.")
        st.error(_safe_render_exception_message(exc, "Outlook message status"))
        return

    try:
        filtered = _filter_messages(messages, search_text, date_filter, date_range)
        selected_ids = _render_inbox_list(filtered, status_rows)
    except Exception as exc:
        LOGGER.exception("Outlook inbox list failed to render.")
        st.error(_safe_render_exception_message(exc, "Outlook inbox list"))
        return

    if import_selected_clicked:
        _import_messages(user_id, filtered, selected_ids)
    if import_unread_clicked:
        _import_messages(user_id, filtered, _unread_loaded_message_ids(filtered))

    _render_import_result()
    _render_sync_status(user_id)
    st.write("")
    try:
        _render_customer_preview(user_id)
        _render_excel_export(user_id)
    except Exception as exc:
        LOGGER.exception("Outlook customer preview failed to render.")
        st.error(_safe_render_exception_message(exc, "Outlook customer preview"))


def _render_connection_panel() -> bool:
    """Render Outlook connection state and return whether inbox loading can continue."""
    st.subheader("Outlook Connection")
    callback_in_progress = _auth_callback_in_progress()
    if not config.is_mock_mode():
        try:
            graph_auth.handle_auth_callback()
        except Exception as exc:
            LOGGER.exception("Microsoft authorization callback failed.")
            st.error(_safe_auth_exception_message(exc))

    is_connected = config.is_mock_mode() or graph_auth.is_connected()
    microsoft_configured = config.is_microsoft_configured()
    can_start_login = (
        not config.is_mock_mode()
        and microsoft_configured
        and not callback_in_progress
        and not is_connected
    )
    status_label = "Demo Mode" if config.is_mock_mode() else ("Connected" if is_connected else "Outlook not connected")
    mode_label = "Demo Mode" if config.is_mock_mode() else "Real Mode"
    account = "Demo account" if config.is_mock_mode() else "Not connected"

    if config.is_mock_mode():
        st.markdown("`Demo Mode`")
        missing = ", ".join(config.missing_live_settings())
        st.info(
            "Demo email data is shown because Microsoft Outlook is not fully configured. "
            f"Missing configuration: {missing or 'Microsoft credentials'}."
        )
    else:
        if graph_auth.auth_error():
            st.error(graph_auth.auth_error())
        account_data = graph_auth.connected_user()
        account = (
            account_data.get("mail")
            or account_data.get("userPrincipalName")
            or account_data.get("username")
            or "Microsoft account connected"
        )

    status_cols = st.columns([0.2, 0.3, 0.14, 0.2, 0.16])
    with status_cols[0]:
        st.metric("Connection status", status_label)
    with status_cols[1]:
        st.metric("Connected account", account)
    with status_cols[2]:
        st.metric("Current mode", mode_label)
    with status_cols[3]:
        if can_start_login:
            try:
                authorization_url = graph_auth.get_authorization_url()
                st.link_button(
                    config.OUTLOOK_SIGN_IN_LABEL,
                    authorization_url,
                    type="primary",
                    icon=config.OUTLOOK_SIGN_IN_ICON,
                    use_container_width=True,
                )
            except Exception as exc:
                LOGGER.exception("Could not create Microsoft login URL.")
                st.error(_safe_auth_exception_message(exc))
                _render_login_url_diagnostics(exc)
        else:
            st.button(config.OUTLOOK_SIGN_IN_LABEL, disabled=True, use_container_width=True)
    with status_cols[4]:
        disconnect_disabled = not is_connected
        if st.button("Disconnect", disabled=disconnect_disabled, use_container_width=True):
            graph_auth.logout_user()
            initialize_outlook_session_state()
            st.session_state["outlook_messages_cache"] = []
            st.session_state["outlook_messages_cache_signature"] = None
            st.session_state["selected_outlook_messages"] = []
            st.session_state["outlook_selected_messages"] = []
            st.rerun()

    _render_safe_diagnostics()

    if not config.is_mock_mode() and not microsoft_configured:
        st.caption("Microsoft login will be available after Client ID, Client Secret, Tenant ID and Redirect URI are configured.")

    if config.is_mock_mode():
        return True

    if not config.REDIRECT_URI.startswith(("http://localhost", "https://")):
        st.error("The redirect URL needs to be corrected before Outlook can connect.")
        return False

    if config.missing_live_settings():
        st.warning("Outlook sign-in is not configured yet.")
        return False

    if not is_connected:
        return False

    try:
        user = graph_auth.connected_user() or graph_client.get_current_user()
        graph_auth.set_connected_user(user)
    except Exception as exc:
        LOGGER.exception("Could not read connected Microsoft profile.")
        st.error(_friendly_exception_message(exc))
        return False

    return True


def _auth_callback_in_progress() -> bool:
    """Return whether this render is actively processing a Microsoft callback."""
    if config.is_mock_mode():
        return False
    params = getattr(st, "query_params", {})
    return "code" in params and "state" in params


def _render_safe_diagnostics() -> None:
    """Show temporary Outlook diagnostics without exposing secrets or tokens."""
    authority = urlparse(config.AUTHORITY or "")
    authority_host = authority.netloc or "Not configured"
    tenant_id = config.TENANT_ID or _tenant_from_authority_path(authority.path) or "Not configured"
    rows = {
        "Current mode": "Mock" if config.is_mock_mode() else "Live",
        "Client ID loaded": "Yes" if config.CLIENT_ID else "No",
        "Client secret loaded": "Yes" if config.CLIENT_SECRET else "No",
        "Redirect URI": config.REDIRECT_URI or "Not configured",
        "Authority host": authority_host,
        "Tenant ID": tenant_id,
        "Requested scopes": ", ".join(config.GRAPH_SCOPES),
        "Token exists": "Yes" if graph_auth.token_exists() else "No",
        "Granted scopes": ", ".join(graph_auth.granted_scopes()) or "None",
    }
    if not config.is_mock_mode():
        diagnostics = graph_auth.auth_diagnostics()
        rows.update(
            {
                "Persisted cache exists": diagnostics.get("persisted_cache_exists", "No"),
                "Accounts found in cache": diagnostics.get("accounts_found", "0"),
                "Silent token result": diagnostics.get("silent_token_result", "not_run"),
                "Cache saved after callback": diagnostics.get("cache_saved_after_callback", "No"),
                "Token cache owner": diagnostics.get("cache_owner", "unknown"),
                "Stored account metadata": diagnostics.get("stored_account", "No"),
                "Account metadata present": diagnostics.get("account_metadata_present", "No"),
                "Username present": diagnostics.get("username_present", "No"),
                "Home account ID present": diagnostics.get("home_account_id_present", "No"),
                "Cache ownership mode": diagnostics.get("cache_ownership_mode", "per-account"),
                "Exact account match used for silent token": diagnostics.get("exact_account_match_used", "No"),
                "Token audience": diagnostics.get("session_token_aud", ""),
                "Graph audience valid": diagnostics.get("session_token_graph_audience_valid", "No"),
                "Token tenant ID": diagnostics.get("session_token_tid", ""),
                "Token expired": diagnostics.get("session_token_expired", "No"),
            }
        )
    with st.expander("Outlook diagnostics", expanded=False):
        for label, value in rows.items():
            st.write(f"**{label}:** {value}")
        if not config.is_mock_mode() and st.button("Clear old Outlook token cache"):
            graph_auth.logout_user(clear_persisted=True)
            st.rerun()


def _tenant_from_authority_path(path: str) -> str:
    """Extract the tenant path segment from a Microsoft authority URL."""
    parts = [part for part in path.split("/") if part]
    return parts[0] if parts else ""


def _render_login_url_diagnostics(exc: Exception) -> None:
    """Show safe diagnostics for Microsoft login URL creation failures."""
    rows = {
        "Client ID loaded": "Yes" if config.CLIENT_ID else "No",
        "Client secret loaded": "Yes" if config.CLIENT_SECRET else "No",
        "Authority": config.AUTHORITY or "Not configured",
        "Redirect URI": config.REDIRECT_URI or "Not configured",
        "Requested scopes": ", ".join(config.GRAPH_SCOPES),
        "Exception class": exc.__class__.__name__,
        "Exception message": _sanitize_exception_message(str(exc)),
    }
    with st.expander("Microsoft login diagnostics", expanded=True):
        for label, value in rows.items():
            st.write(f"**{label}:** {value}")


def _render_quick_actions(user_id: str, *, extraction_enabled: bool = True) -> tuple[bool, bool, bool, bool]:
    """Render the business workflow action row."""
    st.subheader("Inbox Emails")
    action_cols = st.columns(4)
    with action_cols[0]:
        refresh_clicked = st.button("Refresh Inbox", type="primary", use_container_width=True)
    with action_cols[1]:
        import_selected_clicked = st.button("Extract Selected Emails", disabled=not extraction_enabled, use_container_width=True)
    with action_cols[2]:
        import_unread_clicked = st.button("Extract All Unread", disabled=not extraction_enabled, use_container_width=True)
    with action_cols[3]:
        sync_clicked = st.button("Sync New Emails", use_container_width=True)
    return refresh_clicked, import_selected_clicked, import_unread_clicked, sync_clicked


def _ensure_refresh_session_defaults() -> None:
    """Create refresh-related Outlook defaults without overwriting auth state."""
    st.session_state.setdefault("outlook_messages_cache", [])
    st.session_state.setdefault("outlook_messages_cache_signature", None)
    st.session_state.setdefault("outlook_selected_messages", [])
    st.session_state.setdefault("outlook_access_token", None)
    st.session_state.setdefault("outlook_token_expiry", None)
    st.session_state.setdefault("outlook_authenticated_cache_owner", None)
    st.session_state.setdefault("outlook_home_account_id", None)


def _message_cache_signature(
    folder: str, received_after: str | None, received_before: str | None,
    limit: int, skip_internal: bool,
) -> tuple[str, str, str, int, bool]:
    """Identify the server-side controls used to populate the current cache."""
    return folder, received_after or "", received_before or "", int(limit), bool(skip_internal)


def _unread_loaded_message_ids(messages: list) -> list[str]:
    """Return unread IDs only from the currently loaded/filtered messages."""
    return unique_message_ids([message.message_id for message in messages if not message.is_read])


def _render_enterprise_sync(user_id: str, received_after: str | None, received_before: str | None, limit: int = 100, folder: str = "Inbox") -> None:
    """Render persistent mailbox sync status without changing existing inbox actions."""
    st.subheader("Sync Status")
    statistics = database_statistics()
    status_columns = st.columns(3)
    with status_columns[0]:
        st.metric("Last Sync Time", statistics.get("last_sync_datetime") or "Never")
    with status_columns[1]:
        st.metric("Total Contacts", statistics.get("total_contacts", 0))
    with status_columns[2]:
        st.metric("Processed Emails", statistics.get("processed_emails", 0))

    select_all = st.checkbox("Select All Emails", key="select_all_outlook_emails")
    if not st.button("Extract Customer Data", use_container_width=True):
        _render_sync_result()
        return
    if not select_all:
        st.warning("Enable Select All Emails before extraction.")
        return

    progress_bar = st.progress(0)

    job_id = str(uuid5(NAMESPACE_URL, f"outlook:{user_id}:{received_after or ''}:{received_before or ''}"))
    job = LargeMailboxSynchronizer(user_id, limit, job_id=job_id, batch_size=100, received_after=received_after, received_before=received_before)
    st.session_state["large_mailbox_job_id"] = job.job_id
    result = job.run(progress=lambda current: progress_bar.progress(min(0.99, current.fetched / max(1000, current.fetched))))
    progress_bar.progress(1.0)
    st.session_state["enterprise_sync_summary"] = {
        "processed_emails": result.processed,
        "skipped_emails": result.skipped,
        "new_contacts": 0,
        "updated_contacts": 0,
        "duplicates_removed": 0,
        "total_processing_time": 0,
        "fetched": result.fetched,
        "failed": result.failed,
        "remaining": max(0, result.remaining - result.fetched) if result.remaining else 0,
        "more_remaining": result.status == "Paused",
    }
    _render_sync_result()
    if result.status == "Paused":
        st.info("More matching emails remain. Run extraction again to continue.")


def _render_sync_result() -> None:
    """Display the required synchronization performance counters."""
    summary = st.session_state.get("enterprise_sync_summary")
    if not summary:
        return
    columns = st.columns(6)
    labels = (
        ("Processed Emails", "processed_emails"),
        ("Skipped Emails", "skipped_emails"),
        ("New Contacts", "new_contacts"),
        ("Updated Contacts", "updated_contacts"),
        ("Duplicates Removed", "duplicates_removed"),
        ("Total Processing Time", "total_processing_time"),
    )
    for column, (label, key) in zip(columns, labels):
        value = summary.get(key, 0)
        if key == "total_processing_time":
            value = f"{float(value):.2f}s"
        with column:
            st.metric(label, value)


def _render_filters() -> tuple[str, str, tuple[date, date] | list, int, str, bool, str | None, str | None]:
    """Render the email folder, date, volume, and filtering controls."""
    st.subheader("Email Filters")
    controls = st.columns(4)
    with controls[0]:
        folder = st.selectbox("Email Folder", ["Inbox", "Sent Items", "Archive", "Drafts"])
    with controls[1]:
        date_filter = st.selectbox("Date Filter", ["All Emails", "Last 7 Days", "Last 30 Days", "Last 90 Days", "Custom Date Range"])
    with controls[2]:
        limit = int(st.number_input("Maximum Emails", min_value=10, max_value=5000, value=100, step=10))
    with controls[3]:
        skip_internal = st.checkbox("Hide Internal Emails from Inbox Preview", value=True)
        st.caption("Internal ITSIPL senders are always skipped during customer extraction.")
    search_text = st.text_input("Search sender or subject", "")
    custom_dates: tuple[date, date] | tuple = ()
    if date_filter == "Custom Date Range":
        selected_dates = st.date_input("Email date range", value=())
        if isinstance(selected_dates, tuple) and len(selected_dates) == 2:
            custom_dates = selected_dates
    date_range, received_after, received_before = _received_date_bounds(date_filter, custom_dates)
    return folder, date_filter, date_range, limit, search_text, skip_internal, received_after, received_before


def _received_date_bounds(
    date_filter: str,
    custom_dates: tuple[date, date] | tuple = (),
    current_date: date | None = None,
) -> tuple[tuple[date, date] | list, str | None, str | None]:
    """Return inclusive UI dates and exclusive-upper-bound Graph timestamps."""
    today = current_date or date.today()
    date_range: tuple[date, date] | list = []
    if date_filter == "Custom Date Range":
        if len(custom_dates) != 2 or custom_dates[0] > custom_dates[1]:
            return date_range, None, None
        start_date, end_date = custom_dates
        date_range = (start_date, end_date)
    elif date_filter in {"Last 7 Days", "Last 30 Days", "Last 90 Days"}:
        days = int(date_filter.split()[1])
        start_date, end_date = today - timedelta(days=days - 1), today
    else:
        return date_range, None, None
    received_after = datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    received_before = datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
    return date_range, received_after, received_before


def _filter_messages(messages: list, search_text: str, date_filter: str, date_range: tuple[date, date] | list) -> list:
    """Filter Outlook messages by business-facing controls."""
    filtered = messages
    if search_text.strip():
        needle = search_text.strip().lower()
        filtered = [
            message for message in filtered
            if needle in message.sender_name.lower()
            or needle in message.sender_email.lower()
            or needle in message.subject.lower()
        ]
    if isinstance(date_range, tuple) and len(date_range) == 2:
        start_date, end_date = date_range
        filtered = [
            message for message in filtered
            if start_date <= _date_value(message.received_datetime) <= end_date
        ]
    return filtered


def _render_inbox_list(messages: list, status_rows: dict[str, str]) -> list[str]:
    """Render selectable inbox rows and return selected message ids."""
    st.subheader("Inbox Preview — Select Emails for Extraction")
    if not messages:
        st.info("No emails found for the selected filters.")
        _set_selected_message_ids([])
        _reset_selection_editor()
        st.session_state["outlook_displayed_message_ids"] = ()
        return []

    st.subheader("Select Emails")
    selected_message_ids = reconcile_displayed_selection(messages)
    action_cols = st.columns(2)
    with action_cols[0]:
        select_all_clicked = st.button("Select All Emails", key="select_all_loaded_outlook", use_container_width=True)
    with action_cols[1]:
        clear_clicked = st.button("Clear All", key="clear_outlook_selection", use_container_width=True)
    if select_all_clicked:
        selected_message_ids = select_all_loaded_message_ids(messages)
        _reset_selection_editor()
        st.success(f"{len(selected_message_ids)} visible emails selected.")
    elif clear_clicked:
        selected_message_ids = clear_selected_message_ids()
        _reset_selection_editor()
        st.success("Selection cleared.")

    selection_counter = st.empty()
    selection_counter.caption(_selected_count_text(selected_message_ids, messages))
    table_rows = _selection_table_rows(messages, status_rows, selected_message_ids)
    disabled_columns = [column for column in table_rows[0] if column != "Select"]
    st.warning(
        "Preview/raw mailbox data only — this table is not the Customer Excel report. "
        "Use Extract Selected Emails, then Download Customer Excel below."
    )
    editor_version = int(st.session_state.get("outlook_selection_editor_version", 0))
    edited = st.data_editor(
        pd.DataFrame(table_rows),
        hide_index=True,
        use_container_width=True,
        key=f"outlook_message_selection_table_{editor_version}",
        disabled=disabled_columns,
        column_config={
            "Select": st.column_config.CheckboxColumn("Select"),
            "Message ID": st.column_config.TextColumn("Message ID", disabled=True),
        },
    )
    selected_ids = unique_message_ids(edited.loc[edited["Select"], "Message ID"].tolist() if not edited.empty else [])
    _set_selected_message_ids(selected_ids)
    selection_counter.caption(_selected_count_text(selected_ids, messages))
    st.caption(f"{len(messages)} fetched. Status is refreshed after extraction.")
    return selected_ids


def _selection_table_rows(messages: list, status_rows: dict[str, str], selected_ids: list[str]) -> list[dict]:
    """Build inbox editor rows from the canonical selected message IDs."""
    selected = set(selected_ids)
    return [
        {
            "Select": message.message_id in selected,
            "Sender": message.sender_name,
            "Sender Email": message.sender_email,
            "Subject": message.subject,
            "Received": _format_received(message.received_datetime),
            "Status": "Read" if message.is_read else "Unread",
            "Processing": status_rows.get(message.message_id, "Pending"),
            "Attachment": "Yes" if message.has_attachments else "No",
            "Message ID": message.message_id,
        }
        for message in messages
    ]


def _selected_count_text(selected_ids: list[str], messages: list) -> str:
    """Return the displayed selection counter text."""
    return f"Selected: {len(selected_ids)} of {len(messages)}"


def _set_selected_message_ids(selected_ids: list[str]) -> list[str]:
    """Store one canonical, ordered selection for the editor and extraction."""
    selected_ids = unique_message_ids(selected_ids)
    st.session_state["selected_outlook_messages"] = selected_ids
    st.session_state["outlook_selected_messages"] = selected_ids
    return selected_ids


def _reset_selection_editor() -> None:
    """Use a fresh data-editor widget so programmatic checkbox values render."""
    current = int(st.session_state.get("outlook_selection_editor_version", 0))
    st.session_state["outlook_selection_editor_version"] = current + 1


def reconcile_displayed_selection(messages: list) -> list[str]:
    """Remove stale/filtered IDs and reset the editor when displayed rows change."""
    displayed_ids = tuple(unique_message_ids([message.message_id for message in messages]))
    previous_ids = tuple(st.session_state.get("outlook_displayed_message_ids", ()))
    selected_ids = [
        message_id for message_id in st.session_state.get("selected_outlook_messages", [])
        if message_id in displayed_ids
    ]
    stale_selection_removed = selected_ids != list(st.session_state.get("selected_outlook_messages", []))
    _set_selected_message_ids(selected_ids)
    if displayed_ids != previous_ids or stale_selection_removed:
        _reset_selection_editor()
    st.session_state["outlook_displayed_message_ids"] = displayed_ids
    return selected_ids


def unique_message_ids(message_ids: list[str]) -> list[str]:
    """Return non-empty message IDs once, preserving their loaded-list order."""
    return list(dict.fromkeys(str(message_id) for message_id in message_ids if str(message_id)))


def select_all_loaded_message_ids(messages: list) -> list[str]:
    """Select only the currently loaded/visible messages, regardless of read state."""
    selected_ids = unique_message_ids([message.message_id for message in messages])
    return _set_selected_message_ids(selected_ids)


def clear_selected_message_ids() -> list[str]:
    """Clear the central selection state without fetching or extracting messages."""
    return _set_selected_message_ids([])


def _update_selected_outlook_messages(messages: list, select_all: bool) -> list[str]:
    """Compatibility helper for selecting or clearing the displayed messages."""
    return select_all_loaded_message_ids(messages) if select_all else clear_selected_message_ids()


def _render_excel_export(user_id: str, label: str = "Download Customer Excel") -> None:
    """Render Outlook registry Excel export button."""
    page = get_customer_page(user_id, page=1, page_size=1, source="Outlook")
    if not page["rows"]:
        st.button(label, disabled=True, use_container_width=True)
        st.caption("Extract customer emails first to enable Excel download.")
        return
    total = int(page.get("total", len(page["rows"])))
    if total > config.EXPORT_MAX_RECORDS:
        st.error(
            f"{total:,} records are available, exceeding the configured export maximum of "
            f"{config.EXPORT_MAX_RECORDS:,}. Use a date filter or raise EXPORT_MAX_RECORDS."
        )
        return
    st.info(f"Preparing Customer Excel for {total:,} records…")
    progress = st.progress(0.0) if total and hasattr(st, "progress") else None

    def update_progress(written: int) -> None:
        if progress is not None:
            progress.progress(min(1.0, written / total))

    export_path = None
    try:
        export_path = create_large_excel_export(
            user_id, source="Outlook", progress_callback=update_progress
        )
        data = export_path.read_bytes()
    except ExportLimitExceeded as exc:
        st.error(str(exc))
        return
    finally:
        if export_path is not None:
            cleanup_export(export_path)
    st.download_button(
        label,
        data=data,
        file_name=EXCEL_FILE_NAME,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )


def _import_messages(user_id: str, messages: list, message_ids: list[str]) -> None:
    """Import selected mock/live Outlook messages."""
    st.subheader("Extract Customer Information")
    by_id = {message.message_id: message for message in messages}
    summary = {
        "selected_emails": len(message_ids),
        "emails_processed": 0,
        "customers_extracted": 0,
        "duplicates_skipped": 0,
        "incomplete_records": 0,
        "failed_records": 0,
    }
    imported_ids = set(st.session_state.get("imported_outlook_message_ids", []))
    if not message_ids:
        st.session_state["outlook_import_summary"] = summary
        st.warning("Select at least one email to import.")
        return
    progress = st.progress(0)
    for batch_start in range(0, len(message_ids), 50):
        for index, message_id in enumerate(message_ids[batch_start:batch_start + 50], start=batch_start + 1):
            summary["emails_processed"] += 1
            progress.progress(index / len(message_ids))
            if message_id in imported_ids:
                summary["duplicates_skipped"] += 1
                continue
            message = by_id.get(message_id)
            if not message:
                summary["failed_records"] += 1
                continue
            try:
                result = process_outlook_message(user_id, message)
                if result.status == "Already Processed":
                    summary["duplicates_skipped"] += 1
                elif result.status == "Duplicate":
                    summary["duplicates_skipped"] += 1
                    imported_ids.add(message_id)
                elif result.status == "Incomplete":
                    summary["incomplete_records"] += 1
                    summary["customers_extracted"] += 1
                    imported_ids.add(message_id)
                elif result.status == "Skipped Internal":
                    summary["duplicates_skipped"] += 1
                    imported_ids.add(message_id)
                elif result.status == "Failed":
                    summary["failed_records"] += 1
                else:
                    summary["customers_extracted"] += 1
                    imported_ids.add(message_id)
            except Exception:
                LOGGER.exception("Outlook message import failed.")
                summary["failed_records"] += 1
    st.session_state["imported_outlook_message_ids"] = sorted(imported_ids)
    st.session_state["outlook_import_summary"] = summary


def _sync_mailbox(user_id: str) -> None:
    """Queue enterprise full/incremental mailbox synchronization."""
    st.subheader("Sync Status")
    try:
        result = enqueue_email_sync(user_id)
        st.session_state["outlook_sync_summary"] = result
        st.success(f"Mailbox sync {result.get('status', 'queued')} as job #{result.get('job_id', '')}.")
    except Exception as exc:
        LOGGER.exception("Enterprise mailbox sync failed.")
        st.session_state["outlook_sync_summary"] = None
        st.error(_safe_render_exception_message(exc, "Mailbox sync"))


def _render_sync_status(user_id: str) -> None:
    """Render enterprise sync and database statistics."""
    try:
        stats, latest_job = _sync_status_data(user_id)
    except Exception as exc:
        LOGGER.exception("Could not read enterprise database statistics.")
        st.error(_safe_render_exception_message(exc, "Database statistics"))
        return

    summary = st.session_state.get("outlook_sync_summary")
    st.subheader("Database Statistics")
    stat_cols = st.columns(3)
    with stat_cols[0]:
        st.metric("Last Sync Time", stats.get("last_sync_datetime") or "Never")
    with stat_cols[1]:
        st.metric("Total Contacts", stats.get("total_contacts", 0))
    with stat_cols[2]:
        st.metric("Processed Emails", stats.get("processed_emails", 0))

    if not summary:
        if latest_job:
            st.info(f"Latest sync job #{latest_job['id']}: {latest_job['status']}")
        return

    st.subheader("Sync Status")
    st.info(f"Latest sync request: {summary.get('status', 'unknown')} job #{summary.get('job_id', '')}")
    if latest_job:
        st.caption(f"Persisted job status: {latest_job['status']}")


def _sync_status_data(user_id: str) -> tuple[dict, dict | None]:
    """Load sync statistics and the latest job for the current mailbox only."""
    return EmailSyncRepository().stats(user_id), database.get_latest_sync_job(user_id)


def _render_import_result() -> None:
    """Render the latest import summary."""
    summary = st.session_state.get("outlook_import_summary")
    if not summary:
        return
    st.subheader("Extraction Summary")
    result_cols = st.columns(6)
    labels = [
        ("Emails selected", "selected_emails"),
        ("Emails processed", "emails_processed"),
        ("Customers extracted", "customers_extracted"),
        ("Duplicates skipped", "duplicates_skipped"),
        ("Incomplete records", "incomplete_records"),
        ("Failed records", "failed_records"),
    ]
    for index, (label, key) in enumerate(labels):
        with result_cols[index]:
            st.metric(label, summary.get(key, 0))
    if summary.get("failed_records"):
        st.warning("Some emails could not be imported. The technical details were written to the logs.")
    elif summary.get("emails_processed"):
        st.success("Customer information was saved to the Customer Registry.")


def _render_customer_preview(user_id: str) -> None:
    """Render extracted Outlook customers below the inbox."""
    st.subheader("Customer Records")
    page = get_customer_page(user_id, page=1, page_size=50, source="Outlook", status="", search="", sort_by="created_at")
    rows = page["rows"]
    if not rows:
        st.info("Extracted Outlook customer records will appear here after import.")
        return
    preview = pd.DataFrame([to_business_output(row) for row in rows], columns=BUSINESS_COLUMNS)
    st.dataframe(preview, hide_index=True, use_container_width=True)


def _friendly_exception_message(exc: Exception) -> str:
    """Return a simple UI message for technical failures."""
    if isinstance(exc, graph_client.GraphApiError):
        code = exc.code or "GraphError"
        message = _sanitize_exception_message(exc.graph_message or str(exc))
        if exc.status_code == 401:
            message = message.rstrip(".")
            audience = graph_auth.access_token_audience() or "missing"
            authenticate_header = _sanitize_exception_message(getattr(exc, "authenticate_header", "") or "")
            header_detail = f". WWW-Authenticate: {authenticate_header}" if authenticate_header else ""
            return (
                f"Microsoft Graph HTTP 401 {code}: {message}. Token audience: {audience}{header_detail}\n\n"
                f"{_format_graph_request_diagnostic(getattr(exc, 'diagnostics', {}) or {})}"
            )
        if exc.status_code == 403 and _is_graph_permission_error(str(exc).lower()):
            return "The Mail.Read permission is missing or has not been approved."
        return f"Microsoft Graph HTTP {exc.status_code} {code}: {message}"

    message = _sanitize_exception_message(str(exc))
    lower = message.lower()
    if _is_graph_permission_error(lower):
        return "The Mail.Read permission is missing or has not been approved."
    auth_message = _friendly_auth_error_message(lower)
    if auth_message:
        return auth_message
    if "network" in lower:
        return "Network failure while contacting Microsoft. Please try again."
    if "graph" in lower:
        return _safe_exception_detail(exc, message)
    if "database" in lower:
        return "The database could not save Outlook data. Please try again."
    if "mailbox" in lower:
        return "The signed-in account does not have an Outlook/Exchange mailbox."
    if "configuration" in lower or "missing" in lower:
        return "Outlook is not configured yet. Please check Settings."
    return _safe_exception_detail(exc, message)


def _safe_auth_exception_message(exc: Exception) -> str:
    """Return an auth-specific safe error without mapping it to Mail.Read."""
    message = _sanitize_exception_message(str(exc))
    lower = message.lower()
    auth_message = _friendly_auth_error_message(lower)
    if auth_message:
        return auth_message
    if "msal" in lower or "authorization" in lower or "oauth" in lower or "login" in lower:
        return _safe_exception_detail(exc, message)
    return _safe_exception_detail(exc, message)


def _format_graph_request_diagnostic(diagnostics: dict[str, str]) -> str:
    """Return the safe Microsoft Graph request diagnostic block."""
    rows = {
        "Request URL": diagnostics.get("Request URL", ""),
        "Token Source": diagnostics.get("Token Source", ""),
        "Account Username": diagnostics.get("Account Username", ""),
        "Account Home Account ID": diagnostics.get("Account Home Account ID", ""),
        "Authorization Header Present": diagnostics.get("Authorization Header Present", ""),
        "Bearer Prefix": diagnostics.get("Bearer Prefix", ""),
        "Token Length": diagnostics.get("Token Length", ""),
        "Token Expiry": diagnostics.get("Token Expiry", ""),
        "Token Expired": diagnostics.get("Token Expired", ""),
        "Current Token Hash": diagnostics.get("Current Token Hash", ""),
        "Latest MSAL Token Hash": diagnostics.get("Latest MSAL Token Hash", ""),
        "Silent Token Used": diagnostics.get("Silent Token Used", ""),
        "HTTP Status": diagnostics.get("HTTP Status", ""),
        "WWW-Authenticate": diagnostics.get("WWW-Authenticate", ""),
        "Graph Error Code": diagnostics.get("Graph Error Code", ""),
        "Graph Error Message": diagnostics.get("Graph Error Message", ""),
        "Response Headers": diagnostics.get("Response Headers", ""),
        "Response Body": diagnostics.get("Response Body", ""),
        "aud": diagnostics.get("Token Claim aud", ""),
        "iss": diagnostics.get("Token Claim iss", ""),
        "tid": diagnostics.get("Token Claim tid", ""),
        "oid": diagnostics.get("Token Claim oid", ""),
        "appid": diagnostics.get("Token Claim appid", ""),
        "azp": diagnostics.get("Token Claim azp", ""),
        "scp": diagnostics.get("Token Claim scp", ""),
        "roles": diagnostics.get("Token Claim roles", ""),
        "ver": diagnostics.get("Token Claim ver", ""),
        "exp": diagnostics.get("Token Claim exp", ""),
        "iat": diagnostics.get("Token Claim iat", ""),
        "Is this an access token": diagnostics.get("Is Access Token", ""),
        "Is this an ID token": diagnostics.get("Is ID Token", ""),
        "Does aud equal https://graph.microsoft.com": diagnostics.get("Audience Equals Graph URL", ""),
        "Does the token contain Mail.Read in scp": diagnostics.get("Contains Mail.Read Scope", ""),
        "Is the token delegated or application": diagnostics.get("Token Delegation Type", ""),
    }
    lines = ["Graph Request", "-------------"]
    for label, value in rows.items():
        lines.append(f"{label}: {_sanitize_exception_message(str(value or ''))}")
    return "\n".join(lines)


def _friendly_auth_error_message(lower: str) -> str:
    """Map common Microsoft auth failures without hiding them as Mail.Read issues."""
    if "invalid_client" in lower or "aadsts7000215" in lower or "aadsts7000222" in lower:
        return "The Azure client secret is invalid or expired."
    if "aadsts50011" in lower or "redirect_uri" in lower or "reply address" in lower or "redirect uri" in lower:
        return "The Azure redirect URI does not match the Streamlit redirect URI."
    if "aadsts700016" in lower or "invalidtenant" in lower or "invalid tenant" in lower or "authority" in lower:
        return "The Azure tenant or authority configuration is invalid."
    if "aadsts65001" in lower or "consent required" in lower or "authorization_pending" in lower:
        return "Microsoft consent is required for the requested permissions."
    if "mailbox unavailable" in lower or "mailbox" in lower:
        return "The signed-in account does not have an Outlook/Exchange mailbox."
    return ""


def _is_graph_permission_error(lower: str) -> bool:
    """Return whether a message is a genuine Graph permission failure."""
    has_graph_status = (
        "microsoft graph" in lower
        and (
            "status code 401" in lower
            or "status code 403" in lower
            or "http 401" in lower
            or "http 403" in lower
            or "(401)" in lower
            or "(403)" in lower
            or "permission denied" in lower
        )
    )
    permission_markers = (
        "authorization_requestdenied",
        "erroraccessdenied",
        "insufficient privileges",
        "access denied",
        "consent required",
        "missing mail.read",
        "mail.read permission",
        "mail.read scope",
    )
    return has_graph_status and any(marker in lower for marker in permission_markers)


def _safe_exception_detail(exc: Exception, message: str | None = None) -> str:
    """Return a sanitized exception class and message for user-facing diagnostics."""
    safe_message = _sanitize_exception_message(str(exc) if message is None else message)
    if not safe_message:
        safe_message = "No additional error details were provided."
    return f"{exc.__class__.__name__}: {safe_message}"


def _safe_render_exception_message(exc: Exception, section: str = "Outlook Connector") -> str:
    """Return a safe render diagnostic with exception type and source location."""
    location = _exception_location(exc)
    return f"{section} failed at {location}. {_safe_exception_detail(exc)}"


def _exception_location(exc: Exception) -> str:
    """Return the deepest traceback frame without exposing sensitive values."""
    traceback_entries = traceback.extract_tb(exc.__traceback__)
    if not traceback_entries:
        return "unknown file:unknown line"
    entry = traceback_entries[-1]
    try:
        filename = str(Path(entry.filename).resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        filename = Path(entry.filename).name
    return f"{filename}:{entry.lineno}"


def _sanitize_exception_message(message: str) -> str:
    """Remove OAuth secrets and token-like values from a diagnostic message."""
    sanitized = str(message)
    keyed_patterns = (
        r"(?i)(client_secret=)[^&\s]+",
        r"(?i)(client_secret['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+",
        r"(?i)(access_token['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+",
        r"(?i)(refresh_token['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+",
        r"(?i)(authorization_code['\"]?\s*[:=]\s*['\"]?)[^'\"\s,}]+",
        r"(?i)(code=)[^&\s]+",
    )
    for pattern in keyed_patterns:
        sanitized = re.sub(pattern, r"\1[redacted]", sanitized)
    sanitized = re.sub(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*", "[redacted-token]", sanitized)
    return sanitized[:1000]


def render_page() -> None:
    """Standalone Streamlit multipage entrypoint."""
    st.set_page_config(page_title="Outlook Connector", page_icon=config.APP_PAGE_ICON, layout="wide")
    initialize_outlook_session_state()
    try:
        from page_context import ensure_user_safely, initialize_database_safely, selected_user

        if IMPORT_ERROR is not None:
            raise IMPORT_ERROR
        user_id = selected_user()
        initialize_database_safely()
        ensure_user_safely(user_id)
        render(user_id)
    except Exception as exc:
        LOGGER.exception("Outlook Connector failed to render.")
        st.title("Customer Email Extraction")
        st.error(_safe_render_exception_message(exc))


if __name__ == "__main__":
    render_page()
