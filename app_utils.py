"""Small UI-independent helpers for the LKN Allergen Control Centre."""


def default_included_source_tabs(tab_names: list[str]) -> list[str]:
    """Exclude QSR tabs from reporting by default, but retain them as selectable options."""
    names = [str(name) for name in tab_names]
    non_qsr = [
        name for name in names
        if not name.strip().casefold().endswith("qsr")
    ]
    return non_qsr or names


def urbanpiper_actions_enabled(setting=None, local_profile_available: bool = False) -> bool:
    """Return whether a deployment may open Atlas or trigger live browser actions.

    An explicit setting wins. Without one, only a machine with the existing
    local browser profile is enabled; cloud deployments default to read-only.
    """
    if setting is None:
        return bool(local_profile_available)
    if isinstance(setting, bool):
        return setting
    return str(setting).strip().casefold() not in {"0", "false", "no", "off"}



def primary_login_button(buttons: list[dict]) -> dict | None:
    """Pick the button that submits a sign-in step, or None when it is unclear.

    Exact labels win over longer ones, so "Login" is chosen over "Login with OTP".
    """
    priorities = (
        "continue", "next", "sign in", "log in", "login",
        "verify", "submit", "confirm", "authenticate",
    )
    labelled = [
        (button, " ".join(str(button.get("label") or "").split()).casefold())
        for button in buttons
    ]
    for preferred in priorities:
        matches = [button for button, label in labelled if label == preferred]
        if matches:
            return matches[0] if len(matches) == 1 else None
    matches = [
        button for button, label in labelled
        if label.startswith(tuple(preferred + " " for preferred in priorities))
    ]
    return matches[0] if len(matches) == 1 else None


def is_eligible_approved_urbanpiper_item(record: dict) -> bool:
    """Require a complete, final-approved, direct and unambiguous live item."""
    selected_plu = str(
        record.get("approved_target_plu")
        or record.get("target_plu")
        or record.get("plu")
        or ""
    ).strip().upper()
    authorised_plu = str(
        record.get("approved_target_plu")
        or record.get("plu")
        or ""
    ).strip().upper()
    return bool(
        record.get("review_decision") == "Approved for mapping"
        and record.get("mapping_approval_status") == "Approved for mapping"
        and record.get("sync_status") == "Ready for dry-run"
        and record.get("source_validation_status") == "Validated"
        and not record.get("missing_data")
        and not record.get("tag_mapping_reasons")
        and record.get("plu_status") == "Direct PLU"
        and record.get("plu_type_valid") is True
        and not record.get("duplicate_plu")
        and selected_plu
        and authorised_plu
        and (
            selected_plu == str(record.get("plu") or "").strip().upper()
            or record.get("manual_mapping_approved") is True
        )
    )


def approved_items_ready_to_publish(records: list[dict]) -> list[dict]:
    """Return only final-approved, fully eligible items not already verified in Atlas."""
    return [
        record
        for record in records
        if is_eligible_approved_urbanpiper_item(record)
        and str(record.get("urbanpiper_update_status") or "").strip() != "Verified"
    ]


def default_urbanpiper_aggregators(
    record: dict,
    available_platforms: list[str] | None = None,
) -> list[str]:
    """Preselect every supported aggregator represented in the approved source."""
    platforms = available_platforms or ["Deliveroo", "Just Eat", "Uber Eats"]
    required = record.get("required_tags") or {}
    return [platform for platform in platforms if platform in required]
