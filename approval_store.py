from __future__ import annotations

import json
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any


CURRENT_HEADERS = [
    "Review Key",
    "Workbook Fingerprint",
    "Source Workbook",
    "Brand",
    "Workbook Tab",
    "Source Row",
    "Workbook PLU",
    "Item",
    "Item Type",
    "Decision",
    "Reviewer",
    "Reviewed At",
    "Notes",
    "Approved Target PLU",
    "Approved Target Name",
    "Human Identity Verified",
    "Allergen Tags Reviewed",
    "Scope Confirmed",
    "Approval Mode",
    "Payload JSON",
    "Updated At",
]

AUDIT_HEADERS = [
    "Event ID",
    "Event Timestamp",
    "Review Key",
    "Workbook Fingerprint",
    "Source Workbook",
    "Brand",
    "Workbook Tab",
    "Source Row",
    "Workbook PLU",
    "Item",
    "Item Type",
    "Previous Decision",
    "New Decision",
    "Reviewer",
    "Review Timestamp",
    "Notes",
    "Approval Mode",
    "Payload JSON",
]


class ApprovalRegisterError(RuntimeError):
    """Raised when the Google Sheets approval register cannot be used."""


RETRY_DELAYS = (2, 5, 10)


def _status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) or getattr(exc, "code", None)


def _is_temporary(exc: BaseException) -> bool:
    """Rate limits, Google-side errors and dropped connections clear by themselves."""
    if isinstance(exc, PermissionError):
        return False
    if _status_code(exc) in (429, 500, 502, 503, 504):
        return True
    names = {cls.__name__ for cls in type(exc).__mro__}
    return bool(names & {"ConnectionError", "Timeout", "TransportError", "ChunkedEncodingError"})


def _retry(action):
    for delay in (*RETRY_DELAYS, None):
        try:
            return action()
        except Exception as exc:
            if delay is None or not _is_temporary(exc):
                raise
            time.sleep(delay)


def spreadsheet_key(value: str) -> str:
    """Accept a spreadsheet ID or the full link to the sheet."""
    match = re.search(r"/d/([A-Za-z0-9_-]+)", value)
    return match.group(1) if match else value.strip()


def connection_problem(exc: BaseException, spreadsheet_id: str, email: str) -> str:
    """Explain why the register could not be used, without exposing credentials."""
    ending = f"…{spreadsheet_id[-6:]}"
    names = {cls.__name__ for cls in type(exc).__mro__}
    code = _status_code(exc)
    detail = str(exc.__cause__ if isinstance(exc, PermissionError) and exc.__cause__ else exc)[:300]
    if "has not been used in project" in detail or "is disabled" in detail:
        reason = "The Google Sheets API is switched off in the service account's Google Cloud project."
    elif isinstance(exc, PermissionError) or code == 403:
        reason = f"Google refused access. Share the register sheet with {email} as Editor."
    elif "SpreadsheetNotFound" in names or code == 404:
        reason = "No sheet has this ID. Correct register_spreadsheet_id in the app's Secrets."
    elif "RefreshError" in names:
        reason = (
            f"Google rejected the key for {email}. It was probably deleted or replaced. "
            "Create a new key and update gcp_service_account in the app's Secrets."
        )
    elif names & {"MalformedError", "ValueError"}:
        reason = "The service-account key in the app's Secrets is incomplete or was pasted incorrectly."
        detail = type(exc).__name__
    elif code == 429:
        reason = "Google's limit for reading sheets was reached. Wait one minute, then try again."
    elif _is_temporary(exc):
        reason = "Google Sheets did not respond. Wait one minute, then try again."
    else:
        reason = "The register sheet could not be opened."
    return f"{reason} (Register ID ends {ending} · account {email} · {type(exc).__name__}: {detail})"


def _column_name(number: int) -> str:
    """Convert a 1-based column number to its Google Sheets A1 name."""
    result = ""
    while number:
        number, remainder = divmod(number - 1, 26)
        result = chr(65 + remainder) + result
    return result


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


class GoogleSheetsApprovalStore:
    """Google Sheets persistence for current reviewer decisions and append-only audit events.

    The caller supplies a service-account-backed spreadsheet. The service account
    must have Editor access to that spreadsheet. No credentials are stored here.
    """

    def __init__(self, current_worksheet: Any, audit_worksheet: Any):
        self.current = current_worksheet
        self.audit = audit_worksheet
        self._ensure_headers(self.current, CURRENT_HEADERS, "Current Decisions")
        self._ensure_headers(self.audit, AUDIT_HEADERS, "Audit Log")

    @classmethod
    def connect(cls, spreadsheet_id: str, service_account_info: dict[str, Any]):
        """Connect using a Google service account, with Sheets-only API scope."""
        if not spreadsheet_id or not spreadsheet_id.strip():
            raise ApprovalRegisterError("The Google Sheets spreadsheet ID is blank.")
        if not service_account_info or not service_account_info.get("client_email"):
            raise ApprovalRegisterError("The Google service-account details are incomplete.")

        key = spreadsheet_key(spreadsheet_id)
        try:
            import gspread
            from google.oauth2.service_account import Credentials

            credentials = Credentials.from_service_account_info(
                service_account_info,
                scopes=["https://www.googleapis.com/auth/spreadsheets"],
            )
            spreadsheet = _retry(lambda: gspread.authorize(credentials).open_by_key(key))
            tabs = {tab.title: tab for tab in _retry(spreadsheet.worksheets)}

            def get_or_create(title: str, columns: int):
                return tabs.get(title) or spreadsheet.add_worksheet(title=title, rows=5000, cols=columns)

            current = get_or_create("Current Decisions", len(CURRENT_HEADERS))
            audit = get_or_create("Audit Log", len(AUDIT_HEADERS))
            return cls(current, audit)
        except ApprovalRegisterError:
            raise
        except Exception as exc:
            raise ApprovalRegisterError(
                connection_problem(exc, key, service_account_info["client_email"])
            ) from exc

    @staticmethod
    def _ensure_headers(worksheet: Any, expected: list[str], title: str) -> None:
        actual = list(_retry(lambda: worksheet.row_values(1)))[:len(expected)]
        if not any(actual) and not any(any(row) for row in _retry(worksheet.get_all_values)):
            worksheet.append_row(expected, value_input_option="RAW")
            return
        if actual != expected:
            raise ApprovalRegisterError(
                f'The "{title}" tab already exists but its headers do not match. '
                "Do not rename or edit the register columns."
            )

    def load_decisions(self, workbook_fingerprint: str) -> dict[str, dict[str, Any]]:
        """Load current state, preferring the append-only audit event as the durable record."""
        rows = _retry(self.current.get_all_values)
        audit_rows = _retry(self.audit.get_all_values)
        decisions: dict[str, dict[str, Any]] = {}

        # The audit log is the durable source of truth for any item that has an
        # audit event. This also recovers an event if the Current Decisions
        # projection could not be updated after the audit write succeeded.
        latest_audit: dict[str, tuple[str, int, dict[str, Any]]] = {}
        for index, row in enumerate(audit_rows[1:], start=1):
            if len(row) < len(AUDIT_HEADERS):
                continue
            if row[3] != workbook_fingerprint or not row[2]:
                continue
            try:
                payload = json.loads(row[17])
            except (json.JSONDecodeError, TypeError) as exc:
                raise ApprovalRegisterError(
                    f"Invalid audit event data for review key {row[2]}."
                ) from exc
            if not isinstance(payload, dict):
                continue
            key = row[2]
            event_order = (str(row[1] or ""), index, payload)
            previous = latest_audit.get(key)
            if previous is None or event_order[:2] >= previous[:2]:
                latest_audit[key] = event_order

        for key, (_, _, payload) in latest_audit.items():
            decisions[key] = payload

        # Preserve legacy/current rows that pre-date the append-only audit log.
        # For keys with audit events, the event above always wins over this projection.
        for row in rows[1:]:
            if len(row) < len(CURRENT_HEADERS):
                continue
            if row[1] != workbook_fingerprint or not row[0] or row[0] in latest_audit:
                continue
            try:
                payload = json.loads(row[19])
            except (json.JSONDecodeError, TypeError) as exc:
                raise ApprovalRegisterError(
                    f"Invalid saved decision data for review key {row[0]}."
                ) from exc
            if isinstance(payload, dict):
                decisions[row[0]] = payload
        return decisions

    def load_audit_events(self, workbook_fingerprint: str) -> list[dict[str, Any]]:
        """Load this workbook version's append-only audit events, newest first."""
        rows = self.audit.get_all_values()
        events: list[dict[str, Any]] = []
        for row in rows[1:]:
            if len(row) < len(AUDIT_HEADERS):
                continue
            if row[3] != workbook_fingerprint or not row[0]:
                continue
            events.append({
                header: row[index] if index < len(row) else ""
                for index, header in enumerate(AUDIT_HEADERS)
            })
        return sorted(
            events,
            key=lambda event: str(event.get("Event Timestamp") or ""),
            reverse=True,
        )

    def save_decisions(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """Commit audit events first, then update and verify the current-state projection."""
        if not entries:
            return {
                "saved_count": 0,
                "current_verified": True,
                "audit_logged": True,
                "warnings": [],
            }

        rows = self.current.get_all_values()
        existing_rows = {
            row[0]: index + 1
            for index, row in enumerate(rows[1:], start=1)
            if row and row[0]
        }

        updates = []
        new_rows = []
        new_row_positions: dict[str, int] = {}
        audit_rows = []
        expected_payloads: dict[str, tuple[str, str]] = {}
        event_ids: set[str] = set()
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")

        for entry in entries:
            key = str(entry["key"]).strip()
            if not key:
                raise ApprovalRegisterError("A decision could not be saved because its review key is blank.")
            payload = dict(entry["payload"])
            record = entry["record"]
            source_label = str(entry.get("source_label") or "")
            fingerprint = str(entry.get("workbook_fingerprint") or "")
            if not fingerprint and "|" in key:
                fingerprint = key.split("|", 1)[0]
            payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            expected_payloads[key] = (fingerprint, payload_json)

            row = [
                key,
                fingerprint,
                source_label,
                record.get("brand", ""),
                record.get("brand_tab", ""),
                record.get("source_row", ""),
                record.get("plu", ""),
                record.get("item", ""),
                record.get("item_type", ""),
                payload.get("decision", "Pending"),
                payload.get("reviewer", ""),
                payload.get("reviewed_at", ""),
                payload.get("notes", ""),
                payload.get("approved_target_plu", ""),
                payload.get("approved_target_name", ""),
                payload.get("human_identity_verified", False),
                payload.get("allergen_tags_reviewed", False),
                payload.get("scope_confirmed", False),
                payload.get("approval_mode", ""),
                payload_json,
                timestamp,
            ]

            existing_row = existing_rows.get(key)
            if existing_row:
                updates.append({
                    "range": f"A{existing_row}:{_column_name(len(CURRENT_HEADERS))}{existing_row}",
                    "values": [row],
                })
            elif key in new_row_positions:
                new_rows[new_row_positions[key]] = row
            else:
                new_row_positions[key] = len(new_rows)
                new_rows.append(row)

            event_id = str(uuid.uuid4())
            event_ids.add(event_id)
            audit_rows.append([
                event_id,
                timestamp,
                key,
                fingerprint,
                source_label,
                record.get("brand", ""),
                record.get("brand_tab", ""),
                record.get("source_row", ""),
                record.get("plu", ""),
                record.get("item", ""),
                record.get("item_type", ""),
                entry.get("prior_decision", ""),
                payload.get("decision", "Pending"),
                payload.get("reviewer", ""),
                payload.get("reviewed_at", ""),
                payload.get("notes", ""),
                payload.get("approval_mode", ""),
                payload_json,
            ])

        # Write and read back the append-only audit event first. The current-state
        # sheet is only updated after the durable event can be confirmed.
        audit_logged = False
        try:
            self.audit.append_rows(audit_rows, value_input_option="RAW")
        except Exception:
            # The API can return an error after a successful write; read back before
            # deciding whether the event was committed.
            pass
        try:
            persisted_audit = self.audit.get_all_values()
            persisted_event_ids = {
                row[0] for row in persisted_audit[1:] if row and row[0]
            }
            audit_logged = event_ids.issubset(persisted_event_ids)
        except Exception:
            audit_logged = False

        if not audit_logged:
            return {
                "saved_count": 0,
                "current_verified": False,
                "audit_logged": False,
                "warnings": [
                    "No current decisions were updated because the matching audit events "
                    "could not be confirmed in the Audit Log. Check that tab before retrying."
                ],
            }

        warnings = []
        current_verified = False
        try:
            if updates:
                self.current.batch_update(data=updates, value_input_option="RAW")
            if new_rows:
                self.current.append_rows(new_rows, value_input_option="RAW")
            persisted_rows = self.current.get_all_values()
            persisted_by_key = {
                row[0]: row
                for row in persisted_rows[1:]
                if row and row[0]
            }
            current_verified = all(
                (
                    (saved_row := persisted_by_key.get(key)) is not None
                    and len(saved_row) > 19
                    and saved_row[1] == fingerprint
                    and saved_row[19] == payload_json
                )
                for key, (fingerprint, payload_json) in expected_payloads.items()
            )
        except Exception:
            current_verified = False

        if not current_verified:
            warnings.append(
                "The decision and audit event are saved and verified in the Audit Log, "
                "but the Current Decisions summary tab could not be updated or verified. "
                "The app restores the latest decision from the audit history."
            )

        return {
            "saved_count": len(expected_payloads),
            "current_verified": current_verified,
            "audit_logged": True,
            "warnings": warnings,
        }
