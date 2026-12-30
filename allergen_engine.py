from __future__ import annotations

import re
import unicodedata
from collections import defaultdict, Counter
from typing import Any

from xlsx_reader import ReadOnlyXlsx


def _open_source_reader(source: Any) -> tuple[Any, bool]:
    """Return a workbook-like reader and whether this function owns its lifecycle.

    The Google Sheets adapter exposes the same read-only interface as ReadOnlyXlsx:
    sheet_names, read_sheet(name), and close(). This keeps parsing and business
    rules independent of the source storage technology.
    """
    if all(hasattr(source, name) for name in ("sheet_names", "read_sheet", "close")):
        return source, False
    return ReadOnlyXlsx(source), True

ALLERGENS = [
    "Celery", "Cereals containing Gluten", "Crustaceans", "Eggs", "Fish", "Lupin",
    "Milk", "Molluscs", "Mustard", "Nuts", "Peanuts", "Sesame", "Soya", "Sulphites"
]

# Exact UrbanPiper CRM tag names supplied by LKN. The suffixes in the UI identify the aggregator.
TAG_MAP = {
    "Deliveroo": {
        "Celery": "allergy-celery", "Cereals containing Gluten": "allergy-gluten",
        "Crustaceans": "allergy-crustaceans", "Eggs": "allergy-eggs", "Fish": "allergy-fish",
        "Lupin": "allergy-lupin", "Milk": "allergy-milk", "Molluscs": "allergy-molluscs",
        "Mustard": "allergy-mustard", "Nuts": "allergy-nuts", "Peanuts": "allergy-peanuts",
        "Sesame": "allergy-sesame_seeds", "Soya": "allergy-soybeans",
        "Sulphites": "allergy-sulphur_dioxide_sulphites",
    },
    "Just Eat": {
        "Celery": "allergen-CELERY", "Crustaceans": "allergen-CRUSTACEANS", "Eggs": "allergen-EGGS",
        "Fish": "allergen-FISH", "Lupin": "allergen-LUPIN", "Milk": "allergen-MILK",
        "Molluscs": "allergen-MOLLUSCS", "Mustard": "allergen-MUSTARD", "Peanuts": "allergen-PEANUTS",
        "Sesame": "allergen-SESAME_SEEDS", "Soya": "allergen-SOYBEANS",
        "Sulphites": "allergen-SULPHUR_DIOXIDE_SULPHITES",
    },
    "Uber Eats": {
        "Celery": "allergen-celery", "Cereals containing Gluten": "allergen-gluten",
        "Crustaceans": "allergen-crustaceans", "Eggs": "allergen-eggs", "Fish": "allergen-fish",
        "Lupin": "allergen-lupin", "Milk": "allergen-milk", "Molluscs": "allergen-molluscs",
        "Mustard": "allergen-mustard", "Nuts": "allergen-nuts", "Peanuts": "allergen-peanuts",
        "Sesame": "allergen-sesame_seeds", "Soya": "allergen-soybeans",
        "Sulphites": "allergen-sulphur_dioxide_sulphites",
    },
}

CEREAL_TAGS = {
    "wheat": "allergen-CEREAL_WHEAT",
    "barley": "allergen-CEREAL_BARLEY",
    "oats": "allergen-CEREAL_OATS",
    "rye": "allergen-CEREAL_RYE",
    "spelt": "allergen-CEREAL_SPELT",
    "kamut": "allergen-CEREAL_KAMUT",
}
NUT_TAGS = {
    "almond": "allergen-NUTS_ALMONDS",
    "brazil": "allergen-NUTS_BRAZIL",
    "cashew": "allergen-NUTS_CASHEWS",
    "hazelnut": "allergen-NUTS_HAZELNUTS",
    "macadamia": "allergen-NUTS_MACADAMIA",
    "pecan": "allergen-NUTS_PECAN",
    "pistachio": "allergen-NUTS_PISTACHIO",
    "queensland": "allergen-NUTS_QUEENSLAND",
    "walnut": "allergen-NUTS_WALNUTS",
}

BRAND_SHEET_TO_SOURCE = {
    "Twisted London 26": "Twisted London", "Twisted London LIVE": "Twisted London LIVE",
    "Twisted London QSR": "Twisted London QSR", "Hot Chick": "Hot Chick",
    "Hot Chick LIVE": "Hot Chick LIVE", "Hot Chick QSR": "Hot Chick QSR",
    "Doritos Loaded": "Doritos Loaded", "Koreatown 1026": "Koreatown 1026",
    "Koreatown LIVE": "Koreatown LIVE", "Kuro Smash": "Kuro Smash",
    "Kuro Smash LIVE": "Kuro Smash LIVE", "Dak Dak": "Dak Dak", "Wing Fest": "Wing Fest",
    "Byron": "Byron", "Dough Bros": "Dough Bros", "Ben & Jerrys": "Ben & Jerry's",
}


def _norm(s: Any) -> str:
    return "".join(ch.lower() for ch in str(s or "") if ch.isalnum())


def _normalise_item_name(value: Any) -> str:
    """Normalise case, accents, spaces and punctuation without changing word order."""
    text = unicodedata.normalize("NFKD", _str(value))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return "".join(ch.casefold() for ch in text if ch.isalnum())


def verify_urbanpiper_identity(
    expected_plu: str,
    expected_middleware_name: str,
    actual_plu: str,
    actual_urbanpiper_name: str,
) -> tuple[bool, str]:
    """Fail closed unless the PLU and mapped UrbanPiper item name both match.

    Compare the live UrbanPiper title with the workbook's Middleware item name,
    not the internal menu item name: legitimate mapped aliases may differ.
    No fuzzy or partial name matching is permitted.
    """
    expected_code = _str(expected_plu)
    actual_code = _str(actual_plu)
    if not expected_code:
        return False, "Workbook PLU is missing"
    if not actual_code:
        return False, "UrbanPiper PLU could not be read"
    if expected_code.casefold() != actual_code.casefold():
        return False, f"PLU mismatch: workbook {expected_code} / UrbanPiper {actual_code}"

    expected_name = _str(expected_middleware_name)
    actual_name = _str(actual_urbanpiper_name)
    if not expected_name:
        return False, "Approved Middleware item name is missing"
    if not actual_name:
        return False, "UrbanPiper item name could not be read"

    if _normalise_item_name(expected_name) != _normalise_item_name(actual_name):
        return False, f"Item name mismatch: expected '{expected_name}' / found '{actual_name}'"

    return True, "PLU and UrbanPiper item name both match"


def _str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def assess_item_name_change(
    brand_tab: str,
    expected_plu: str,
    actual_plu: str,
    item_type: str,
    expected_name: str,
    actual_name: str,
    approved_rename: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Allow a name change only with an explicit, matching approval record.

    PLU and Product/Modifier remain the stable identity. A rename approval is
    scoped to one brand tab, PLU, type, old name and new name, with approver/date.
    Historical names are never silently accepted as current names.
    """
    expected_code = _str(expected_plu).upper()
    actual_code = _str(actual_plu).upper()
    if not expected_code or not actual_code:
        return False, "PLU missing; name change cannot be assessed"
    if expected_code != actual_code:
        return False, f"PLU changed or mismatched ({expected_code} / {actual_code}); item rename is not permitted"
    valid_type, marker, type_reason = validate_plu_item_type(expected_code, item_type)
    if not valid_type:
        return False, f"Product/Modifier identity check failed: {type_reason}"

    old_name = _str(expected_name)
    new_name = _str(actual_name)
    if not old_name or not new_name:
        return False, "Expected or observed item name is missing"
    if _normalise_item_name(old_name) == _normalise_item_name(new_name):
        return True, "Item name matches the current approved name"

    approval = approved_rename or {}
    required = {
        "brand_tab": _str(brand_tab),
        "plu": expected_code,
        "item_type": _str(item_type),
        "old_name": old_name,
        "new_name": new_name,
    }
    for key, expected in required.items():
        value = _str(approval.get(key))
        if key == "plu":
            value = value.upper()
        if _normalise_item_name(value) != _normalise_item_name(expected):
            return False, (
                f"Name change detected: '{old_name}' to '{new_name}'. "
                "Approval must match the exact brand tab, PLU, Product/Modifier type, old name and new name"
            )
    if not _str(approval.get("approved_by")) or not _str(approval.get("approved_at")):
        return False, "Name change detected; named approver and approval timestamp are required"
    return True, f"Approved rename for unchanged PLU {expected_code}: '{old_name}' → '{new_name}'"


def validate_plu_item_type(plu: str, item_type: str) -> tuple[bool, str, str]:
    """Verify Product/Modifier against the type marker embedded in the LKN PLU.

    Current workbook formats use character 5, 6 or 4 for the marker.
    Check these positions in that priority order. Unknown formats fail closed.
    Returns (valid, marker, explanation).
    """
    code = re.sub(r"[^A-Za-z0-9]", "", _str(plu)).upper()
    declared = _str(item_type).casefold()
    expected = {"product": "P", "modifier": "M"}.get(declared)
    if not code:
        return False, "", "PLU is missing; Product/Modifier pattern cannot be checked"
    if not expected:
        return False, "", f"Unknown item type: {item_type or 'blank'}"

    marker = ""
    marker_position = 0
    for position in (5, 6, 4):
        if len(code) >= position and code[position - 1] in ("P", "M"):
            marker = code[position - 1]
            marker_position = position
            break

    if not marker:
        return False, "", f"PLU format not recognised: no Product/Modifier marker in positions 5, 6 or 4 ({code})"
    if marker != expected:
        actual_type = "Product" if marker == "P" else "Modifier"
        return False, marker, (
            f"Item type says {item_type}, but PLU character {marker_position} "
            f"indicates {actual_type}"
        )
    return True, marker, f"{item_type} matches PLU marker {marker} at character {marker_position}"


def mapping_completion_result(
    current_status: str,
    identity_verified: bool,
    action_succeeded: bool,
    readback_verified: bool,
) -> tuple[str, str]:
    """Return the only safe next status after a middleware mapping attempt.

    Mapped is emitted only after identity, save and post-save verification pass.
    This decides the transition; the Google Sheets adapter is responsible for
    persisting it to the dedicated sync log, never into formula-driven column F.
    """
    current = _str(current_status)
    if current.casefold() == "mapped":
        return "Mapped", "Already marked Mapped; no repeat mapping action"
    if current.casefold() != "ready to map":
        return current, f"Cannot mark Mapped from current status: {current or 'blank'}"
    if not identity_verified:
        return current, "Not marked Mapped: PLU and item-name identity has not passed"
    if not action_succeeded:
        return current, "Not marked Mapped: middleware action did not complete successfully"
    if not readback_verified:
        return current, "Not marked Mapped: post-save read-back has not verified the result"
    return "Mapped", "Mapped: identity, action and post-save verification all passed"


def _direct_declared_text(source: str) -> str:
    """Remove precautionary and missing-data wording before allergen matching."""
    direct = re.split(r"\bmay\s+contain\b", source or "", maxsplit=1, flags=re.I)[0]
    direct = re.sub(r"\bno\s+data\s*(?:\([^)]*\))?", " ", direct, flags=re.I)
    direct = re.sub(r"\bnone\b", " ", direct, flags=re.I)
    return direct


def _parse_approved_recipe_text(raw_parts: list[str]) -> tuple[set[str], list[str], list[str], str]:
    """Return standard allergens present, missing-data flags, mapping warnings, combined source text."""
    source = " | ".join(p for p in raw_parts if p)
    low = source.lower()
    if "see individual items" in low:
        return set(), ["Bundle points to individual items; no direct allergen declaration"], [], source
    if not source.strip():
        return set(), ["No approved recipe declaration found"], [], source

    missing = []
    if re.search(r"\bno data\b", source, re.I):
        missing.append("At least one ingredient has missing allergen information")

    # Strip precautionary wording separately for each ingredient declaration.
    # Do not let one ingredient's May Contain note erase later ingredients.
    direct = " | ".join(_direct_declared_text(part) for part in raw_parts if part)

    patterns = {
        "Celery": r"\bcelery\b",
        "Cereals containing Gluten": r"\b(gluten|wheat|barley|rye|oats|spelt|kamut|khorasan)\b",
        "Crustaceans": r"\bcrustaceans?\b",
        "Eggs": r"\beggs?\b",
        "Fish": r"\bfish\b",
        "Lupin": r"\blupin\b",
        "Milk": r"\bmilk\b",
        "Molluscs": r"\bmolluscs?\b",
        "Mustard": r"\bmustard\b",
        "Nuts": r"\b(tree\s+nuts?|almonds?|hazelnuts?|walnuts?|cashews?|pecans?|pecan\s+nuts?|brazil\s+nuts?|pistachios?|pistachio\s+nuts?|macadamia|queensland\s+nuts?)\b",
        "Peanuts": r"\bpeanuts?\b",
        "Sesame": r"\bsesame\b",
        "Soya": r"\bsoya\b|\bsoybeans?\b",
        "Sulphites": r"\b(sulphites?|sulfur\s+dioxide|sulphur\s+dioxide)\b",
    }
    present = {allergen for allergen, pat in patterns.items() if re.search(pat, direct, re.I)}

    warnings = []
    # Just Eat uses specific cereal/nut variants; do not guess when the source only says generic gluten/tree nuts.
    cereal_tokens = [t for t in CEREAL_TAGS if re.search(rf"\b{t}\b", direct, re.I)]
    if "Cereals containing Gluten" in present and not cereal_tokens:
        warnings.append("Just Eat requires a cereal-specific tag, but the approved text only identifies generic gluten")
    nut_specifics = [t for t in NUT_TAGS if re.search(rf"\b{t}s?\b", direct, re.I)]
    if "Nuts" in present and not nut_specifics:
        warnings.append("Just Eat requires a nut-specific tag, but the approved text only identifies generic tree nuts")
    return present, missing, warnings, source


def _points_to_flavours(raw_parts: list[str]) -> bool:
    """True when a recipe declaration only says that its flavours hold the allergens."""
    return any(re.search(r"\bsee\s+(?:each|every|the)?\s*flavou?rs?\b", part or "", re.I) for part in raw_parts)


def _ticked_allergens(row: list[Any]) -> tuple[set[str], bool]:
    """Read the 14 allergen columns of a brand tab; the flag says every cell is filled in."""
    cells = [_str(row[6 + i]) if len(row) > 6 + i else "" for i in range(len(ALLERGENS))]
    return {allergen for allergen, cell in zip(ALLERGENS, cells) if cell == "\u2713"}, all(cells)


def _flavour_cereals(ticked: set[str], flavours: list[str]) -> str:
    """Name the cereals found in every flavour, for Just Eat's cereal-specific tags."""
    # Dips are listed with the flavours, so only entries with every ticked allergen count.
    texts = [
        _direct_declared_text(text) for text in flavours
        if ticked <= _parse_approved_recipe_text([text])[0]
    ]
    shared = [t for t in CEREAL_TAGS if texts and all(re.search(rf"\b{t}\b", text, re.I) for text in texts)]
    return ", ".join(shared)


def _make_tags(present: set[str], raw_text: str) -> dict[str, list[str]]:
    tags = {platform: [] for platform in TAG_MAP}
    for allergen in ALLERGENS:
        if allergen not in present:
            continue
        for platform in ("Deliveroo", "Uber Eats"):
            tag = TAG_MAP[platform].get(allergen)
            if tag:
                tags[platform].append(tag)
        if allergen not in ("Cereals containing Gluten", "Nuts"):
            tag = TAG_MAP["Just Eat"].get(allergen)
            if tag:
                tags["Just Eat"].append(tag)

    # Just Eat cereal subtypes: tag each explicitly identified cereal, not a guessed generic cereal.
    direct = _direct_declared_text(raw_text)
    for token, tag in CEREAL_TAGS.items():
        if re.search(rf"\b{token}\b", direct, re.I) and "Cereals containing Gluten" in present:
            tags["Just Eat"].append(tag)
    for token, tag in NUT_TAGS.items():
        if re.search(rf"\b{token}s?\b", direct, re.I) and "Nuts" in present:
            tags["Just Eat"].append(tag)
    for platform in tags:
        tags[platform] = list(dict.fromkeys(tags[platform]))
    return tags


def available_brand_tabs(source: Any) -> list[dict[str, str]]:
    """List supported brand tabs without deriving or processing their allergen data."""
    xlsx, owns_reader = _open_source_reader(source)
    try:
        return [
            {"brand": brand, "tab": tab}
            for tab, brand in BRAND_SHEET_TO_SOURCE.items()
            if tab in xlsx.sheet_names
        ]
    finally:
        if owns_reader:
            xlsx.close()


def is_not_on_platform_menu(source_notes: str) -> bool:
    """True when the workbook explicitly says a row is not on the platform menu."""
    return "not on the platform menu list" in (source_notes or "").casefold()


def classify_plu_target(
    brand_tab: str,
    item_name: str,
    recipe_mapping: str,
    plu: str,
    middleware_status: str,
    middleware_action: str,
) -> tuple[str, str]:
    """Classify why a row has or does not have a direct UrbanPiper PLU.

    Returns (classification, candidate_target_plu). A shared PLU or variant
    candidate is never treated as an approved direct automation target.
    """
    if "QSR" in brand_tab.upper():
        return "Not in UrbanPiper — QSR tab", ""

    if plu:
        return "Direct PLU", plu

    shared = re.search(
        r"\bshared\s+flavou?r\s+PLU\s*:\s*([A-Za-z0-9_-]+)",
        middleware_action or "",
        flags=re.I,
    )
    if shared or "uses shared flavour plu" in (middleware_status or "").casefold():
        return "Shared flavour PLU — confirmation required", shared.group(1) if shared else ""

    variant_text = f"{item_name} {recipe_mapping}".casefold()
    if "halal" in variant_text or "variant" in variant_text or "sub-item" in variant_text:
        return "Variant / sub-item — parent mapping required", ""

    if "plu needed" in (middleware_status or "").casefold():
        return "PLU pending — not linked to UrbanPiper", ""

    return "Missing target mapping — classification required", ""


def load_lkn_workbook(
    path: Any,
    selected_tab: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load approved data across all supported brand tabs by default.

    The application passes no selected_tab, so every supported brand tab is parsed
    for allergen and middleware analysis in one run. An explicit selected_tab is
    still supported for targeted diagnostics. A PLU index is always read across
    all brand tabs to detect cross-tab duplicate targets safely.
    """
    xlsx, owns_reader = _open_source_reader(path)
    try:
        required_sheets = ["Approved data", "Rules"]
        for name in required_sheets:
            if name not in xlsx.sheet_names:
                raise ValueError(f"Workbook is missing required tab: {name}")

        available_tabs = [n for n in BRAND_SHEET_TO_SOURCE if n in xlsx.sheet_names]
        if selected_tab is not None and selected_tab not in available_tabs:
            raise ValueError(f"Selected brand tab is not available in this workbook: {selected_tab}")

        approved = xlsx.read_sheet("Approved data")
        pair_lookup: dict[str, dict[str, str]] = {}
        flavour_lookup: dict[str, dict[str, list[str]]] = {}
        if len(approved) > 1:
            for col in range(0, min(len(approved[1]), 32), 2):
                brand = _str(approved[1][col])
                if not brand:
                    continue
                lookup: dict[str, str] = {}
                flavours: dict[str, list[str]] = {}
                parent = ""
                for row in approved[4:]:
                    item = _str(row[col] if col < len(row) else None)
                    decl = _str(row[col + 1] if col + 1 < len(row) else None)
                    if item:
                        lookup[item] = decl
                        # Entries that start with an arrow belong to the item above them.
                        if item.startswith("\u21b3"):
                            flavours.setdefault(parent, []).append(decl)
                        else:
                            parent = item
                pair_lookup[_norm(brand)] = lookup
                flavour_lookup[_norm(brand)] = flavours

        # Build a PLU-only index across all brand tabs for duplicate detection.
        # This does not derive allergens or create records for unselected tabs.
        plu_locations: dict[str, list[dict[str, str]]] = defaultdict(list)
        for sheet_name in available_tabs:
            rows = xlsx.read_sheet(sheet_name)
            for row in rows[5:]:
                if len(row) < 3:
                    continue
                item_type = _str(row[1])
                plu = _str(row[2])
                source_notes = _str(row[21]) if len(row) > 21 else ""
                # Recipe-builder-only components are not UrbanPiper targets.
                if (
                    item_type in ("Product", "Modifier")
                    and plu
                    and not is_not_on_platform_menu(source_notes)
                ):
                    plu_locations[plu].append({
                        "brand_tab": sheet_name,
                        "item": _str(row[0]),
                    })

        selected_tabs = [selected_tab] if selected_tab else available_tabs
        records: list[dict[str, Any]] = []

        for sheet_name in selected_tabs:
            source_brand = BRAND_SHEET_TO_SOURCE[sheet_name]
            lookup = pair_lookup.get(_norm(source_brand), {})
            flavours = flavour_lookup.get(_norm(source_brand), {})
            rows = xlsx.read_sheet(sheet_name)

            for row_number, row in enumerate(rows[5:], start=6):
                if len(row) < 27:
                    continue
                item_type = _str(row[1])
                if item_type not in ("Product", "Modifier"):
                    continue

                item_name = _str(row[0])
                plu = _str(row[2])
                middleware_name = _str(row[3])
                middleware_action = _str(row[4])
                middleware_status = _str(row[5])
                review_status = _str(row[20])
                source_notes = _str(row[21])
                platform_scope_review_required = is_not_on_platform_menu(source_notes)
                recipe_mapping = _str(row[25])

                tokens = [t.strip() for t in recipe_mapping.split("||") if t.strip()]
                missing_lookup = [t for t in tokens if t not in lookup]
                raw_parts = [lookup[t] for t in tokens if t in lookup]
                if not tokens:
                    missing_lookup = ["No recipe builder item linked"]
                if missing_lookup:
                    raw_parts = []

                present, missing_data, map_warnings, raw_text = _parse_approved_recipe_text(raw_parts)
                if missing_lookup:
                    missing_data.append("Recipe builder link could not be resolved: " + "; ".join(missing_lookup[:3]))

                direct_text = " | ".join(_direct_declared_text(part) for part in raw_parts if part)
                ticked, all_filled = _ticked_allergens(row)
                if _points_to_flavours(raw_parts):
                    # The matrix ticks what every flavour contains. "See each flavour" never means "none".
                    if not all_filled:
                        missing_data.append(
                            "The recipe points to its flavours, but the allergen columns are not filled in"
                        )
                    present = ticked
                    cereals = _flavour_cereals(ticked, [text for t in tokens for text in flavours.get(t, [])])
                    direct_text = f"{', '.join(a for a in ALLERGENS if a in ticked)}, {cereals}"
                    if "Cereals containing Gluten" in ticked and not cereals:
                        map_warnings.append(
                            "Just Eat requires a cereal-specific tag, but the flavours do not share one cereal"
                        )
                    if "Nuts" in ticked:
                        map_warnings.append(
                            "Just Eat requires a nut-specific tag, but the matrix only identifies tree nuts"
                        )
                unread = [a for a in ALLERGENS if a in ticked - present]
                if unread:
                    missing_data.append(
                        "The brand tab ticks allergens that the recipe declaration does not show: " + ", ".join(unread)
                    )
                tags = _make_tags(present, direct_text)
                plu_status, candidate_target_plu = classify_plu_target(
                    sheet_name, item_name, recipe_mapping, plu, middleware_status, middleware_action
                )
                type_check_plu = plu or candidate_target_plu
                if "QSR" in sheet_name.upper() or not type_check_plu:
                    plu_type_valid = None
                    plu_type_marker = ""
                    plu_type_status = "Not checked — no UrbanPiper PLU target"
                    plu_type_reason = "No direct or candidate PLU is available for type validation"
                else:
                    plu_type_valid, plu_type_marker, plu_type_reason = validate_plu_item_type(
                        type_check_plu, item_type
                    )
                    plu_type_status = (
                        f"Matches PLU marker {plu_type_marker}"
                        if plu_type_valid else "Blocked — PLU / Product-Modifier mismatch or unknown format"
                    )
                records.append({
                    "brand": source_brand,
                    "brand_tab": sheet_name,
                    "item": item_name,
                    "item_type": item_type,
                    "plu": plu,
                    "target_plu": candidate_target_plu,
                    "plu_status": plu_status,
                    "plu_type_valid": plu_type_valid,
                    "plu_type_marker": plu_type_marker,
                    "plu_type_status": plu_type_status,
                    "plu_type_reason": plu_type_reason,
                    "middleware_name": middleware_name,
                    "identity_check_status": "Pending — scraper integration not yet connected",
                    "middleware_action": middleware_action,
                    "middleware_status": middleware_status,
                    "review_status": review_status,
                    "source_notes": source_notes,
                    "platform_scope_review_required": platform_scope_review_required,
                    "platform_scope_status": (
                        "Review required — workbook note says not on platform menu"
                        if platform_scope_review_required else "No non-platform note detected"
                    ),
                    "recipe_builder_mapping": recipe_mapping,
                    "source_allergen_text": raw_text,
                    "allergens_present": [a for a in ALLERGENS if a in present],
                    "missing_data": missing_data,
                    "mapping_warnings": map_warnings,
                    "required_tags": tags,
                    "source_row": row_number,
                })

        for rec in records:
            locations = plu_locations.get(rec["plu"], []) if rec["plu"] else []
            rec["duplicate_plu"] = len(locations) > 1
            rec["duplicate_locations"] = [
                f"{x['brand_tab']}: {x['item']}" for x in locations
            ] if len(locations) > 1 else []

            # Source validation and UrbanPiper targeting are deliberately separate.
            source_reasons = []
            if rec["review_status"].casefold() != "approved":
                source_reasons.append(f"Review status is {rec['review_status'] or 'blank'}")
            source_reasons.extend(rec["missing_data"])
            rec["source_validation_reasons"] = list(dict.fromkeys(source_reasons))
            rec["source_validation_status"] = "Validated" if not source_reasons else "Blocked"

            # Aggregator subtype/tag ambiguity is kept separate from source-data validity.
            rec["tag_mapping_reasons"] = list(dict.fromkeys(rec["mapping_warnings"]))
            sync_reasons = []
            if rec["plu_status"] == "Not in UrbanPiper — QSR tab":
                # QSR has no UrbanPiper target by design; source validation remains separate.
                sync_status = "Not applicable — QSR is not an UrbanPiper target"
            elif source_reasons:
                sync_status = "Blocked by source validation"
                sync_reasons.extend(source_reasons)
            elif rec["tag_mapping_reasons"]:
                sync_status = "Aggregator tag mapping review required"
                sync_reasons.extend(rec["tag_mapping_reasons"])
            elif rec["plu_type_valid"] is False:
                sync_status = "Blocked — PLU / Product-Modifier mismatch"
                sync_reasons.append(rec["plu_type_reason"])
            elif rec["plu_status"] == "Shared flavour PLU — confirmation required":
                sync_status = "Shared PLU — confirm exact target before syncing"
                sync_reasons.append("Shared flavour PLU requires explicit target confirmation")
            elif rec["plu_status"] == "Variant / sub-item — parent mapping required":
                sync_status = "Variant / sub-item — parent mapping required"
                sync_reasons.append("Confirm whether this variant has its own UrbanPiper item or a verified parent/modifier target")
            elif rec["plu_status"] == "PLU pending — not linked to UrbanPiper":
                sync_status = "Awaiting PLU / UrbanPiper mapping"
                sync_reasons.append("No direct UrbanPiper PLU is assigned")
            elif rec["plu_status"] == "Missing target mapping — classification required":
                sync_status = "Target mapping review required"
                sync_reasons.append("Missing PLU has not been classified")
            elif rec["duplicate_plu"]:
                sync_status = "Duplicate PLU — target is ambiguous"
                sync_reasons.append("PLU appears in multiple workbook tabs: " + "; ".join(rec["duplicate_locations"]))
            elif rec["middleware_status"].casefold() == "mapped":
                sync_status = "Mapped — no repeat action required"
            elif rec["middleware_status"].casefold() == "ready to map" and rec["plu"] and rec["middleware_name"]:
                sync_status = "Ready for dry-run"
            else:
                sync_status = "Middleware mapping/status review required"
                sync_reasons.append(
                    f"Middleware status is {rec['middleware_status'] or 'blank'} or middleware item name is missing"
                )

            rec["base_sync_status"] = sync_status
            rec["base_sync_reasons"] = list(dict.fromkeys(sync_reasons))
            if rec["platform_scope_review_required"]:
                sync_status = "Platform scope review required"
                sync_reasons = [
                    "Workbook source note says this row is not on the platform menu list; confirm whether it is a live menu item or a recipe-builder component."
                ] + sync_reasons

            rec["sync_status"] = sync_status
            rec["sync_reasons"] = list(dict.fromkeys(sync_reasons))
            rec["hold_reasons"] = list(dict.fromkeys(source_reasons + sync_reasons))
            rec["status"] = "Ready for dry-run" if sync_status == "Ready for dry-run" else "Hold / review"

        ready = sum(1 for r in records if r["sync_status"] == "Ready for dry-run")
        source_validated = sum(1 for r in records if r["source_validation_status"] == "Validated")
        qsr_na = sum(1 for r in records if r["sync_status"] == "Not applicable — QSR is not an UrbanPiper target")
        target_review = sum(
            1 for r in records
            if r["sync_status"] in (
                "Aggregator tag mapping review required",
                "Blocked — PLU / Product-Modifier mismatch",
                "Shared PLU — confirm exact target before syncing",
                "Variant / sub-item — parent mapping required",
                "Awaiting PLU / UrbanPiper mapping",
                "Target mapping review required",
                "Duplicate PLU — target is ambiguous",
                "Middleware mapping/status review required",
                "Platform scope review required",
            )
        )

        summary = {
            "source_file": getattr(path, "name", str(path)),
            "source_tabs": len(xlsx.sheet_names),
            "brand_tabs_available": len(available_tabs),
            "selected_tab": selected_tab or "All supported brand tabs",
            "records": len(records),
            "source_validated": source_validated,
            "source_blocked": len(records) - source_validated,
            "ready_for_dry_run": ready,
            "mapped": sum(1 for r in records if r["sync_status"] == "Mapped — no repeat action required"),
            "held_for_review": len(records) - ready,
            "not_in_urbanpiper_qsr": qsr_na,
            "target_mapping_review": target_review,
            "missing_plu": sum(1 for r in records if not r["plu"]),
            "duplicate_plu_records": sum(1 for r in records if r["duplicate_plu"]),
            "plu_type_mismatch_records": sum(1 for r in records if r["plu_type_valid"] is False),
            "unverified_recipe_records": sum(1 for r in records if r["missing_data"]),
            "mapping_warning_records": sum(1 for r in records if r["mapping_warnings"]),
            "formula_export_note": "The XLSX contains Google Sheets-only formula wrappers in some calculated tabs. This prototype derives allergens from Approved data and reads PLU/status fields from every supported brand tab. All supported brand tabs are analysed together, with cross-tab direct-PLU duplicate detection and a separate reviewer scope gate for rows explicitly noted as not on the platform menu.",
        }
        return records, summary
    finally:
        if owns_reader:
            xlsx.close()
