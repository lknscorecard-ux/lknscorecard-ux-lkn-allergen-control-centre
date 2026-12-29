"""Bounded, idempotent planning for one complete brand menu update.

This module creates a safe plan only. It does not contact UrbanPiper. The
execution worker must persist progress, run one browser worker, wait between
items, verify read-back and pause/resume from durable state.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Iterable


MAX_ITEMS_PER_MENU_RUN = 60


class MenuBatchError(ValueError):
    """Raised when a brand-menu run is ambiguous or exceeds safe limits."""


@dataclass(frozen=True)
class MenuRunSettings:
    """Initial conservative pacing values; tune only from measured live results."""

    max_items: int = MAX_ITEMS_PER_MENU_RUN
    pause_between_items_seconds: float = 10.0
    max_attempts_per_item: int = 3
    max_consecutive_failures: int = 3
    worker_count: int = 1

    def __post_init__(self) -> None:
        if not 1 <= self.max_items <= MAX_ITEMS_PER_MENU_RUN:
            raise MenuBatchError(
                f"A single menu run must contain between 1 and {MAX_ITEMS_PER_MENU_RUN} items."
            )
        if not 0 <= self.pause_between_items_seconds <= 3600:
            raise MenuBatchError("The item pause must be between 0 and 3600 seconds.")
        if not 1 <= self.max_attempts_per_item <= 5:
            raise MenuBatchError("max_attempts_per_item must be between 1 and 5.")
        if not 1 <= self.max_consecutive_failures <= 10:
            raise MenuBatchError("max_consecutive_failures must be between 1 and 10.")
        if self.worker_count != 1:
            raise MenuBatchError(
                "UrbanPiper menu updates must use one worker initially; parallel writes are disabled."
            )


def _target_plu(record: dict[str, Any]) -> str:
    return str(
        record.get("approved_target_plu")
        or record.get("target_plu")
        or record.get("plu")
        or ""
    ).strip()


def _record_key(record: dict[str, Any], fingerprint: str) -> str:
    values = (
        fingerprint,
        str(record.get("brand") or "").strip(),
        str(record.get("brand_tab") or "").strip(),
        _target_plu(record),
        str(
            record.get("approved_target_name")
            or record.get("middleware_name")
            or record.get("item")
            or ""
        ).strip(),
        str(record.get("item_type") or "").strip(),
    )
    return hashlib.sha256("|".join(values).encode("utf-8")).hexdigest()


def _hold_reason(record: dict[str, Any]) -> str | None:
    if record.get("duplicate_plu"):
        return "Duplicate PLU requires review"
    if not _target_plu(record):
        return "Direct PLU is missing"
    if record.get("review_decision") != "Approved for mapping":
        return "Final approval is not recorded"
    if record.get("mapping_approval_status") != "Approved for mapping":
        return "Mapping approval is not recorded"
    if record.get("sync_status") != "Ready for dry-run":
        return f"Not eligible for live update: {record.get('sync_status') or 'status missing'}"
    if record.get("source_validation_status") != "Validated":
        return "Source allergen validation is not passed"
    if record.get("missing_data"):
        return "Source or recipe data is incomplete"
    if record.get("tag_mapping_reasons"):
        return "Aggregator allergen-tag mapping is unresolved"
    if record.get("plu_status") != "Direct PLU":
        return "PLU is not classified as a direct UrbanPiper target"
    if record.get("plu_type_valid") is not True:
        return "Product/Modifier PLU validation has not passed"
    selected_plu = str(
        record.get("approved_target_plu")
        or record.get("target_plu")
        or record.get("plu")
        or ""
    ).strip().casefold()
    authorised_plu = str(
        record.get("approved_target_plu")
        or record.get("plu")
        or ""
    ).strip().casefold()
    if not authorised_plu:
        return "Approved direct PLU is missing"
    if selected_plu != authorised_plu and record.get("manual_mapping_approved") is not True:
        return "Approved target PLU does not match the source PLU"
    if record.get("item_type") not in ("Product", "Modifier"):
        return "Item type must be Product or Modifier"
    if not str(record.get("item") or "").strip():
        return "Source item name is missing"
    if not str(record.get("brand") or "").strip() or not str(record.get("brand_tab") or "").strip():
        return "Brand or source tab is missing"
    return None


def plan_menu_run(
    records: Iterable[dict[str, Any]],
    *,
    brand: str,
    brand_tab: str,
    workbook_fingerprint: str,
    settings: MenuRunSettings | None = None,
) -> dict[str, Any]:
    """Plan one menu (one brand and one source tab), up to 60 approved items.

    Approved items are kept in source order. Non-approved rows are reported as
    held, not silently skipped. Duplicate PLUs within the selected menu are
    held on both records. The same input produces the same run and item keys.
    """
    settings = settings or MenuRunSettings()
    brand = str(brand or "").strip()
    brand_tab = str(brand_tab or "").strip()
    fingerprint = str(workbook_fingerprint or "").strip()
    if not brand or not brand_tab or not fingerprint:
        raise MenuBatchError("Brand, exact brand tab and workbook fingerprint are required.")

    menu_records = [
        dict(record)
        for record in records
        if str(record.get("brand") or "").strip() == brand
        and str(record.get("brand_tab") or "").strip() == brand_tab
    ]
    if not menu_records:
        raise MenuBatchError("No source records found for the selected brand menu.")

    plu_counts: dict[str, int] = {}
    for record in menu_records:
        plu = _target_plu(record)
        if plu:
            key = plu.casefold()
            plu_counts[key] = plu_counts.get(key, 0) + 1

    eligible: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for source_index, record in enumerate(menu_records, start=1):
        reason = _hold_reason(record)
        plu = _target_plu(record)
        if reason is None and plu_counts.get(plu.casefold(), 0) > 1:
            reason = "PLU is duplicated within the selected brand menu"
        if reason:
            held.append({
                "source_index": source_index,
                "plu": plu,
                "item": str(record.get("item") or ""),
                "reason": reason,
            })
            continue
        eligible.append(record)

    if len(eligible) > settings.max_items:
        raise MenuBatchError(
            f"This menu has {len(eligible)} approved update candidates, exceeding the "
            f"{settings.max_items}-item run limit. Split it into separate, explicitly scoped runs."
        )
    if not eligible:
        raise MenuBatchError(
            "No eligible approved items were found. Review the held items before creating a run."
        )

    items: list[dict[str, Any]] = []
    for sequence, record in enumerate(eligible, start=1):
        items.append({
            "sequence": sequence,
            "idempotency_key": _record_key(record, fingerprint),
            "plu": _target_plu(record),
            "item": str(
                record.get("approved_target_name")
                or record.get("middleware_name")
                or record.get("item")
                or ""
            ).strip(),
            "item_type": str(record.get("item_type") or "").strip(),
            "brand": brand,
            "brand_tab": brand_tab,
            "status": "queued",
            "attempts": 0,
        })

    run_material = "|".join([
        fingerprint,
        brand,
        brand_tab,
        *(item["idempotency_key"] for item in items),
    ])
    run_id = hashlib.sha256(run_material.encode("utf-8")).hexdigest()

    return {
        "run_id": run_id,
        "workbook_fingerprint": fingerprint,
        "brand": brand,
        "brand_tab": brand_tab,
        "status": "planned",
        "execution_enabled": False,
        "item_count": len(items),
        "held_count": len(held),
        "settings": {
            "max_items": settings.max_items,
            "pause_between_items_seconds": settings.pause_between_items_seconds,
            "max_attempts_per_item": settings.max_attempts_per_item,
            "max_consecutive_failures": settings.max_consecutive_failures,
            "worker_count": settings.worker_count,
        },
        "items": items,
        "held": held,
    }
