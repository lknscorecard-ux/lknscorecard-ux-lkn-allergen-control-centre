"""Publish several approved items one after another, each reviewed, verified and audited."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from urbanpiper_connector import ALLERGEN_TAGS_BY_PLATFORM

MAX_ITEMS_PER_RUN = 10
APPROVAL_MODE = "Hosted Playwright multi-item UrbanPiper update"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def live_identity(record: dict) -> tuple[str, str]:
    """Return the approved PLU and Atlas name for one record."""
    plu = record.get("approved_target_plu") or record.get("plu") or ""
    name = (
        record.get("approved_target_name")
        or record.get("middleware_name")
        or record.get("item")
        or ""
    )
    return str(plu), str(name)


def keep_existing_warnings(required: dict[str, list[str]], removals: list[str]) -> dict[str, list[str]]:
    """Extend the required tags so unconfirmed removals stay live."""
    return {
        platform: list(tags) + [
            tag for tag in removals
            if tag in ALLERGEN_TAGS_BY_PLATFORM[platform] and tag not in tags
        ]
        for platform, tags in required.items()
    }


def completion_label(payload: dict) -> str:
    """Describe a verified item without claiming a change that was not made."""
    label = "Updated and verified" if payload.get("urbanpiper_save_clicked") else "Up to date · no change needed"
    held = payload.get("urbanpiper_removals_held") or []
    return label + (f" · extra warnings kept: {', '.join(held)}" if held else "")


def difference_detail(automated: dict) -> str:
    """Name what Atlas shows after saving that does not match the approval."""
    diff = automated["verified_diff"]
    parts = [
        ("Still missing", [tag for tag, _platform, _option in diff["add"]]),
        ("Still there", diff["remove"]),
        ("Lost", automated["missing_preserved"]),
    ]
    return "Atlas still shows tag differences. " + " ".join(f"{name}: {', '.join(tags)}." for name, tags in parts if tags)


def summarise(record: dict, platforms: list[str], outcome: str, automated: dict | None = None, detail: str = "") -> dict:
    """Describe one result for the confirmation banner."""
    diff = ((automated or {}).get("staged") or {}).get("diff") or {}
    return {
        "item": record.get("item", ""),
        "item_type": record.get("item_type", ""),
        "plu": live_identity(record)[0],
        "platforms": list(platforms),
        "added": [tag for tag, _platform, _option in diff.get("add", [])],
        "removed": list(diff.get("remove", [])),
        "outcome": outcome,
        "detail": detail,
        "at": datetime.now().astimezone().strftime("%d %b %Y, %H:%M"),
    }


def success_payload(base: dict, platforms: list[str], automated: dict, held: list[str] = ()) -> dict:
    verified, save, diff = automated["is_verified"], automated["save"], automated["verified_diff"]
    held = [*held, *automated.get("atlas_added", [])]
    return {
        **base,
        "decision": "Approved for mapping",
        "approval_mode": APPROVAL_MODE,
        "urbanpiper_aggregator_scope": list(platforms),
        "urbanpiper_update_attempted_at": _now(),
        "urbanpiper_update_before_tags": automated["before"]["selected_tags"],
        "urbanpiper_update_staged_tags": automated["staged"]["current"]["selected_tags"],
        "urbanpiper_save_clicked": save["save_clicked"],
        "urbanpiper_save_control": save.get("save_control", ""),
        "urbanpiper_last_readback_at": _now(),
        "urbanpiper_readback_tags": automated["verified"]["selected_tags"],
        "urbanpiper_missing_required_tags": [f"{tag} ({platform})" for tag, platform, _ in diff["add"]],
        "urbanpiper_unwanted_allergen_tags": diff["remove"],
        "urbanpiper_missing_preserved_tags": automated["missing_preserved"],
        "urbanpiper_removals_held": held,
        "urbanpiper_update_status": (
            "Incomplete — tag differences remain" if not verified
            else "Verified"
        ),
        "urbanpiper_update_outcome": (
            "Incomplete — live tag differences remain" if not verified
            else "Verified and saved" if save["save_clicked"]
            else "Verified — all required tags live, extra warnings kept" if held
            else "Verified — no Save required"
        ),
        "urbanpiper_update_error": "",
    }


def failure_payload(base: dict, platforms: list[str], error: str) -> dict:
    return {
        **base,
        "decision": "Approved for mapping",
        "approval_mode": APPROVAL_MODE,
        "urbanpiper_aggregator_scope": list(platforms),
        "urbanpiper_update_attempted_at": _now(),
        "urbanpiper_update_status": "Not verified — check Atlas before retry",
        "urbanpiper_update_outcome": "Unknown — manual Atlas verification required",
        "urbanpiper_update_error": error[:500],
    }


def run_batch(
    browser: Any,
    jobs: list[dict],
    persist: Callable[[dict, dict], bool],
    still_owner: Callable[[], bool],
    on_progress: Callable[[int, dict], None] = lambda index, job: None,
) -> list[dict]:
    """Publish jobs in order and stop as soon as a save cannot be read back.

    Each job holds: record, base (saved approval payload), platforms, required
    (scoped tags) and reviewed_tags (the live tags shown to the reviewer).
    """
    results: list[dict] = []
    halted = ""
    for index, job in enumerate(jobs):
        record, platforms = job["record"], job["platforms"]
        if not halted and not still_owner():
            halted = "the UrbanPiper session is no longer held by you"
        if halted:
            results.append(summarise(record, platforms, "not_started", detail=f"Not started because {halted}."))
            continue

        on_progress(index, job)
        plu, name = live_identity(record)
        try:
            current = browser.search_and_open_item(plu, name, record["item_type"])
            if set(current["selected_tags"]) != set(job["reviewed_tags"]):
                results.append(summarise(
                    record, platforms, "not_changed",
                    detail="Its tags in Atlas changed after your check. Check it again before publishing.",
                ))
                continue
        except Exception as exc:
            results.append(summarise(record, platforms, "not_changed", detail=str(exc)[:350]))
            continue

        try:
            automated = browser.update_current_item(job["required"], authorised_plu=plu)
        except Exception as exc:
            error = str(exc)
            unchanged = error.startswith("Stopped before Save")
            logged = persist(job, failure_payload(job["base"], platforms, error))
            results.append(summarise(record, platforms, "not_changed" if unchanged else "check", detail=error[:350]))
            if not unchanged:
                halted = "an earlier item needs checking in Atlas"
            elif not logged:
                halted = "the audit log could not be saved"
            continue

        logged = persist(job, success_payload(job["base"], platforms, automated, job.get("held", [])))
        if not automated["is_verified"]:
            # The live tags are known and reported, so the other items can go on.
            results.append(summarise(record, platforms, "check", automated, difference_detail(automated)))
        else:
            outcome = "published" if automated["save"]["save_clicked"] else "already_correct"
            held = ", ".join([*job.get("held", []), *automated.get("atlas_added", [])])
            results.append(summarise(
                record, platforms, outcome, automated,
                f"Extra warnings kept live: {held}." if held else "",
            ))
        if not logged:
            results[-1]["detail"] += " The audit log could not be saved; record this change manually."
            halted = "the audit log could not be saved"
    return results
