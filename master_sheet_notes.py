"""Write publish results into the master sheet's "Middleware action / mapping" column.

Only that column is ever written, only on a row whose item and PLU still match,
and only when the cell is empty or already holds one of these notes.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo


NOTE_PREFIX = "UrbanPiper: "
NOTE_HEADER = "Middleware action / mapping"
NOTE_COLUMN = 4  # Column E, counted from zero.
HEADER_ROW = 3   # Row 4, counted from zero.


def is_publish_note(value: Any) -> bool:
    return str(value or "").strip().startswith(NOTE_PREFIX)


def without_publish_notes(rows: list[list[Any]]) -> list[list[Any]]:
    """Blank these notes, so writing one does not look like a change to the allergen source."""
    if len(rows) <= HEADER_ROW or len(rows[HEADER_ROW]) <= NOTE_COLUMN:
        return rows
    if str(rows[HEADER_ROW][NOTE_COLUMN]).strip() != NOTE_HEADER:
        return rows
    return [
        [*row[:NOTE_COLUMN], "", *row[NOTE_COLUMN + 1:]]
        if len(row) > NOTE_COLUMN and is_publish_note(row[NOTE_COLUMN]) else row
        for row in rows
    ]


def publish_note(payload: dict[str, Any]) -> str:
    """Describe a verified publish result, or return nothing when it is not verified."""
    if payload.get("urbanpiper_update_status") != "Verified":
        return ""
    checked = str(payload.get("urbanpiper_last_readback_at") or "")
    try:
        day = datetime.fromisoformat(checked).astimezone(ZoneInfo("Europe/London")).strftime("%d %b %Y")
    except ValueError:
        return ""
    result = (
        f"updated and verified {day}" if payload.get("urbanpiper_save_clicked")
        else f"already correct, checked {day}"
    )
    parts = [NOTE_PREFIX + result, ", ".join(payload.get("urbanpiper_aggregator_scope") or [])]
    if payload.get("reviewer"):
        parts.append(f"approved by {payload['reviewer']}")
    if payload.get("urbanpiper_removals_held"):
        parts.append("extra warnings kept: " + ", ".join(payload["urbanpiper_removals_held"]))
    return " · ".join(part for part in parts if part)


def connect_master_sheet(spreadsheet_id: str, service_account_info: dict[str, Any]) -> Any:
    import gspread
    from google.oauth2.service_account import Credentials

    credentials = Credentials.from_service_account_info(
        service_account_info, scopes=["https://www.googleapis.com/auth/spreadsheets"]
    )
    return gspread.authorize(credentials).open_by_key(spreadsheet_id)


def write_publish_notes(spreadsheet: Any, entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Write one note per entry (key, record, note) and report what happened to each key."""
    outcome: dict[str, list[str]] = {"written": [], "skipped": []}
    by_tab: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        by_tab.setdefault(entry["record"]["brand_tab"], []).append(entry)

    for tab, tab_entries in by_tab.items():
        worksheet = spreadsheet.worksheet(tab)
        ranges = ["A4:E4"] + [f"A{e['record']['source_row']}:E{e['record']['source_row']}" for e in tab_entries]
        found = [list(block[0]) if block else [] for block in worksheet.batch_get(ranges)]
        cells = [[str(value).strip() for value in row] + [""] * (5 - len(row)) for row in found]
        updates = []
        for entry, row in zip(tab_entries, cells[1:]):
            record = entry["record"]
            same_row = row[0] == str(record["item"]).strip() and row[2] == str(record["plu"]).strip()
            if (
                cells[0][NOTE_COLUMN] != NOTE_HEADER
                or not same_row
                or (row[NOTE_COLUMN] and not is_publish_note(row[NOTE_COLUMN]))
            ):
                outcome["skipped"].append(entry["key"])
                continue
            if row[NOTE_COLUMN] != entry["note"]:
                updates.append({"range": f"E{record['source_row']}", "values": [[entry["note"]]]})
            outcome["written"].append(entry["key"])
        if updates:
            worksheet.batch_update(updates, value_input_option="RAW")
    return outcome
