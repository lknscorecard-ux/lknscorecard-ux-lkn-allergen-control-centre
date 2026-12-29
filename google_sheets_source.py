"""Read-only Google Sheets adapter for the LKN allergen source workbook.

This adapter implements the same minimal interface as ReadOnlyXlsx so the
existing allergen parser and validation rules can use either source unchanged.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from master_sheet_notes import without_publish_notes


SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"


class GoogleSheetsSourceError(RuntimeError):
    """Raised when the LKN master Google Sheet cannot be read."""


class GoogleSheetsWorkbook:
    """Read-only worksheet reader with cached values and a content fingerprint."""

    def __init__(self, spreadsheet: Any):
        self.spreadsheet = spreadsheet
        self._worksheets = {ws.title: ws for ws in spreadsheet.worksheets()}
        self._sheet_cache: dict[str, list[list[Any]]] = {}

    @classmethod
    def connect(cls, spreadsheet_id: str, service_account_info: dict[str, Any]):
        """Connect to an existing spreadsheet using the supplied service account."""
        if not spreadsheet_id or not spreadsheet_id.strip():
            raise GoogleSheetsSourceError("The master Google Sheet ID is blank.")
        if not service_account_info or not service_account_info.get("client_email"):
            raise GoogleSheetsSourceError("The Google service-account details are incomplete.")

        try:
            import gspread
            from google.oauth2.service_account import Credentials

            credentials = Credentials.from_service_account_info(
                service_account_info,
                scopes=[SHEETS_SCOPE],
            )
            client = gspread.authorize(credentials)
            spreadsheet = client.open_by_key(spreadsheet_id)
            return cls(spreadsheet)
        except GoogleSheetsSourceError:
            raise
        except Exception as exc:
            raise GoogleSheetsSourceError(
                "Could not read the LKN master Google Sheet. Check the spreadsheet ID, "
                "service-account credentials and Viewer sharing permission."
            ) from exc

    @property
    def sheet_names(self) -> list[str]:
        return list(self._worksheets)

    def read_sheet(self, name: str) -> list[list[Any]]:
        """Read displayed cell values; formulas are returned as their calculated values."""
        if name not in self._worksheets:
            raise KeyError(f"Worksheet not found: {name}")
        if name not in self._sheet_cache:
            try:
                values = self._worksheets[name].get_all_values(
                    value_render_option="FORMATTED_VALUE"
                )
                self._sheet_cache[name] = [list(row) for row in values]
            except Exception as exc:
                raise GoogleSheetsSourceError(
                    f'Could not read the "{name}" tab from the LKN master Google Sheet.'
                ) from exc
        return self._sheet_cache[name]

    @property
    def fingerprint(self) -> str:
        """Hash all displayed source-sheet values to scope approvals to a source version."""
        snapshot = {
            name: without_publish_notes(self.read_sheet(name))
            for name in sorted(self._worksheets)
        }
        encoded = json.dumps(
            snapshot,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:16]

    def close(self) -> None:
        """Match the XLSX reader lifecycle; gspread owns the underlying HTTP session."""
        self._sheet_cache.clear()
