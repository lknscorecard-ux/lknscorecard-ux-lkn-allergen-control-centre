"""Publish many approved items in the background, one at a time, adding warnings only.

The run lives on the server, so it continues when the reviewer's tab closes. It never
removes an allergen tag: extra warnings stay live and are listed for a manual check.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any, Callable

from batch_publish import difference_detail, failure_payload, keep_existing_warnings, live_identity, success_payload, summarise
from urbanpiper_connector import AtlasMatchError, calculate_tag_diff

APPROVAL_CHECK_SECONDS = 120
SOURCE_CHECK_SECONDS = 600
NOTE_EVERY = 10
# A missing item is a problem with that item; other failures suggest Atlas itself has a problem.
# An item with an error stays in the queue and the run goes on. Only five errors in a
# row pause it, because then Atlas itself is not responding.
STRIKE_LIMIT, STRIKES_MISSING, STRIKES_OTHER = 15, 1, 3
FINISHED = ("published", "already_correct")


class BulkPublish:
    """One background run. The app reads snapshot() and calls pause()."""

    def __init__(
        self,
        browser: Any,
        jobs: list[dict],
        operator_id: str,
        page_open: Callable[[], bool] | None,
        persist: Callable[[dict, dict], bool],
        load_decisions: Callable[[], dict[str, dict]],
        source_unchanged: Callable[[], bool],
        write_notes: Callable[[list[tuple[str, dict, dict]]], str] = lambda items: "",
        clock: Callable[[], float] = time.monotonic,
        retry_wait: float = 30,
    ):
        self.browser, self.jobs = browser, list(jobs)
        self.operator_id, self.page_open = operator_id, page_open
        self.persist, self.load_decisions = persist, load_decisions
        self.source_unchanged, self.write_notes, self.clock = source_unchanged, write_notes, clock
        self.retry_wait = retry_wait
        self.run_id = f"bulk-{operator_id}"
        self.started_at = datetime.now().astimezone()
        self.results_collected = 0
        self._started = clock()
        self._pause = threading.Event()
        self._lock = threading.Lock()
        self._results: list[dict] = []
        self._current = ""
        self._stopped_because = ""
        self._note_message = ""
        self._active = False
        self._ended = 0.0
        self._decisions: dict[str, dict] = {}
        self._approvals_checked = self._source_checked = float("-inf")

    @property
    def active(self) -> bool:
        return self._active

    def start(self) -> bool:
        """Take the UrbanPiper session over from the reviewer's page and start."""
        if self._active or not self.browser.transfer_operator(self.operator_id, self.run_id, lambda: self._active):
            return False
        self._active = True
        threading.Thread(target=self._run, name="lkn-bulk-publish", daemon=True).start()
        return True

    def pause(self) -> None:
        self._pause.set()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            done, elapsed = len(self._results), (self._ended or self.clock()) - self._started
            return {
                "active": self._active,
                "pausing": self._active and self._pause.is_set(),
                "total": len(self.jobs),
                "done": done,
                "current": self._current,
                "results": list(self._results),
                "remaining_keys": [job["key"] for job in self.jobs[done:]],
                "stopped_because": self._stopped_because,
                "note_message": self._note_message,
                "seconds_left": elapsed / done * (len(self.jobs) - done) if done else None,
                "started_at": self.started_at,
            }

    def _run(self) -> None:
        unnoted: list[tuple[str, dict, dict]] = []
        reason, strikes = "", 0
        try:
            for job in self.jobs:
                reason = self._reason_to_stop()
                if reason:
                    break
                with self._lock:
                    self._current = job["record"]["item"]
                result, payload, reason, strike = self._publish(job)
                result["key"] = job["key"]
                strikes = strikes + strike if strike else 0
                with self._lock:
                    self._results.append(result)
                if payload and result["outcome"] in FINISHED:
                    unnoted.append((job["key"], job["record"], payload))
                if len(unnoted) >= NOTE_EVERY:
                    self._note(unnoted)
                    unnoted = []
                if not reason and strikes >= STRIKE_LIMIT:
                    reason = "Several items in a row could not be published or confirmed. Check them and the UrbanPiper connection, then resume."
                if reason:
                    break
        except Exception as exc:
            reason = f"The run stopped unexpectedly: {str(exc)[:300]}"
        finally:
            if unnoted:
                self._note(unnoted)
            with self._lock:
                self._current, self._stopped_because, self._ended = "", reason, self.clock()
            self.browser.transfer_operator(self.run_id, self.operator_id, self.page_open)
            self._active = False

    def _reason_to_stop(self) -> str:
        if self._pause.is_set():
            return "Paused."
        if self.browser.operator_status(self.run_id) != "owned":
            return "The UrbanPiper session was released."
        for attempt in range(3):
            try:
                return self._changed_in_sheets()
            except Exception as exc:
                failure = type(exc).__name__
                if attempt < 2 and self._pause.wait(self.retry_wait):
                    return "Paused."
        return f"The Google Sheets could not be checked ({failure}). Wait a minute, then resume."

    def _changed_in_sheets(self) -> str:
        now = self.clock()
        if now - self._source_checked >= SOURCE_CHECK_SECONDS:
            if not self.source_unchanged():
                return (
                    "The master sheet changed during the run, so the approvals no longer match it. "
                    "Review and approve the items again."
                )
            self._source_checked = now
        if now - self._approvals_checked >= APPROVAL_CHECK_SECONDS:
            self._decisions = self.load_decisions()
            self._approvals_checked = now
        return ""

    def _still_approved(self, job: dict) -> bool:
        saved = self._decisions.get(job["key"]) or {}
        return saved.get("decision") == "Approved for mapping" and all(
            str(saved.get(field) or "") == str(job["base"].get(field) or "")
            for field in ("approved_target_plu", "approved_target_name")
        )

    def _publish(self, job: dict) -> tuple[dict, dict | None, str, int]:
        """Return the result, the saved payload, a reason to stop and the strikes to add."""
        record, platforms = job["record"], job["platforms"]
        plu, name = live_identity(record)
        if not self._still_approved(job):
            return summarise(
                record, platforms, "not_changed", detail="Its approval was changed after the run started."
            ), None, "", 0
        try:
            live_tags = self.browser.search_and_open_item(plu, name, record["item_type"])["selected_tags"]
            held = calculate_tag_diff(job["required"], live_tags)["remove"]
            required = keep_existing_warnings(job["required"], held)
            if calculate_tag_diff(required, live_tags)["remove"]:
                raise RuntimeError("An existing warning would have been removed. Publish this item by hand.")
        except Exception as exc:
            result = summarise(record, platforms, "not_changed", detail=str(exc)[:350])
            if isinstance(exc, AtlasMatchError):
                result["same_plu_names"] = exc.same_plu_names
                # An entry with the right PLU shows that the search itself works.
                return result, None, "", 0 if exc.same_plu_names else STRIKES_MISSING
            return result, None, "", STRIKES_OTHER

        try:
            automated = self.browser.update_current_item(required, authorised_plu=plu)
        except Exception as exc:
            error = str(exc)
            unchanged = error.startswith("Stopped before Save")
            payload = failure_payload(job["base"], platforms, error)
            logged = self.persist(job, payload)
            reason = "" if logged else "The approval register could not be saved. Check Google Sheets, then resume."
            return (
                summarise(record, platforms, "not_changed" if unchanged else "check", detail=error[:350]),
                payload, reason, STRIKES_OTHER,
            )

        payload = success_payload(job["base"], platforms, automated, held)
        logged = self.persist(job, payload)
        if not automated["is_verified"]:
            reason = "" if logged else "The approval register could not be saved. Check Google Sheets, then resume."
            return (
                summarise(record, platforms, "check", automated, difference_detail(automated)),
                payload, reason, 0,
            )
        result = summarise(
            record, platforms, "published" if automated["save"]["save_clicked"] else "already_correct", automated
        )
        result["held"] = [*held, *automated.get("atlas_added", [])]
        if not logged:
            result["detail"] = "The register could not be saved; record this change manually."
            return result, payload, "The approval register could not be saved. Check Google Sheets, then resume.", 0
        return result, payload, "", 0

    def _note(self, items: list[tuple[str, dict, dict]]) -> None:
        try:
            message = self.write_notes(items)
        except Exception as exc:
            message = f"The master sheet could not be updated ({type(exc).__name__}). Publishing itself is not affected."
        if message:
            with self._lock:
                self._note_message = message
