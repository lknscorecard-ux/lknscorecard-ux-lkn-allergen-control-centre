"""Playwright browser connector reusing the tested LKN UrbanPiper session.

It opens the existing local profile, navigates to the verified Atlas Items route,
searches one source PLU, reads selected tag chips, and can
apply a complete ADD / REMOVE plan. Saving is restricted to one uniquely
identified visible Save / Update control; the item is then reloaded for
read-back verification. Ambiguous or missing Save controls fail closed.
"""
from __future__ import annotations

import os
import queue
import re
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from typing import Any, Callable

from allergen_engine import TAG_MAP, CEREAL_TAGS, NUT_TAGS

LOGIN_URL = "https://login.urbanpiper.com/"
ATLAS_ITEMS_URL = "https://atlas.urbanpiper.com/items"

_SENSITIVE_QUERY_KEYS = {
    "access_token", "refresh_token", "id_token", "token",
    "auth_token", "authorization", "code", "client_secret",
}


def redact_sensitive_url(url: str) -> str:
    """Remove authentication material from URLs before returning/logging diagnostics."""
    try:
        parsed = urlsplit(str(url or ""))
        safe_query = [
            (key, "[redacted]" if key.casefold() in _SENSITIVE_QUERY_KEYS else value)
            for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        ]
        return urlunsplit((
            parsed.scheme,
            parsed.netloc,
            parsed.path,
            urlencode(safe_query, doseq=True),
            "",  # Fragments can also carry tokens; never include them in diagnostics.
        ))
    except (TypeError, ValueError):
        return "[URL redacted]"


def collapse_duplicate_password_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Show identical password controls in one form once, while filling all aliases.

    Only fields carrying the same non-empty form-scoped duplicate key are grouped.
    Password inputs with different names/autocomplete/labels remain separate, so
    current/new/confirmation password flows are not accidentally conflated.
    """
    result: list[dict[str, Any]] = []
    grouped: dict[str, dict[str, Any]] = {}
    for field in fields:
        duplicate_key = str(field.get("duplicate_key") or "")
        if str(field.get("type") or "").casefold() != "password" or not duplicate_key:
            result.append({**field, "keys": [str(field.get("key") or "")]})
            continue

        existing = grouped.get(duplicate_key)
        if existing is None:
            entry = {**field, "keys": [str(field.get("key") or "")]}
            grouped[duplicate_key] = entry
            result.append(entry)
        else:
            key = str(field.get("key") or "")
            if key and key not in existing["keys"]:
                existing["keys"].append(key)

    for field in result:
        field.pop("duplicate_key", None)
    return result


def is_human_verification_text(text: str) -> bool:
    """Detect explicit CAPTCHA/image/audio challenge wording; never solve it automatically.

    The passive "protected by reCAPTCHA" badge asks nothing of the user, so the
    product name alone is not a challenge.
    """
    value = " ".join(str(text or "").split()).casefold()
    markers = (
        "image challenge",
        "audio challenge",
        "get a new challenge",
        "get an audio challenge",
        "select all images",
        "verify you are human",
        "security challenge",
        "not a robot",
        "complete the captcha",
        "solve the captcha",
        "enter the captcha",
    )
    return any(marker in value for marker in markers)


def is_atlas_items_url(url: str) -> bool:
    """Accept only the actual UrbanPiper Atlas Items route, not the business switcher."""
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold()
        path = parsed.path.rstrip("/").casefold()
        return bool(
            parsed.scheme in {"http", "https"}
            and "urbanpiper" in host
            and "atlas" in host
            and path.endswith("/items")
            and "/items/edit/" not in path
        )
    except (TypeError, ValueError):
        return False


def is_atlas_item_editor_url(url: str) -> bool:
    """Recognise one item's editor, which Atlas opens over the Items list."""
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold()
        path = parsed.path.casefold()
        return "urbanpiper" in host and "atlas" in host and any(
            f"/{section}/edit/" in path for section in ("items", "modifiers")
        )
    except (TypeError, ValueError):
        return False


def atlas_section(item_type: str) -> str:
    """Atlas keeps modifiers in their own catalogue, separate from products."""
    return "modifiers" if str(item_type or "").strip().casefold() == "modifier" else "items"


def is_atlas_modifiers_url(url: str) -> bool:
    """Accept only the Atlas Modifiers list route."""
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold()
        return "urbanpiper" in host and "atlas" in host and parsed.path.rstrip("/").casefold() == "/modifiers"
    except (TypeError, ValueError):
        return False


def navigation_href_matches_target(href: str, target: str) -> bool:
    """Return whether a visible navigation href points to an Atlas section route.

    Only list-level Items/Modifiers routes are accepted; product edit/detail
    routes must never be mistaken for a navigation destination.
    """
    try:
        path = urlsplit(str(href or "")).path.casefold().rstrip("/")
        segments = [segment for segment in path.split("/") if segment]
        target = str(target or "").strip().casefold()
        if target not in {"items", "modifiers"}:
            return False
        if target not in segments:
            return False
        if target == "items" and "edit" in segments:
            return False
        return bool(segments and segments[-1] == target)
    except (TypeError, ValueError):
        return False


def select_active_browser_page(
    pages: list[Any],
    current_page: Any,
    previously_seen_pages: list[Any],
    hosted: bool = False,
) -> Any | None:
    """Follow a newly opened UrbanPiper SSO/MFA tab without stealing old tabs.

    Hosted sessions follow the latest page because their whole browser is
    controlled by the server. Local sessions keep the current page unless a
    genuinely new page has appeared in this Playwright context; that new page
    is commonly the UrbanPiper authentication hand-off or MFA popup.
    """
    live_pages = []
    for page in pages:
        try:
            if not page.is_closed():
                live_pages.append(page)
        except Exception:
            continue
    if not live_pages:
        return None
    if hosted:
        return live_pages[-1]

    known_ids = {id(page) for page in previously_seen_pages}
    newly_opened = [page for page in live_pages if id(page) not in known_ids]
    if newly_opened:
        return newly_opened[-1]
    if current_page is not None and any(page is current_page for page in live_pages):
        return current_page
    return live_pages[-1]


def is_business_selector_screen(body_text: str) -> bool:
    """Identify the Ordermark business picker even though it lives on the Atlas hostname."""
    return "select a business" in " ".join(str(body_text or "").split()).casefold()


def is_atlas_workspace_page(url: str, body_text: str = "") -> bool:
    """Require Atlas app navigation, not merely its hostname or business/app picker."""
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold()
        path = parsed.path.rstrip("/").casefold()
        text = " ".join(str(body_text or "").split()).casefold()
        if (
            parsed.scheme not in {"http", "https"}
            or "urbanpiper" not in host
            or "atlas" not in host
            or path in {"/auth-service", "/auth-service/login"}
            or is_business_selector_screen(text)
        ):
            return False

        # The post-business app chooser can still be served from the Atlas
        # hostname. Treat Atlas as open only when its own navigation is present,
        # not because the domain or page title contains "Atlas".
        nav_markers = {
            marker for marker in ("catalogue", "menu", "items", "modifiers", "orders", "analytics", "reports")
            if marker in text
        }
        return (
            {"catalogue", "items"}.issubset(nav_markers)
            or {"menu", "items"}.issubset(nav_markers)
            or {"menu", "modifiers"}.issubset(nav_markers)
            or {"menu", "orders"}.issubset(nav_markers)
            or is_atlas_items_url(url)
        )
    except (TypeError, ValueError):
        return False


def is_lkn_atlas_workspace_page(url: str, body_text: str = "") -> bool:
    """Require the selected Atlas workspace to be Lean Kitchen Network itself."""
    text = " ".join(str(body_text or "").split()).casefold()
    return bool(
        is_atlas_workspace_page(url, body_text)
        and not is_business_selector_screen(text)
        # Atlas shortens the account name in its header ("Lean Kitchen Netw…").
        and re.search(r"lean kitchen netw(ork\b|\s*(…|\.\.\.))", text)
    )


def is_atlas_launch_pending(url: str, body_text: str = "") -> bool:
    """Recognise the Atlas auth-service interstitial while the selected app launches."""
    try:
        parsed = urlsplit(str(url or ""))
        host = (parsed.hostname or "").casefold()
        path = parsed.path.rstrip("/").casefold()
        text = " ".join(str(body_text or "").split()).casefold()
        if "urbanpiper" not in host or "atlas" not in host:
            return False
        # The auth-service URL is shared by the business selector, app chooser,
        # and post-selection SSO hand-off. Only the visible "Authenticating..."
        # state proves the Atlas tile has already been clicked.
        if is_business_selector_screen(text):
            return False
        return "authenticating" in text
    except (TypeError, ValueError):
        return False


def is_logout_action_label(label: str) -> bool:
    """Never offer sign-out controls as a login or authorisation action."""
    normalised = " ".join(str(label or "").split()).casefold()
    return normalised in {"logout", "log out", "sign out", "signout"}


LOGIN_FIELD_SELECTOR = "input:visible, textarea:visible"
LOGIN_BUTTON_SELECTOR = (
    "button:visible, [role='button']:visible, "
    "input[type='submit']:visible, input[type='button']:visible"
)
LOGIN_OPTION_SELECTOR = "a[href*='/login/']:visible"
PLATFORM_SUFFIX = {
    "Deliveroo": "deliveroo",
    "Just Eat": "justeat",
    "Uber Eats": "ubereats",
}


class UrbanPiperConnectionError(RuntimeError):
    """UrbanPiper browser or item interaction failed."""


class AtlasMatchError(UrbanPiperConnectionError):
    """No single Atlas entry has both the approved PLU and the approved name."""

    def __init__(self, message: str, same_plu_names: list[str]):
        super().__init__(message)
        # Atlas names of the entries that do hold the approved PLU.
        self.same_plu_names = list(same_plu_names)


def default_profile_dir(app_dir: str | Path) -> Path:
    """Return a private, persistent UrbanPiper profile for the current OS user.

    An explicit environment override has highest priority. Preserve the original
    test profile when it already exists, so the primary test machine keeps its
    established login. New users receive a profile in their OS user-data folder,
    never inside the shared repository directory.
    """
    configured = os.environ.get("LKN_URBANPIPER_PROFILE_DIR", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()

    legacy = (
        Path.home()
        / "Desktop"
        / "LKN-UrbanPiper-Test"
        / "urbanpiper_profile"
    )
    if legacy.exists():
        return legacy.resolve()

    if sys.platform == "darwin":
        base_dir = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base_dir = Path(
            os.environ.get("LOCALAPPDATA")
            or (Path.home() / "AppData" / "Local")
        )
    else:
        base_dir = Path(
            os.environ.get("XDG_DATA_HOME")
            or (Path.home() / ".local" / "share")
        )

    return (
        base_dir
        / "LKN"
        / "AllergenControlCentre"
        / "UrbanPiperProfile"
    ).expanduser().resolve()




def urbanpiper_headless_enabled(profile_dir: str | Path | None = None) -> bool:
    """Use background Chromium after a local authenticated session has been saved.

    An explicit environment setting overrides automatic mode. New profiles remain
    visible for their first sign-in; once a protected local storage-state snapshot
    exists, reconnects default to headless/background operation.
    """
    configured = os.environ.get("LKN_URBANPIPER_HEADLESS", "").strip().casefold()
    if configured:
        return configured in {"1", "true", "yes", "on"}
    return bool(profile_dir and storage_state_backup_path(profile_dir).is_file())


def storage_state_backup_path(profile_dir: str | Path) -> Path:
    """Return the local-only path for a Playwright auth-state recovery snapshot."""
    return Path(profile_dir).expanduser().resolve() / "urbanpiper_storage_state.json"


def recent_atlas_items_url(profile_dir: str | Path) -> str | None:
    """Return the most recently visited Atlas Items list URL from this Chrome profile.

    The URL is read from Chrome's local History database so the connector can
    reopen the last-used Items page without asking the reviewer to navigate
    the Atlas menus again. Only UrbanPiper URLs whose path ends in /items are
    eligible; edit/detail URLs are deliberately excluded.
    """
    profile = Path(profile_dir).expanduser().resolve()
    history_files = [profile / "History"]
    try:
        history_files.extend(
            path / "History" for path in profile.iterdir()
            if path.is_dir() and (path / "History").is_file()
        )
    except OSError:
        pass

    candidates: list[tuple[int, str]] = []
    for history_file in history_files:
        if not history_file.is_file():
            continue
        try:
            with sqlite3.connect(history_file.as_uri() + "?mode=ro", uri=True) as db:
                rows = db.execute(
                    "SELECT url, last_visit_time FROM urls "
                    "WHERE lower(url) LIKE '%urbanpiper%' "
                    "AND lower(url) LIKE '%/items%' "
                    "ORDER BY last_visit_time DESC LIMIT 100"
                ).fetchall()
        except sqlite3.Error:
            continue

        for url, last_visit in rows:
            try:
                parsed = urlsplit(str(url))
                path = parsed.path.rstrip("/").casefold()
                if is_atlas_items_url(str(url)):
                    candidates.append((int(last_visit or 0), str(url)))
            except (TypeError, ValueError):
                continue

    if not candidates:
        return None
    return max(candidates, key=lambda value: value[0])[1]


def is_exact_save_action_label(label: str) -> bool:
    """Recognise only unambiguous save/update controls; never generic submit actions."""
    normalised = " ".join(str(label or "").split()).casefold()
    return normalised in {"save", "save changes", "update", "update item"}


def build_tag_options(required_tags: dict[str, list[str]]) -> list[tuple[str, str, str]]:
    result = []
    for platform in ("Deliveroo", "Just Eat", "Uber Eats"):
        for tag in required_tags.get(platform, []) or []:
            tag = str(tag).strip()
            if tag:
                result.append((tag, platform, f"{tag} ({PLATFORM_SUFFIX[platform]})"))
    return result


def is_plu_field_identifier(value: str) -> bool:
    """Recognise explicit PLU or POS ID labels, including Atlas' grouped label text.

    Atlas renders its input labels as repeated accessibility text such as
    'POS ID | POS ID | Title'. Split those label fragments before matching.
    A POS ID is only an identity candidate: the caller must still compare its
    live value exactly against the approved source PLU before any write.
    """
    identifiers = {
        "plu", "itemplu", "productplu", "plucode",
        "itemplucode", "productplucode",
        "posid", "itemposid", "productposid", "pointofsaleid",
    }
    parts = str(value or "").casefold().replace("/", "|").split("|")
    normalised_parts = [
        "".join(char for char in part if char.isalnum()).strip()
        for part in parts
    ]
    return any(part in identifiers for part in normalised_parts)


def is_authorised_single_item_plu(plu: str, authorised_plu: str) -> bool:
    """Allow a live action only for the exact one-item PLU authorised by the caller."""
    selected = str(plu or "").strip().upper()
    authorised = str(authorised_plu or "").strip().upper()
    return bool(selected and authorised and selected == authorised)


def _strip_platform_suffix(value: str) -> str:
    """Selected chips may show either a bare tag or the option's platform suffix."""
    value = str(value or "").strip()
    for suffix in (" (deliveroo)", " (justeat)", " (ubereats)"):
        if value.endswith(suffix):
            return value[:-len(suffix)].strip()
    return value


KNOWN_ALLERGEN_TAGS = {
    tag
    for platform_tags in TAG_MAP.values()
    for tag in platform_tags.values()
    if tag
} | set(CEREAL_TAGS.values()) | set(NUT_TAGS.values())

# Preserve allergen tags that belong to aggregators excluded from the current run.
# Just Eat has cereal- and nut-specific tags in addition to its general TAG_MAP.
ALLERGEN_TAGS_BY_PLATFORM = {
    "Deliveroo": set(TAG_MAP["Deliveroo"].values()),
    "Just Eat": set(TAG_MAP["Just Eat"].values()) | set(CEREAL_TAGS.values()) | set(NUT_TAGS.values()),
    "Uber Eats": set(TAG_MAP["Uber Eats"].values()),
}


def tag_option_is_selected(tag: str, platform: str, labels: list[str]) -> bool:
    """Use exact case-sensitive tag matching; Just Eat/Uber variants can differ only by case."""
    return any(
        _strip_platform_suffix(label) == tag
        and (
            label.strip() == tag
            or label.strip() == f"{tag} ({PLATFORM_SUFFIX[platform]})"
        )
        for label in labels
    )



def item_name_matches_live_title(expected_name: str, live_title: str) -> bool:
    """Accept an exact Atlas title or a trailing parenthetical platform display suffix.

    Example: the LKN source name 'Twisted Truffle Cheeseburger' may appear in
    Atlas as 'Twisted Truffle Cheeseburger (Our Favourite ?)'. The expected
    name must be the complete title stem; arbitrary prefix or fuzzy matches
    are not accepted.
    """
    expected = " ".join(str(expected_name or "").split()).casefold()
    actual = " ".join(str(live_title or "").split()).casefold()
    if not expected or not actual:
        return False
    if actual == expected:
        return True
    return (
        actual.startswith(expected + " (")
        and actual.endswith(")")
        and len(actual) > len(expected) + 3
    )


def calculate_missing_tags(
    required_tags: dict[str, list[str]], selected_labels: list[str]
) -> list[tuple[str, str, str]]:
    """Compatibility helper returning only additions."""
    current = {_strip_platform_suffix(label) for label in selected_labels}
    return [
        option
        for option in build_tag_options(required_tags)
        if option[0] not in current
    ]


def calculate_tag_diff(
    required_tags: dict[str, list[str]], selected_labels: list[str]
) -> dict[str, list]:
    """Return ADD / REMOVE / KEEP / PRESERVE for the selected aggregator scope.

    Only known allergen tags belonging exclusively to selected aggregators may be
    removed. Tags belonging to unselected aggregators, ambiguous unsuffixed tags,
    and all unrelated Atlas tags are preserved.
    """
    required_options = build_tag_options(required_tags)
    required_names = {tag for tag, _platform, _label in required_options}
    selected_platforms = {
        platform for platform in required_tags
        if platform in ALLERGEN_TAGS_BY_PLATFORM
    }
    selected_known_tags = set().union(*(
        ALLERGEN_TAGS_BY_PLATFORM[platform] for platform in selected_platforms
    )) if selected_platforms else set()
    unselected_known_tags = set().union(*(
        tags for platform, tags in ALLERGEN_TAGS_BY_PLATFORM.items()
        if platform not in selected_platforms
    )) if selected_platforms else set(KNOWN_ALLERGEN_TAGS)

    current_names = [_strip_platform_suffix(label) for label in selected_labels]
    add = [
        option for option in required_options
        if option[0] not in current_names
    ]
    remove = []
    keep = []
    preserve = []
    seen_required: set[str] = set()

    for original_label, name in zip(selected_labels, current_names):
        if name not in KNOWN_ALLERGEN_TAGS:
            preserve.append(name)
            continue

        label_lower = str(original_label or "").strip().casefold()
        explicit_platform = next(
            (
                platform
                for platform, suffix in PLATFORM_SUFFIX.items()
                if label_lower.endswith(f" ({suffix})")
            ),
            None,
        )

        if explicit_platform is not None:
            if explicit_platform not in selected_platforms:
                preserve.append(name)
                continue
            if name not in selected_known_tags:
                preserve.append(name)
                continue
        else:
            matching_platforms = {
                platform
                for platform, tags in ALLERGEN_TAGS_BY_PLATFORM.items()
                if name in tags
            }
            if not (matching_platforms & selected_platforms):
                preserve.append(name)
                continue
            # If an unsuffixed tag could belong to both selected and unselected
            # aggregators, fail safe and preserve it rather than remove it.
            if matching_platforms - selected_platforms:
                preserve.append(name)
                continue

        if name in required_names:
            if name in seen_required:
                remove.append(name)
            else:
                keep.append(name)
                seen_required.add(name)
        else:
            remove.append(name)

    return {
        "add": add,
        "remove": remove,
        "keep": keep,
        "preserve": preserve,
    }


SESSION_BACKUP_INTERVAL = 300


_CHROMIUM_LOCK = threading.Lock()


def chromium_installed(executable: str) -> bool:
    """Check that Chromium and the separate headless build have both finished installing."""
    path = Path(executable)
    folder = next((parent for parent in path.parents if re.fullmatch(r"chromium-\d+", parent.name)), None)
    if folder is None:
        return path.is_file()
    headless = folder.with_name(folder.name.replace("chromium-", "chromium_headless_shell-"))
    return all((part / "INSTALLATION_COMPLETE").is_file() for part in (folder, headless))


def install_chromium(executable: str, force: bool = False) -> str:
    """Install Chromium once at a time; a second caller waits for the first download."""
    with _CHROMIUM_LOCK:
        if not force and chromium_installed(executable):
            return ""
        result = subprocess.run(
            [sys.executable, "-m", "playwright", "install", "chromium"],
            capture_output=True, text=True, timeout=300, check=False,
        )
        if result.returncode == 0:
            return ""
        return (result.stderr or result.stdout or "Chromium installation failed")[-1200:]


def prepare_chromium() -> None:
    """Download Chromium in the background so the first connection need not wait for it."""
    def install() -> None:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                executable = playwright.chromium.executable_path
            install_chromium(executable)
        except Exception:
            # Connecting installs it again and reports any problem.
            pass

    threading.Thread(target=install, name="lkn-chromium-setup", daemon=True).start()


COUNTRY_PICKER_SELECTOR = "button[role='combobox']:visible"


def international_number(value: str) -> str:
    """Return +digits for a mobile number typed with its country code, otherwise nothing."""
    compact = re.sub(r"[\s().-]", "", str(value or ""))
    compact = re.sub(r"^00", "+", compact)
    return compact if re.fullmatch(r"\+\d{8,15}", compact) else ""


def match_country_code(number: str, labels: list[str]) -> tuple[int, str] | None:
    """Find the listed country whose code is the longest match for +number."""
    best: tuple[int, str] | None = None
    for index, label in enumerate(labels):
        found = re.search(r"\+\d+", str(label or ""))
        code = found.group(0) if found else ""
        if code and number.startswith(code) and (best is None or len(code) > len(best[1])):
            best = (index, code)
    return best


class _UrbanPiperBrowserSession:
    """Visible persistent browser session for UrbanPiper Atlas."""

    def __init__(
        self,
        profile_dir: str | Path,
        slow_mo_ms: int = 350,
        timeout_ms: int = 12000,
        hosted: bool = False,
    ):
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.slow_mo_ms = slow_mo_ms
        self.timeout_ms = timeout_ms
        self.hosted = bool(hosted)
        # Streamlit Cloud has no desktop display. Its browser is controlled via
        # screenshots and Playwright input actions rendered in the Publish page.
        self.headless = True if self.hosted else urbanpiper_headless_enabled(self.profile_dir)
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._context_mode = "persistent-profile"
        self.storage_state_path = storage_state_backup_path(self.profile_dir)
        self.page: Any = None
        self._tracked_pages: list[Any] = []
        self.items_url: str | None = None
        self.current_plu: str | None = None
        self.current_item_name: str | None = None
        self._button_labels: dict[str, str] = {}
        self._detected_step: tuple | None = None
        self._reviewed_tags: list[str] | None = None
        self._last_backup = float("-inf")
        self.current_item_type = "Product"

    @property
    def connected(self) -> bool:
        if self._context is not None:
            self._sync_active_page()
        try:
            return self.page is not None and not self.page.is_closed()
        except Exception:
            return False

    def _sync_active_page(self) -> None:
        """Follow new SSO/MFA tabs in both local and hosted browser sessions."""
        if self._context is None:
            return
        try:
            pages = list(self._context.pages)
        except Exception:
            return
        selected = select_active_browser_page(
            pages,
            self.page,
            self._tracked_pages,
            hosted=self.hosted,
        )
        if selected is not None:
            self.page = selected
        self._tracked_pages = [
            page for page in pages
            if not page.is_closed()
        ]

    def open(self, visible: bool | None = None) -> str:
        if self.hosted:
            self.headless = True
        elif visible is not None:
            self.headless = not visible
        if self.connected:
            return self.page.url
        try:
            from playwright.sync_api import sync_playwright
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(self.profile_dir, 0o700)
            except OSError:
                pass
            self._playwright = sync_playwright().start()

            # Streamlit Community Cloud installs the Python package from
            # requirements.txt, but not the Chromium binary itself. Install it
            # lazily on the hosted server the first time publishing is opened.
            executable = self._playwright.chromium.executable_path
            problem = install_chromium(executable)
            if problem and not Path(executable).is_file():
                raise UrbanPiperConnectionError(
                    "The hosted Playwright browser could not install Chromium: " + problem
                )

            browser_args = ["--disable-dev-shm-usage"]
            if self.hosted or sys.platform.startswith("linux"):
                browser_args.append("--no-sandbox")
            else:
                browser_args.append("--start-maximized")

            try:
                context_options = {
                    "user_data_dir": str(self.profile_dir),
                    "headless": self.headless,
                    "slow_mo": 0 if self.hosted else self.slow_mo_ms,
                    "args": browser_args,
                }
                if self.hosted:
                    context_options["viewport"] = {"width": 1200, "height": 800}
                else:
                    context_options["no_viewport"] = not self.headless
                try:
                    self._context = self._playwright.chromium.launch_persistent_context(**context_options)
                except Exception as exc:
                    if "Executable doesn't exist" not in str(exc):
                        raise
                    problem = install_chromium(executable, force=True)
                    if problem:
                        raise UrbanPiperConnectionError(
                            "The browser download did not finish. Wait a minute, then connect again. " + problem
                        ) from exc
                    self._context = self._playwright.chromium.launch_persistent_context(**context_options)
                self._context_mode = "hosted-persistent-profile" if self.hosted else "persistent-profile"
            except Exception as primary_exc:
                # Recovery path: start a clean browser context using the last
                # successful encrypted-at-rest local storage-state snapshot.
                # This file contains authentication material and is never stored
                # in GitHub or copied into the application source tree.
                if not self.storage_state_path.is_file():
                    raise primary_exc
                self._browser = self._playwright.chromium.launch(
                    headless=self.headless,
                    slow_mo=self.slow_mo_ms,
                    args=(["--disable-dev-shm-usage"] if self.headless else
                          ["--start-maximized", "--disable-dev-shm-usage"]),
                )
                try:
                    self._context = self._browser.new_context(
                        storage_state=str(self.storage_state_path),
                        viewport={"width": 1600, "height": 1000},
                    )
                    self._context_mode = "storage-state-recovery"
                except Exception:
                    self._browser.close()
                    self._browser = None
                    raise

            self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._tracked_pages = list(self._context.pages)
            self.page.set_default_timeout(self.timeout_ms)
            if self.hosted and self.storage_state_path.is_file() and self._resume_saved_session():
                return self.page.url
            self.page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=90000)
            if self.hosted:
                self._wait_for_visible_controls()
            return self.page.url
        except Exception as exc:
            self.close()
            raise UrbanPiperConnectionError(
                "Could not open UrbanPiper using the saved profile or its local session backup. "
                f"A fresh sign-in may be required. No item was changed. Cause: {str(exc)[:600]}"
            ) from exc

    def _resume_saved_session(self) -> bool:
        """Go straight to Items when the saved sign-in still opens the LKN workspace."""
        try:
            self.page.goto(ATLAS_ITEMS_URL, wait_until="domcontentloaded", timeout=30000)
            if not self._wait_for_search(8000):
                return False
            for _ in range(10):
                if self.page_status().get("lkn_atlas_workspace_open") and is_atlas_items_url(self.page.url):
                    return True
                self.page.wait_for_timeout(300)
        except Exception:
            pass
        self.items_url = None
        return False

    def _wait_for_visible_controls(self, timeout_ms: int = 15000) -> None:
        """Wait for the client-rendered page to show its first usable control."""
        try:
            self.page.locator("input:visible, button:visible, a:visible").first.wait_for(
                state="visible", timeout=timeout_ms
            )
        except Exception:
            pass

    def _login_step(self) -> tuple:
        """Identify the current sign-in step without reading any field value."""
        fields = self.page.locator(LOGIN_FIELD_SELECTOR).evaluate_all(
            "els => els.map(el => [el.name, el.id, el.type].join('|'))"
        )
        return self.page.url, tuple(fields)

    def _wait_for_login_step_change(self, previous: tuple, timeout_ms: int = 12000) -> bool:
        """Wait until UrbanPiper has moved past the submitted step."""
        deadline = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(250)
            self._sync_active_page()
            try:
                if self._login_step() != previous:
                    self._wait_for_visible_controls()
                    return True
            except Exception:
                # The document is being replaced by a navigation.
                continue
        return False

    @staticmethod
    def _button_label(element: Any) -> str:
        label = (
            element.get_attribute("aria-label")
            or element.inner_text()
            or element.get_attribute("value")
            or element.get_attribute("title")
            or ""
        )
        return " ".join(str(label).split())

    def remote_screenshot(self) -> bytes:
        """Return the current hosted browser viewport for the protected Publish UI."""
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        return self.page.screenshot(type="png", full_page=False)

    def remote_form_controls(self) -> dict[str, list[dict[str, Any]]]:
        """Return active visible sign-in fields; collapse exact duplicate password controls."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Form controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")

        fields: list[dict[str, Any]] = []
        buttons: list[dict[str, Any]] = []
        options: list[dict[str, Any]] = []
        self._button_labels = {}
        self._detected_step = self._login_step()
        for frame_index, frame in enumerate(self.page.frames):
            try:
                inputs = frame.locator("input:visible, textarea:visible")
                for field_index in range(inputs.count()):
                    element = inputs.nth(field_index)
                    attrs = element.evaluate(
                        """el => {
                            const form = el.form;
                            const labels = Array.from(el.labels || [])
                                .map(label => (label.innerText || '').trim()).filter(Boolean);
                            const formIndex = form ? Array.from(document.forms).indexOf(form) : -1;
                            return {
                                tag: (el.tagName || '').toLowerCase(),
                                type: (el.getAttribute('type') || 'text').toLowerCase(),
                                placeholder: el.getAttribute('placeholder') || '',
                                aria: el.getAttribute('aria-label') || '',
                                name: el.getAttribute('name') || '',
                                id: el.getAttribute('id') || '',
                                labels,
                                required: Boolean(el.required || el.getAttribute('aria-required') === 'true'),
                                autocomplete: el.getAttribute('autocomplete') || '',
                                disabled: Boolean(el.disabled),
                                readonly: Boolean(el.readOnly),
                                form_key: form ? (form.id ? 'id:' + form.id : 'index:' + formIndex) : ''
                            };
                        }"""
                    )
                    field_type = attrs.get("type") or "text"
                    if (
                        field_type in {"hidden", "submit", "button", "checkbox", "radio", "file"}
                        or attrs.get("disabled")
                        or attrs.get("readonly")
                    ):
                        continue
                    label = (
                        attrs.get("aria")
                        or (attrs.get("labels") or [""])[0]
                        or attrs.get("placeholder")
                        or attrs.get("name")
                        or attrs.get("id")
                        or f"Input {field_index + 1}"
                    )
                    label_text = " ".join(str(label).replace("_", " ").replace("-", " ").split())
                    label_lower = label_text.casefold()
                    autocomplete = str(attrs.get("autocomplete") or "").casefold()
                    name = str(attrs.get("name") or "").casefold()
                    placeholder = str(attrs.get("placeholder") or "").casefold()
                    aria = str(attrs.get("aria") or "").casefold()
                    if field_type == "password" or any(token in label_lower for token in ("password", "passcode", "secret")):
                        label_text = "Password"
                    elif name == "email_mobile" or (
                        "email" in label_lower and any(token in label_lower for token in ("phone", "mobile"))
                    ) or ("@" in placeholder and "999" in placeholder):
                        label_text = "Email or mobile number (with country code, for example +91)"
                    elif field_type == "email" or autocomplete == "email" or "email" in label_lower:
                        label_text = "Email address"
                    elif any(token in label_lower for token in ("otp", "one time", "verification code", "authenticator")):
                        label_text = "Verification code"
                    elif any(token in label_lower for token in ("phone", "mobile")):
                        label_text = "Phone number"

                    # Group only equivalent password inputs from the same HTML form.
                    # Distinct named/autocomplete fields (e.g. current + new password)
                    # keep separate prompts. Never combine across frames or forms.
                    duplicate_key = ""
                    form_key = str(attrs.get("form_key") or "")
                    if field_type == "password" and form_key:
                        semantic_identity = (
                            name or f"{placeholder}|{aria}|{label_lower}"
                        )
                        duplicate_key = "|".join((
                            str(frame_index),
                            form_key,
                            field_type,
                            semantic_identity,
                            autocomplete,
                        ))

                    fields.append({
                        "key": f"{frame_index}:{field_index}",
                        "label": label_text[:100],
                        "type": field_type[:30],
                        "placeholder": str(attrs.get("placeholder") or "")[:100],
                        "required": bool(attrs.get("required", True)),
                        "duplicate_key": duplicate_key,
                    })

                controls = frame.locator(
                    "button:visible, [role='button']:visible, input[type='submit']:visible, input[type='button']:visible"
                )
                for button_index in range(controls.count()):
                    element = controls.nth(button_index)
                    label = self._button_label(element)
                    if not label or is_logout_action_label(label):
                        continue
                    key = f"{frame_index}:{button_index}"
                    self._button_labels[key] = label
                    buttons.append({"key": key, "label": label[:100]})

                for text in frame.locator(LOGIN_OPTION_SELECTOR).all_inner_texts():
                    label = " ".join(text.split())
                    if label:
                        options.append({"label": label[:100]})
            except Exception:
                continue

        return {
            "fields": collapse_duplicate_password_fields(fields)[:20],
            "buttons": buttons[:20],
            "options": options[:5],
        }

    def remote_refresh_page(self) -> dict[str, Any]:
        """Reload the actual hosted UrbanPiper page, not just the Streamlit UI."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Refresh is available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        try:
            self.page.reload(wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(1500)
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "UrbanPiper did not finish reloading. The hosted browser session is still open; retry or disconnect."
            ) from exc
        return self.page_status()

    def remote_fill_form_field(self, field_key: str, value: str) -> dict[str, Any]:
        """Fill one detected login field; the field value is never read back."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Form controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        value = str(value or "")
        if not value or len(value) > 1000:
            raise UrbanPiperConnectionError("Enter a value between 1 and 1000 characters.")
        try:
            frame_index, field_index = (int(part) for part in str(field_key).split(":", 1))
            frames = self.page.frames
            frame = frames[frame_index]
            locator = frame.locator("input:visible, textarea:visible").nth(field_index)
            field_type = (locator.get_attribute("type") or "text").casefold()
            if field_type in {"hidden", "submit", "button", "checkbox", "radio", "file"}:
                raise UrbanPiperConnectionError("That control is not an editable login field.")
            locator.fill(value, timeout=self.timeout_ms)
            self.page.wait_for_timeout(250)
            number = international_number(value)
            if number:
                self._split_country_code(frame, locator, number)
        except UrbanPiperConnectionError:
            raise
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "The selected login field is no longer available. Refresh the hosted browser controls and try again."
            ) from exc
        return self.page_status()

    def _split_country_code(self, frame: Any, field: Any, number: str) -> None:
        """Choose the number's country and leave only its local digits in the field.

        UrbanPiper preselects a country from the server's location and rejects a
        number that still contains its country code.
        """
        picker = frame.locator(COUNTRY_PICKER_SELECTOR)
        if picker.count() != 1:
            return
        picker.click(timeout=self.timeout_ms)
        options = frame.locator("[role='option']")
        options.first.wait_for(state="visible", timeout=5000)
        chosen = match_country_code(number, options.all_text_contents())
        if chosen is None:
            self.page.keyboard.press("Escape")
            raise UrbanPiperConnectionError(
                "UrbanPiper does not list the country code of that mobile number. Sign in with your email instead."
            )
        index, code = chosen
        options.nth(index).click(timeout=self.timeout_ms)
        self.page.wait_for_timeout(250)
        field.fill(number[len(code):], timeout=self.timeout_ms)
        self.page.wait_for_timeout(250)

    def remote_submit_active_form(self, field_keys: list[str]) -> dict[str, Any]:
        """Submit the actual UrbanPiper login form associated with a detected visible field.

        Prefer one uniquely labelled authentication action. Otherwise use the
        browser's native form.requestSubmit(), preserving HTML validation and
        framework submit handlers. Never use screen coordinates or keyboard focus.
        """
        if not self.hosted:
            raise UrbanPiperConnectionError("Form submission is available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        if not field_keys:
            raise UrbanPiperConnectionError("No detected sign-in field is available to submit.")
        host = (urlsplit(self.page.url).hostname or "").casefold()
        if "urbanpiper" not in host:
            raise UrbanPiperConnectionError(
                "The current page is not an UrbanPiper authentication page. No form was submitted."
            )

        previous = self._login_step()
        if self._detected_step is not None and previous != self._detected_step:
            # Verification codes can submit themselves once the last digit is filled.
            self._wait_for_visible_controls()
            return {**self.page_status(), "advanced": True}

        last_problem = "The sign-in field is no longer available."
        for field_key in reversed(field_keys):
            try:
                frame_index, field_index = (int(part) for part in str(field_key).split(":", 1))
                frame = self.page.frames[frame_index]
                field = frame.locator("input:visible, textarea:visible").nth(field_index)
                result = field.evaluate(
                    r"""field => {
                        const form = field.form;
                        if (!form) return {ok:false, reason:'no-form'};
                        const isVisible = el => {
                            const style = window.getComputedStyle(el);
                            const rect = el.getBoundingClientRect();
                            return style.display !== 'none' &&
                                style.visibility !== 'hidden' &&
                                rect.width > 0 && rect.height > 0;
                        };
                        const label = el => (
                            el.getAttribute('aria-label') ||
                            el.innerText ||
                            el.value ||
                            el.getAttribute('title') ||
                            ''
                        ).replace(/\s+/g, ' ').trim().toLowerCase();
                        const controls = Array.from(form.querySelectorAll(
                            'button, input[type="submit"], input[type="button"], [role="button"]'
                        )).filter(el => isVisible(el) && !el.disabled);
                        const safe = controls.filter(el => {
                            const name = label(el);
                            return /^(continue|next|sign in|signin|log in|login|verify|submit|confirm|authenticate)\b/i.test(name)
                                && !/logout|log out|sign out|cancel|back|delete/i.test(name);
                        });
                        // "Login" wins over "Login with OTP".
                        const exact = safe.filter(el =>
                            /^(continue|next|sign in|signin|log in|login|verify|submit|confirm|authenticate)$/i.test(label(el))
                        );
                        const chosen = exact.length === 1 ? exact : safe;
                        if (chosen.length === 1) {
                            chosen[0].click();
                            return {ok:true, method:'labelled-submit'};
                        }
                        if (safe.length > 1) {
                            return {ok:false, reason:'ambiguous-submit'};
                        }
                        const submitters = controls.filter(el =>
                            el.matches('button[type="submit"], input[type="submit"]')
                        );
                        if (submitters.length === 1) {
                            submitters[0].click();
                            return {ok:true, method:'native-submit-control'};
                        }
                        if (submitters.length > 1) {
                            return {ok:false, reason:'ambiguous-submitters'};
                        }
                        if (typeof form.requestSubmit === 'function') {
                            form.requestSubmit();
                            return {ok:true, method:'requestSubmit'};
                        }
                        return {ok:false, reason:'no-submit-method'};
                    }"""
                )
                if result and result.get("ok"):
                    advanced = self._wait_for_login_step_change(previous)
                    return {**self.page_status(), "advanced": advanced}
                last_problem = str((result or {}).get("reason") or last_problem)
            except Exception as exc:
                last_problem = str(exc)

        explanations = {
            "no-form": "The detected sign-in field is not attached to a submit form.",
            "ambiguous-submit": "More than one possible sign-in action was found; no action was taken.",
            "ambiguous-submitters": "The sign-in form contains multiple submit controls; no action was taken.",
            "no-submit-method": "The detected form does not expose a safe submit action.",
        }
        raise UrbanPiperConnectionError(
            explanations.get(last_problem, "Could not safely submit the detected UrbanPiper sign-in form.")
        )

    def _click_and_advance(self, locator: Any) -> dict[str, Any]:
        previous = self._login_step()
        locator.click(timeout=self.timeout_ms)
        advanced = self._wait_for_login_step_change(previous)
        return {**self.page_status(), "advanced": advanced}

    def remote_open_login_option(self, label: str) -> dict[str, Any]:
        """Switch sign-in method, for example to Prime credentials."""
        if not self.hosted or not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        try:
            links = self.page.locator(LOGIN_OPTION_SELECTOR)
            matches = [
                index for index, text in enumerate(links.all_inner_texts())
                if " ".join(text.split())[:100] == label
            ]
            if len(matches) != 1:
                raise UrbanPiperConnectionError("That sign-in option is no longer available.")
            return self._click_and_advance(links.nth(matches[0]))
        except UrbanPiperConnectionError:
            raise
        except Exception as exc:
            raise UrbanPiperConnectionError("Could not switch the sign-in method. Refresh and try again.") from exc

    def remote_click_form_button(self, button_key: str) -> dict[str, Any]:
        """Click one detected visible form button after rechecking its label."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Form controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        try:
            if self._detected_step is not None and self._login_step() != self._detected_step:
                # Verification codes can submit themselves once the last digit is filled.
                self._wait_for_visible_controls()
                return {**self.page_status(), "advanced": True}
            frame_index, button_index = (int(part) for part in str(button_key).split(":", 1))
            frame = self.page.frames[frame_index]
            controls = frame.locator(LOGIN_BUTTON_SELECTOR)
            # Filling a field can reveal extra buttons (UrbanPiper adds a country-code
            # picker for mobile numbers), so find the button by label, not position.
            expected = self._button_labels.get(str(button_key))
            matches = [
                index for index in range(controls.count())
                if self._button_label(controls.nth(index)) == expected
            ]
            if expected is None or not matches:
                raise UrbanPiperConnectionError("The selected login button is no longer available.")
            if len(matches) > 1 and button_index not in matches:
                raise UrbanPiperConnectionError("The selected login button is no longer unique.")
            locator = controls.nth(button_index if button_index in matches else matches[0])
            return self._click_and_advance(locator)
        except UrbanPiperConnectionError:
            raise
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "The selected login button is no longer available. Refresh the hosted browser controls and try again."
            ) from exc

    def remote_click(self, x: int, y: int) -> dict[str, Any]:
        """Click within the fixed 1200x800 hosted browser viewport."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Remote screen controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        width, height = 1200, 800
        x, y = int(x), int(y)
        if not (0 <= x < width and 0 <= y < height):
            raise UrbanPiperConnectionError("Click position is outside the hosted browser viewport.")
        self.page.mouse.click(x, y)
        self.page.wait_for_timeout(500)
        return self.page_status()

    def remote_type_text(self, value: str) -> dict[str, Any]:
        """Type masked user-supplied text into the currently focused browser field."""
        if not self.hosted:
            raise UrbanPiperConnectionError("Remote screen controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        value = str(value or "")
        if not value or len(value) > 1000:
            raise UrbanPiperConnectionError("Enter between 1 and 1000 characters.")
        self.page.keyboard.insert_text(value)
        self.page.wait_for_timeout(350)
        return self.page_status()

    def remote_press_key(self, key: str) -> dict[str, Any]:
        """Press a small allow-list of keys in the hosted browser."""
        allowed = {"Enter", "Tab", "Escape", "Backspace", "ArrowDown", "ArrowUp", "Space"}
        if not self.hosted:
            raise UrbanPiperConnectionError("Remote screen controls are available only for hosted sessions.")
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")
        if key not in allowed:
            raise UrbanPiperConnectionError("That browser key is not enabled.")
        self.page.keyboard.press(key)
        self.page.wait_for_timeout(500)
        return self.page_status()

    def _backup_storage_state(self) -> bool:
        """Refresh the local auth-state backup after Atlas Items is confirmed."""
        if self._context is None:
            return False
        try:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            # Browser profiles and storage-state snapshots contain session cookies.
            # Restrict local filesystem access to the current user on POSIX hosts.
            try:
                os.chmod(self.profile_dir, 0o700)
            except OSError:
                pass
            try:
                self._context.storage_state(
                    path=str(self.storage_state_path),
                    indexed_db=True,
                )
            except TypeError:
                # Compatibility with Playwright versions without indexed_db support.
                self._context.storage_state(path=str(self.storage_state_path))
            try:
                os.chmod(self.storage_state_path, 0o600)
            except OSError:
                # Do not report a successful protected backup when permissions failed.
                return False
            return True
        except Exception:
            return False

    def close(self) -> None:
        try:
            if self._context is not None:
                self._context.close()
        finally:
            self._context = None
            self.page = None
            self._tracked_pages = []
            if self._browser is not None:
                try:
                    self._browser.close()
                finally:
                    self._browser = None
            if self._playwright is not None:
                self._playwright.stop()
                self._playwright = None

    def _switch_to_background(self, items_url: str) -> bool:
        """Close the first-login window and reopen the same Atlas tab headlessly."""
        if self.headless or self._playwright is None or self._context is None:
            return False
        if not self._backup_storage_state():
            return False

        try:
            self._context.close()
            self._context = None
            self.page = None
            self.headless = True
            self._context = self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir),
                headless=True,
                slow_mo=0,
                args=["--disable-dev-shm-usage"],
            )
            self._context_mode = "persistent-profile-background"
            self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
            self._tracked_pages = list(self._context.pages)
            self.page.set_default_timeout(self.timeout_ms)
            self.page.goto(items_url, wait_until="domcontentloaded", timeout=90000)
            self.page.wait_for_timeout(900)
            self.items_url = items_url
            return self._list_search_box() is not None
        except Exception:
            # Fall back to a visible window if this Mac cannot start background Chromium.
            try:
                if self._context is not None:
                    self._context.close()
            except Exception:
                pass
            self._context = None
            self.page = None
            self._tracked_pages = []
            self.headless = False
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    user_data_dir=str(self.profile_dir),
                    headless=False,
                    slow_mo=self.slow_mo_ms,
                    no_viewport=True,
                    args=["--start-maximized", "--disable-dev-shm-usage"],
                )
                self._context_mode = "persistent-profile-visible-fallback"
                self.page = self._context.pages[0] if self._context.pages else self._context.new_page()
                self._tracked_pages = list(self._context.pages)
                self.page.set_default_timeout(self.timeout_ms)
                self.page.goto(items_url, wait_until="domcontentloaded", timeout=90000)
                self.items_url = items_url
            except Exception as fallback_exc:
                raise UrbanPiperConnectionError(
                    "The first-login browser closed, but the background Atlas session could not start. "
                    "Reconnect in visible mode and sign in again."
                ) from fallback_exc
            return self.page is not None and self._list_search_box() is not None

    @staticmethod
    def _frame_is_shown(frame: Any) -> bool:
        element = frame.frame_element()
        box = element.bounding_box()
        return bool(
            element.is_visible() and box and box["width"] > 1 and box["height"] > 1
            and box["x"] + box["width"] > 0 and box["y"] + box["height"] > 0
        )

    def page_status(self) -> dict[str, Any]:
        self._sync_active_page()
        if not self.connected:
            return {
                "connected": False,
                "items_page_ready": False,
                "authenticated": False,
                "businesses_loading": False,
                "business_selector_visible": False,
                "atlas_workspace_open": False,
                "lkn_atlas_workspace_open": False,
                "atlas_launch_pending": False,
                "url": "",
                "title": "",
            }

        current_url = self.page.url if self.page is not None else ""
        current_title = self.page.title() if self.page is not None else ""
        # The exact Atlas /items route is authoritative. The Ordermark business
        # switcher can expose a Search field too, but it never uses this route.
        # Search-field uniqueness is checked separately immediately before a query.
        on_items_list = is_atlas_items_url(current_url)
        # An item this session opened is still part of the Items workspace.
        ready = on_items_list or is_atlas_modifiers_url(current_url) or bool(self.current_plu and is_atlas_item_editor_url(current_url))

        body_text_parts = []
        try:
            body_text_parts.append(self.page.locator("body").inner_text(timeout=2500))
        except Exception:
            pass
        # CAPTCHA providers frequently render their instructions inside a
        # cross-origin frame. Read visible text only; never interact with it.
        for frame in ([] if ready else self.page.frames[1:]):
                try:
                    # A challenge frame waits off-screen until it is really needed.
                    if not self._frame_is_shown(frame):
                        continue
                    body_text_parts.append(frame.locator("body").inner_text(timeout=700))
                except Exception:
                    continue
        body_text = " ".join(part for part in body_text_parts if part)
        body_lower = body_text.casefold()
        human_verification_required = is_human_verification_text(body_text)

        logout_visible = False
        try:
            logout = self.page.get_by_text("Logout", exact=True)
            logout_visible = any(logout.nth(i).is_visible() for i in range(min(logout.count(), 3)))
        except Exception:
            pass
        if not logout_visible:
            try:
                logout = self.page.get_by_text("Log out", exact=True)
                logout_visible = any(logout.nth(i).is_visible() for i in range(min(logout.count(), 3)))
            except Exception:
                pass

        businesses_loading = "loading your businesses" in body_lower
        business_selector_visible = is_business_selector_screen(body_text)
        atlas_workspace_open = is_atlas_workspace_page(current_url, body_text)
        lkn_atlas_workspace_open = is_lkn_atlas_workspace_page(current_url, body_text)
        atlas_launch_pending = is_atlas_launch_pending(current_url, body_text)
        # Atlas and the business selector are only shown after sign-in, and both can
        # keep Logout inside a closed account menu.
        authenticated = bool(logout_visible or business_selector_visible or atlas_workspace_open)

        backup_created = False
        if on_items_list:
            self.items_url = current_url
            if time.monotonic() - self._last_backup > SESSION_BACKUP_INTERVAL or not self.headless:
                backup_created = self._backup_storage_state()
                if backup_created:
                    self._last_backup = time.monotonic()
            if backup_created and not self.headless:
                ready = self._switch_to_background(self.items_url)

        return {
            "connected": True,
            "items_page_ready": ready,
            "authenticated": authenticated,
            "businesses_loading": businesses_loading,
            "business_selector_visible": business_selector_visible,
            "atlas_workspace_open": atlas_workspace_open,
            "lkn_atlas_workspace_open": lkn_atlas_workspace_open,
            "atlas_launch_pending": atlas_launch_pending,
            "human_verification_required": human_verification_required,
            "url": redact_sensitive_url(current_url),
            "title": current_title,
            "browser_mode": "background" if self.headless else "visible",
            "context_mode": self._context_mode,
            "headless": self.headless,
            "session_backup_saved": backup_created,
        }

    def open_items_page(self) -> dict[str, Any]:
        """Reopen the last-used Atlas Items page from this profile's browser history."""
        if not self.connected:
            raise UrbanPiperConnectionError("UrbanPiper browser session is not open.")
        items_url = (
            self.items_url
            if is_atlas_items_url(self.items_url or "")
            else recent_atlas_items_url(self.profile_dir)
        )
        if not items_url:
            raise UrbanPiperConnectionError(
                "No previous UrbanPiper Atlas Items page was found in this browser profile. "
                "Open Atlas > Menu > Items once in this profile, then reconnect. "
                "No item was changed."
            )
        try:
            self.page.goto(items_url, wait_until="domcontentloaded", timeout=90000)
            self._wait_for_search(8000)
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "Could not reopen the last-used Atlas Items page. Check the UrbanPiper session "
                "and sign in if prompted. No item was changed."
            ) from exc

        status = self.page_status()
        if is_atlas_items_url(self.page.url):
            self.items_url = self.page.url
        return {**status, "items_url_found": redact_sensitive_url(items_url)}

    def _wait_for_atlas_workspace(self, timeout_seconds: float = 45.0) -> dict[str, Any]:
        """Wait for the Atlas app selected from the business hub to finish SSO launch."""
        deadline = time.monotonic() + max(5.0, float(timeout_seconds))
        last_status: dict[str, Any] = {}
        while time.monotonic() < deadline:
            self._sync_active_page()
            if not self.connected:
                raise UrbanPiperConnectionError(
                    "The UrbanPiper browser closed while Atlas was opening. Reconnect and sign in again."
                )
            last_status = self.page_status()
            if last_status.get("items_page_ready") or last_status.get("atlas_workspace_open"):
                return last_status
            if last_status.get("human_verification_required"):
                return last_status
            # The app tile click can leave the browser on auth-service with
            # 'Authenticating...' while SSO provisions the Atlas workspace.
            # Keep waiting on the same session instead of trying the next menu.
            try:
                self.page.wait_for_timeout(300)
            except Exception:
                time.sleep(0.3)

        current_url = self.page.url if self.connected else "browser disconnected"
        current_title = self.page.title() if self.connected else ""
        raise UrbanPiperConnectionError(
            "Lean Kitchen Network and Atlas were selected, but UrbanPiper did not finish "
            "opening the Atlas workspace within 45 seconds. The browser is still on the "
            "authentication hand-off; do not select Atlas again. Wait for the page to finish "
            "loading, then press Continue to Atlas once more. "
            f"Current page: {current_title or 'Untitled'} ({redact_sensitive_url(current_url)}). "
            "No product was opened or changed."
        )

    def _atlas_tile_visible(self) -> bool:
        try:
            tiles = self.page.get_by_text("Atlas", exact=True)
            return any(tiles.nth(index).is_visible() for index in range(min(tiles.count(), 5)))
        except Exception:
            return False

    def _wait_for_atlas_tile(self, timeout_seconds: float = 10.0) -> None:
        """After choosing the business, continue once its Atlas app is offered or opened."""
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(200)
            self._sync_active_page()
            if self._atlas_tile_visible() or is_atlas_items_url(self.page.url):
                # Let the tile finish attaching its click handler.
                self.page.wait_for_timeout(300)
                return

    def _open_verified_items_route(self, navigation_steps: list[str]) -> dict[str, Any]:
        """Open the Items route directly once the LKN Atlas workspace is confirmed."""
        try:
            self.page.goto(ATLAS_ITEMS_URL, wait_until="domcontentloaded", timeout=90000)
            self._wait_for_search()
            self._sync_active_page()
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "Lean Kitchen Network Atlas is open, but the verified Items page could not be loaded. "
                "Check the UrbanPiper session. No product was opened or changed."
            ) from exc

        status = self.page_status()
        if status.get("items_page_ready"):
            self.items_url = self.page.url
            for step in ("Lean Kitchen Network", "Atlas", "Menu", "Items"):
                if step not in navigation_steps:
                    navigation_steps.append(step)
            return {
                **status,
                "navigation_steps": navigation_steps,
                "navigation_method": "verified_direct_items_url",
            }

        current_url = redact_sensitive_url(self.page.url)
        raise UrbanPiperConnectionError(
            "Lean Kitchen Network Atlas was confirmed, but UrbanPiper did not remain on the verified "
            f"Items route after navigation (current page: {current_url}). "
            "No product was opened or changed."
        )

    def continue_to_atlas_items(self) -> dict[str, Any]:
        """Reach Atlas Items through exact visible navigation labels and clickable cards.

        UrbanPiper now presents business/app tiles on its Atlas landing experience.
        Those tiles are sometimes generic divs rather than anchors or buttons, so
        this routine also recognises an exact text label whose nearest ancestor is
        demonstrably interactive (link, button, ARIA control, tabindex, onclick,
        or CSS pointer cursor). It never clicks a text-only/non-interactive match.
        """
        self._sync_active_page()
        if not self.connected:
            raise UrbanPiperConnectionError("Hosted UrbanPiper browser is not connected.")

        status = self.page_status()
        if status.get("items_page_ready"):
            return {**status, "navigation_steps": []}
        if status.get("human_verification_required"):
            raise UrbanPiperConnectionError(
                "UrbanPiper is requesting a manual image/audio security challenge. "
                "Complete it in the hosted browser preview, then select Continue to Atlas. "
                "The app will not attempt to solve or bypass this verification."
            )

        navigation_steps: list[str] = []
        # Recover an Atlas launch already started by an earlier click. This is
        # important after a Streamlit rerun/timeout: don't search for and click
        # the business/app tiles again while auth-service is still authenticating.
        if status.get("atlas_launch_pending"):
            status = self._wait_for_atlas_workspace(timeout_seconds=45.0)
            navigation_steps.extend(["Lean Kitchen Network", "Atlas"])
            if status.get("human_verification_required"):
                raise UrbanPiperConnectionError(
                    "UrbanPiper requires a manual security verification after Atlas was selected. "
                    "Complete it in the hosted browser preview, then resume Atlas navigation."
                )
            if status.get("items_page_ready"):
                if is_atlas_items_url(self.page.url):
                    self.items_url = self.page.url
                return {**status, "navigation_steps": navigation_steps}

        # The LKN Atlas Menu landing page is /sections. Its visible "Items" label
        # does not reliably navigate when clicked, so use the account-verified route
        # only after the selected workspace is positively identified as LKN.
        if status.get("lkn_atlas_workspace_open"):
            return self._open_verified_items_route(navigation_steps)

        if not status.get("authenticated") and not status.get("atlas_workspace_open") and not status.get("business_selector_visible"):
            raise UrbanPiperConnectionError("Complete UrbanPiper sign-in before continuing to Atlas.")
        if status.get("businesses_loading"):
            raise UrbanPiperConnectionError(
                "UrbanPiper is still loading your businesses. Refresh the UrbanPiper page and retry."
            )

        visible_labels: list[str] = []
        page_text_excerpt = ""

        # LKN's Atlas route is explicit: business → app → Menu → Items.
        # Do not treat Catalogue and Menu as interchangeable labels; this
        # account's navigation uses Menu, and broad matching caused false
        # duplicate-control stops.
        sequence = (
            ("Lean Kitchen Network", ("Lean Kitchen Network",)),
            ("Atlas", ("Atlas",)),
            ("Menu", ("Menu",)),
            ("Items", ("Items",)),
        )

        for step_name, accepted_labels in sequence:
            if step_name in navigation_steps:
                continue
            self._sync_active_page()
            status = self.page_status()
            if status.get("items_page_ready"):
                return {**status, "navigation_steps": navigation_steps}
            if status.get("human_verification_required"):
                raise UrbanPiperConnectionError(
                    "Atlas has opened, but UrbanPiper requires manual image/audio verification. "
                    "Complete the challenge in the hosted browser preview, then select Continue to Atlas. "
                    "No automated challenge-solving was attempted."
                )

            parsed_url = urlsplit(self.page.url)
            current_path = parsed_url.path.casefold()
            atlas_workspace_open = bool(status.get("atlas_workspace_open"))
            business_selector_visible = bool(status.get("business_selector_visible"))

            # The Ordermark "Select a business" picker is hosted on
            # atlas.urbanpiper.com/auth-service. Its hostname/title do NOT mean
            # the Atlas workspace is open. Explicitly choose the LKN business,
            # then the Atlas app tile, before following Catalogue/Menu > Items.
            if step_name == "Lean Kitchen Network":
                if atlas_workspace_open and not business_selector_visible:
                    continue
            elif step_name == "Atlas":
                if atlas_workspace_open:
                    continue
            elif step_name in ("Menu", "Items") and not atlas_workspace_open:
                continue

            # /sections is Atlas's default Menu landing view. The Menu
            # navigation is already selected there; do not click Menu again.
            if step_name == "Menu" and (
                "/menu" in current_path or current_path.rstrip("/").endswith("/sections")
            ):
                continue

            candidates: dict[str, tuple[Any, Any, str]] = {}
            candidate_details: dict[str, dict[str, str]] = {}
            for frame in self.page.frames:
                frame_semantic_candidates: dict[str, tuple[Any, Any, str]] = {}
                # Prefer semantic links/buttons when present. The old routine
                # also added their clickable text ancestors, which often
                # double-counted one physical Menu control as two matches.
                controls = frame.locator(
                    "a:visible, button:visible, [role='button']:visible, "
                    "[role='link']:visible, [role='menuitem']:visible, "
                    "[role='tab']:visible, [role='option']:visible"
                )
                for index in range(controls.count()):
                    control = controls.nth(index)
                    try:
                        attrs = control.evaluate(
                            """el => ({
                                text: (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim(),
                                aria: (el.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(),
                                title: (el.getAttribute('title') || '').replace(/\\s+/g, ' ').trim(),
                                disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                                tag: el.tagName,
                                href: el.getAttribute('href') || '',
                                role: el.getAttribute('role') || ''
                            })"""
                        )
                    except Exception:
                        continue

                    labels = [
                        str(attrs.get("text") or "").casefold(),
                        str(attrs.get("aria") or "").casefold(),
                        str(attrs.get("title") or "").casefold(),
                    ]
                    visible_labels.extend(label for label in labels if label)
                    if attrs.get("disabled") or not any(
                        label == accepted_label.casefold()
                        for accepted_label in accepted_labels
                        for label in labels
                    ):
                        continue
                    signature = "|".join((
                        str(attrs.get("tag") or ""),
                        str(attrs.get("role") or ""),
                        str(attrs.get("href") or ""),
                        str(attrs.get("text") or ""),
                        str(attrs.get("aria") or ""),
                    ))
                    frame_semantic_candidates.setdefault(
                        signature,
                        (frame, control, str(attrs.get("text") or step_name)),
                    )
                    candidate_details[signature] = {
                        "tag": str(attrs.get("tag") or ""),
                        "role": str(attrs.get("role") or ""),
                        "href": str(attrs.get("href") or ""),
                        "text": str(attrs.get("text") or step_name),
                    }

                if frame_semantic_candidates:
                    candidates.update(frame_semantic_candidates)
                    continue

                # Only fall back to clickable text ancestors when this frame
                # has no semantic link/button candidate for the exact label.
                # The ancestor must expose a real interaction signal; plain text
                # in a heading or paragraph is deliberately ignored.
                for accepted in accepted_labels:
                    matches = frame.get_by_text(accepted, exact=True)
                    for index in range(matches.count()):
                        target = matches.nth(index)
                        try:
                            if not target.is_visible():
                                continue
                            details = target.evaluate(
                                """el => {
                                    let node = el;
                                    for (let depth = 0; node && depth <= 7; depth++, node = node.parentElement) {
                                        const style = window.getComputedStyle(node);
                                        const role = node.getAttribute('role') || '';
                                        const href = node.getAttribute('href') || '';
                                        const tabIndex = node.tabIndex;
                                        const actionable =
                                            ['A', 'BUTTON'].includes(node.tagName) ||
                                            ['button', 'link', 'menuitem', 'tab', 'option'].includes(role) ||
                                            Boolean(href) || tabIndex >= 0 ||
                                            Boolean(node.getAttribute('onclick')) ||
                                            style.cursor === 'pointer';
                                        if (!actionable) continue;
                                        const rect = node.getBoundingClientRect();
                                        if (!rect.width || !rect.height) continue;
                                        return {
                                            depth,
                                            tag: node.tagName,
                                            role,
                                            href,
                                            text: (node.innerText || node.textContent || '').replace(/\\s+/g, ' ').trim(),
                                            aria: node.getAttribute('aria-label') || '',
                                            title: node.getAttribute('title') || '',
                                            className: typeof node.className === 'string' ? node.className : '',
                                            x: Math.round(rect.x),
                                            y: Math.round(rect.y),
                                            width: Math.round(rect.width),
                                            height: Math.round(rect.height)
                                        };
                                    }
                                    return null;
                                }"""
                            )
                            if not details:
                                continue
                            locator = target
                            for _ in range(int(details.get("depth") or 0)):
                                locator = locator.locator("xpath=..")
                            signature = "|".join((
                                str(details.get("tag") or ""),
                                str(details.get("role") or ""),
                                str(details.get("href") or ""),
                                str(details.get("text") or ""),
                                str(details.get("aria") or ""),
                                str(details.get("x") or ""),
                                str(details.get("y") or ""),
                            ))
                            candidates.setdefault(signature, (frame, locator, accepted))
                            candidate_details[signature] = {
                                "tag": str(details.get("tag") or ""),
                                "role": str(details.get("role") or ""),
                                "href": str(details.get("href") or ""),
                                "text": str(details.get("text") or accepted),
                            }
                            visible_labels.append(
                                f"{accepted} [clickable {details.get('tag')} {details.get('role')}]"
                            )
                        except Exception:
                            continue

            if step_name in {"Items", "Modifiers"}:
                # Prefer the actual Menu submenu destination, even when it is
                # the only detected candidate. A generic label can otherwise
                # be mistaken for the section landing route (Atlas /sections).
                route_matches = {
                    signature: details
                    for signature, details in candidate_details.items()
                    if signature in candidates
                    and navigation_href_matches_target(details.get("href", ""), step_name)
                }
                menu_route_matches = {
                    signature: details
                    for signature, details in route_matches.items()
                    if "/menu/" in urlsplit(details.get("href", "")).path.casefold()
                }
                preferred = menu_route_matches or route_matches
                if preferred:
                    unique_paths: dict[str, str] = {}
                    for signature, details in preferred.items():
                        path = urlsplit(details.get("href", "")).path.casefold().rstrip("/")
                        unique_paths.setdefault(path, signature)
                    if len(unique_paths) == 1:
                        selected_signature = next(iter(unique_paths.values()))
                        candidates = {selected_signature: candidates[selected_signature]}
                    elif len(preferred) < len(candidates):
                        candidates = {
                            signature: candidates[signature]
                            for signature in preferred
                        }
                elif any(details.get("href") for signature, details in candidate_details.items() if signature in candidates):
                    # A link exists, but its destination is not the Items /
                    # Modifiers list. Never click it just because its label
                    # happens to match the requested section.
                    wrong_destinations = [
                        {
                            "label": details.get("text", ""),
                            "path": urlsplit(details.get("href", "")).path or "(no href)",
                        }
                        for signature, details in candidate_details.items()
                        if signature in candidates
                    ]
                    raise UrbanPiperConnectionError(
                        f"Found '{step_name}' text, but its link does not point to the {step_name} list: "
                        f"{wrong_destinations[:8]}. No navigation action was taken."
                    )
                if len(candidates) > 1:
                    menu_items = {
                        signature: details
                        for signature, details in candidate_details.items()
                        if signature in candidates
                        and details.get("role", "").casefold() == "menuitem"
                    }
                    if len(menu_items) == 1:
                        selected_signature = next(iter(menu_items))
                        candidates = {selected_signature: candidates[selected_signature]}

            if len(candidates) > 1:
                summary = [
                    {
                        "label": details.get("text", ""),
                        "tag": details.get("tag", ""),
                        "role": details.get("role", ""),
                        "path": urlsplit(details.get("href", "")).path or "(no href)",
                    }
                    for details in candidate_details.values()
                ]
                raise UrbanPiperConnectionError(
                    f"UrbanPiper shows multiple clickable matches for '{step_name}'. "
                    f"Candidates: {summary[:8]}. "
                    "No navigation action was taken. The Menu submenu target must be unique."
                )
            if not candidates:
                continue

            frame, control, matched_label = next(iter(candidates.values()))
            try:
                next_tile_shown = step_name == "Lean Kitchen Network" and self._atlas_tile_visible()
                control.click(timeout=self.timeout_ms)
                self._sync_active_page()
                if step_name in {"Items", "Modifiers"}:
                    # Wait for the real section route to load. A click on the
                    # text is not proof of navigation; in particular, /sections
                    # is not the Items list even though Menu and Items labels
                    # are both visible there.
                    deadline = time.monotonic() + 12.0
                    while time.monotonic() < deadline:
                        self._sync_active_page()
                        if step_name == "Items" and is_atlas_items_url(self.page.url):
                            break
                        self.page.wait_for_timeout(350)
                    if step_name == "Items" and not is_atlas_items_url(self.page.url):
                        current_url = redact_sensitive_url(self.page.url)
                        raise UrbanPiperConnectionError(
                            "Atlas remained on the Menu sections page after selecting Items "
                            f"({current_url}). The Items navigation was not confirmed. "
                            "No product was opened or changed."
                        )
                elif step_name == "Lean Kitchen Network" and not next_tile_shown:
                    self._wait_for_atlas_tile()
                elif step_name != "Atlas":
                    self.page.wait_for_timeout(1600)
                    self._sync_active_page()
            except UrbanPiperConnectionError:
                raise
            except Exception as exc:
                raise UrbanPiperConnectionError(
                    f"Could not safely open '{matched_label}' in UrbanPiper. "
                    "No screen-coordinate fallback was attempted."
                ) from exc

            navigation_steps.append(step_name)
            if step_name == "Atlas":
                # Selecting the Atlas tile launches a separate SSO/auth-service
                # hand-off. It is not the Atlas menu yet; wait for the real app.
                status = self._wait_for_atlas_workspace(timeout_seconds=45.0)
            else:
                status = self.page_status()
            if status.get("items_page_ready"):
                if is_atlas_items_url(self.page.url):
                    self.items_url = self.page.url
                return {**status, "navigation_steps": navigation_steps}
            if status.get("human_verification_required"):
                raise UrbanPiperConnectionError(
                    "UrbanPiper requires a manual security verification after Atlas was selected. "
                    "Complete it in the hosted browser preview, then continue. No item was changed."
                )
            # Atlas can open behind a product-tour overlay that blocks its menu, so go
            # straight to Items. LKN is proven by the page or by this run's selection.
            if status.get("atlas_workspace_open") and (
                status.get("lkn_atlas_workspace_open") or "Lean Kitchen Network" in navigation_steps
            ):
                return self._open_verified_items_route(navigation_steps)
            if status.get("businesses_loading"):
                raise UrbanPiperConnectionError(
                    "UrbanPiper is still loading your businesses after account selection. "
                    "Refresh the page and retry."
                )

        try:
            page_text_excerpt = self.page.locator("body").inner_text(timeout=2500)
            page_text_excerpt = " ".join(page_text_excerpt.split())[:700]
        except Exception:
            page_text_excerpt = ""

        current_url = self.page.url if self.connected else "browser disconnected"
        current_title = self.page.title() if self.connected else ""
        raise UrbanPiperConnectionError(
            "Could not complete Lean Kitchen Network → Atlas → Menu → Items using unique, exact navigation controls. "
            f"Steps completed: {navigation_steps or ['none']}. "
            f"Current page: {current_title or 'Untitled'} ({redact_sensitive_url(current_url)}). "
            f"Visible navigation labels: {visible_labels[:24]}. "
            f"Page text: {page_text_excerpt or 'not available'}. "
            "No item was opened or changed."
        )

    def _wait_for_search(self, timeout_ms: int = 15000) -> bool:
        """Wait until the Atlas list has drawn its Search box."""
        try:
            self.page.get_by_placeholder("Search", exact=True).first.wait_for(state="visible", timeout=timeout_ms)
            return True
        except Exception:
            return False

    def _list_search_box(self) -> Any | None:
        """Return the list's own Search box, or None when it cannot be told apart.

        Atlas can draw another box with the same placeholder at any moment. Only the
        list's box is a labelled Atlas input. The element itself is returned, so a box
        that appears later cannot make it ambiguous.
        """
        boxes = [
            box for box in self.page.get_by_placeholder("Search", exact=True).element_handles()
            if box.is_visible()
        ]
        if len(boxes) > 1:
            boxes = [box for box in boxes if box.evaluate("el => el.classList.contains('at-input--label')")]
        return boxes[0] if len(boxes) == 1 else None

    def _submit_search(self, text: str, section: str) -> None:
        """Type into the list's Search box, finding it again if Atlas redraws it."""
        for attempt in range(3):
            search = self._list_search_box()
            if search is not None:
                try:
                    search.fill("")
                    search.fill(text)
                    search.press("Enter")
                    return
                except Exception:
                    if attempt == 2:
                        raise
            self.page.wait_for_timeout(500)
        raise UrbanPiperConnectionError(
            f"Could not uniquely identify the Atlas {section.title()} search field. "
            "Check this item again. The item was not opened."
        )

    def _require_items_page(self) -> None:
        self._sync_active_page()
        if self.connected and self.headless:
            url = self.page.url
            if is_atlas_items_url(url):
                self.items_url = url
                return
            if is_atlas_modifiers_url(url) or (self.current_plu and is_atlas_item_editor_url(url)):
                return
        status = self.page_status()
        if not status["connected"]:
            raise UrbanPiperConnectionError("Open the UrbanPiper browser session first.")
        if not status["items_page_ready"]:
            raise UrbanPiperConnectionError(
                "Items page not detected. Select Lean Kitchen Network > Atlas > Menu > Items, then check again."
            )

    def _dismiss_existing_item_editor(self) -> None:
        """Close an already-open Atlas edit drawer before clicking another result."""
        backdrop = self.page.locator(".at-modal--backdrop.backlayer-show")
        try:
            is_open = backdrop.count() > 0 and backdrop.first.is_visible()
        except Exception:
            is_open = False

        if not is_open:
            return

        # Atlas can leave the previous product editor open over the Items list.
        # Never force-click through its backdrop: dismiss it and verify it is gone.
        self.page.keyboard.press("Escape")
        try:
            backdrop.first.wait_for(state="hidden", timeout=3500)
        except Exception as exc:
            raise UrbanPiperConnectionError(
                "An Atlas item editor is already open and is blocking the Items list. "
                "Close the open product drawer in the Atlas browser, then retry. "
                "No product was clicked and no tags were changed."
            ) from exc

    def _read_live_item_plu(self, timeout_seconds: float = 15.0, expected: str = "") -> str:
        """Read the actual PLU, waiting while Atlas is still rendering the item form."""
        started = time.monotonic()
        deadline = started + timeout_seconds
        while True:
            matches, inspected = self._live_plu_fields()
            # The same PLU shown twice is still one identity; different or blank values are not.
            values = {match["value"].strip() for match in matches}
            if len(values) == 1 and "" not in values:
                value = next(iter(values))
                # Just after opening, the form can still hold the previous item.
                if (
                    not expected
                    or is_authorised_single_item_plu(value, expected)
                    or time.monotonic() - started >= 4
                ):
                    return value
            if time.monotonic() >= deadline:
                raise UrbanPiperConnectionError(
                    "Atlas opened the item, but its PLU / POS ID identity field could not be uniquely read. "
                    f"Found {len(matches)} matching PLU field(s): {matches[:5]}. "
                    f"All visible fields: {inspected[:60]}."
                )
            self.page.wait_for_timeout(200)

    def _live_plu_fields(self) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """List visible PLU / POS ID fields and every visible field inspected."""
        fields = self.page.locator("input:visible, textarea:visible, [role='textbox']:visible")
        matches: list[dict[str, str]] = []
        inspected: list[dict[str, str]] = []
        for index in range(fields.count()):
            field = fields.nth(index)
            try:
                details = field.evaluate(
                    r"""el => {
                        const norm = value => (value || '').replace(/\s+/g, ' ').trim();
                        const shown = node => node.getClientRects().length > 0;
                        // A field owns a label only when it is linked to it, or is the
                        // first visible field after it. Labels of neighbouring fields and
                        // enclosing sections must never identify this field.
                        const ownLabel = () => {
                            // Tooltip text can follow the caption inside the same label.
                            const caption = label => norm((label.innerText || '').trim().split('\n')[0]);
                            if (el.labels && el.labels.length) return caption(el.labels[0]);
                            for (let node = el.parentElement, depth = 0; node && depth < 6; node = node.parentElement, depth++) {
                                const labels = Array.from(node.querySelectorAll('label')).filter(label =>
                                    label.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING
                                );
                                if (!labels.length) continue;
                                const label = labels[labels.length - 1];
                                if (label.control && label.control !== el) return '';
                                const first = Array.from(
                                    node.querySelectorAll("input, textarea, select, [role='textbox']")
                                ).find(control => shown(control) && (
                                    label.compareDocumentPosition(control) & Node.DOCUMENT_POSITION_FOLLOWING
                                ));
                                return first === el ? caption(label) : '';
                            }
                            return '';
                        };
                        return {
                            value: norm(el.value || el.getAttribute('value')),
                            name: norm(el.getAttribute('name')),
                            id: norm(el.id),
                            placeholder: norm(el.getAttribute('placeholder')),
                            aria: norm(el.getAttribute('aria-label')),
                            label: ownLabel()
                        };
                    }"""
                )
            except Exception:
                continue
            identifiers = {
                key: details.get(key, "") for key in ("name", "id", "placeholder", "aria", "label")
            }
            inspected.append({key: value for key, value in identifiers.items() if value})
            if any(is_plu_field_identifier(value) for value in identifiers.values()):
                matches.append({**inspected[-1], "value": details.get("value", "")})

        return matches, inspected

    def _section_list_url(self, section: str) -> str:
        parsed = urlsplit(ATLAS_ITEMS_URL)
        if section == "items" and self.items_url:
            return self.items_url
        return f"{parsed.scheme}://{parsed.netloc}/{section}"

    def _open_section_list(self, section: str) -> None:
        on_list = is_atlas_modifiers_url if section == "modifiers" else is_atlas_items_url
        if not on_list(self.page.url):
            self.page.goto(self._section_list_url(section), wait_until="domcontentloaded", timeout=90000)
            self.page.get_by_placeholder("Search", exact=True).first.wait_for(state="visible")
        if not on_list(self.page.url):
            raise UrbanPiperConnectionError(
                f"Atlas did not open the {section.title()} page. No item was opened or changed."
            )

    @staticmethod
    def _list_rows(links: Any) -> list[dict[str, str]]:
        """Read each titled link with the POS ID printed in the row that holds only that link."""
        rows = links.evaluate_all(
            r"""els => els.map(el => {
                const row = {title: (el.innerText || '').trim(), href: el.getAttribute('href') || '', pos: ''};
                for (let node = el.parentElement; node; node = node.parentElement) {
                    const targets = new Set(Array.from(node.querySelectorAll("a[href*='/edit/']"))
                        .map(link => link.getAttribute('href')));
                    if (targets.size > 1) break;
                    const match = (node.innerText || '').match(/POS ID:\s*(\S+)/i);
                    if (match) { row.pos = match[1]; break; }
                }
                return row;
            })"""
        )
        return [row for row in rows if row["title"]]

    def search_and_open_item(self, plu: str, item_name: str, item_type: str = "Product") -> dict[str, Any]:
        self._require_items_page()
        plu, item_name = str(plu or "").strip(), str(item_name or "").strip()
        if not plu or not item_name:
            raise UrbanPiperConnectionError("The selected source item needs both a PLU and item name.")

        section = atlas_section(item_type)
        self._open_section_list(section)
        self._dismiss_existing_item_editor()

        links = self.page.locator(f"a[href^='/{section}/edit/']")
        matches: list[dict[str, str]] = []
        rows: list[dict[str, str]] = []
        # Names repeat across brands, so an entry is found by its exact POS ID only.
        try:
            # A search typed before the first list has loaded can be lost or overwritten.
            links.first.wait_for(state="visible", timeout=5000)
        except Exception:
            pass
        started = time.monotonic()
        submitted, attempts, previous = started, 0, None
        while time.monotonic() - started < 25:
            waited = time.monotonic() - submitted
            if attempts == 0 or (waited >= 4 and attempts < 4):
                self._submit_search(plu, section)
                submitted, attempts, previous = time.monotonic(), attempts + 1, None
            self.page.wait_for_timeout(200)
            waited = time.monotonic() - submitted
            rows = self._list_rows(links)
            matches = [
                row for row in rows
                if item_name_matches_live_title(item_name, row["title"])
                and row["pos"].casefold() == plu.casefold()
            ]
            # Continue early only when the list has settled on this search, so a
            # duplicate or a late refresh cannot be missed.
            filtered = bool(rows) and all(plu.casefold() in row["pos"].casefold() for row in rows)
            settled, previous = rows == previous, rows
            if matches and settled and (filtered or waited >= 1.5):
                break
            # The search clearly ran and Atlas has no such entry, or not under this name.
            if settled and not matches and (filtered or not rows) and attempts >= 2 and waited >= 3:
                break
        visible_titles = [row["title"] for row in rows]

        if not matches and rows and not any(plu.casefold() in row["pos"].casefold() for row in rows):
            raise UrbanPiperConnectionError(
                f"Atlas did not apply the search for PLU {plu} and kept showing other items. "
                "Check this item again. The item was not opened."
            )
        if len(matches) != 1:
            raise AtlasMatchError(
                f"Atlas {section.title()} search returned {len(matches)} exact matches "
                f"for PLU {plu} / '{item_name}'. Visible results: {visible_titles[:20]}. "
                "Check that the name and POS ID in Atlas match the approved source. "
                "The item was not opened.",
                [row["title"] for row in rows if row["pos"].casefold() == plu.casefold()],
            )

        live_title, href = matches[0]["title"], matches[0]["href"]
        if not href.startswith(f"/{section}/edit/"):
            raise UrbanPiperConnectionError(
                f"The matched result for PLU {plu} did not expose the expected Atlas item link. "
                "No item was opened."
            )

        try:
            # Addressed by its own link, so a re-ordered list cannot open a neighbour.
            self.page.locator(f'a[href="{href}"]').filter(has_text=live_title).first.click(timeout=self.timeout_ms)
        except Exception as exc:
            raise UrbanPiperConnectionError(
                f"Atlas found '{live_title}' for PLU {plu}, but the result could not be opened. "
                "Check that no item drawer or modal is covering the Items list, then retry. "
                "No tag changes were staged."
            ) from exc

        actual_plu = self._read_live_item_plu(expected=plu)
        if not is_authorised_single_item_plu(actual_plu, plu):
            raise UrbanPiperConnectionError(
                f"Atlas item '{live_title}' has live PLU '{actual_plu}', which does not match "
                f"the approved PLU '{plu}'. No allergen tags were changed."
            )
        self.current_plu, self.current_item_name = actual_plu, live_title
        self.current_item_type = item_type
        current = self.read_current_tags(just_opened=True)
        self._reviewed_tags = list(current["selected_tags"])
        return current

    def read_current_tags(self, just_opened: bool = False) -> dict[str, Any]:
        if not self.connected:
            raise UrbanPiperConnectionError("UrbanPiper browser session is not open.")
        actual_plu = self._read_live_item_plu()
        if not self.current_plu or not is_authorised_single_item_plu(actual_plu, self.current_plu):
            raise UrbanPiperConnectionError(
                f"Atlas live PLU '{actual_plu}' no longer matches the approved item PLU. "
                "No tag update may proceed."
            )
        count = self.page.locator("input.react-select__input").count()
        if count != 1:
            raise UrbanPiperConnectionError(
                f"Expected one Atlas Tags search input; found {count}. Open the item's Basic Information tab."
            )
        selected = self._stable_selected_tags(just_opened)
        return {
            "plu": actual_plu,
            "item_name": self.current_item_name or "",
            "selected_tags": selected,
            "tag_count": len(selected),
        }

    def _stable_selected_tags(self, just_opened: bool = False) -> list[str]:
        """Read tag chips only once Atlas has stopped changing them.

        A newly opened item can show its form before its tags arrive, so it needs a
        longer steady period, and longest of all when no tag is showing.
        """
        previous: list[str] | None = None
        steady_since = started = time.monotonic()
        while time.monotonic() - started < 10:
            labels = self.page.locator(".react-select__multi-value__label").all_text_contents()
            selected = [value.strip() for value in labels if value and value.strip()]
            now = time.monotonic()
            if selected != previous:
                previous, steady_since = selected, now
            elif now - steady_since >= (0.2 if not just_opened else 1.2 if selected else 2.4):
                return selected
            self.page.wait_for_timeout(100)
        raise UrbanPiperConnectionError("Atlas kept changing the item's tags while they were being read.")

    def _find_tag_chip(self, tag: str):
        """Find a chip by tag; one added in this form still shows its platform name."""
        labels = self.page.locator(".react-select__multi-value__label")
        for index, text in enumerate(labels.all_text_contents()):
            if text.strip() == tag or _strip_platform_suffix(text.strip()) == tag:
                return labels.nth(index)
        return None

    def _tag_remove_control(self, tag: str) -> Any:
        label = self._find_tag_chip(tag)
        if label is None:
            raise UrbanPiperConnectionError(
                f"Could not find the selected Atlas tag chip '{tag}' to remove."
            )
        control = label.locator("xpath=..").locator(".react-select__multi-value__remove")
        if control.count() != 1:
            raise UrbanPiperConnectionError(
                f"Could not uniquely identify the remove control for Atlas tag '{tag}'. "
                "No Save action was taken."
            )
        return control

    def _remove_selected_tag(self, tag: str) -> None:
        # A click can be spent on closing an open tag menu, so confirm the chip has gone.
        for _ in range(2):
            # Found again each time: positions shift as soon as a chip is removed.
            self._tag_remove_control(tag).click(timeout=self.timeout_ms)
            for _ in range(20):
                self.page.wait_for_timeout(100)
                if self._find_tag_chip(tag) is None:
                    return
        raise UrbanPiperConnectionError(f"Atlas did not remove the tag '{tag}' when asked.")

    @staticmethod
    def _clear_tag_input(tag_input: Any) -> None:
        """Clear typed text only. Clearing an empty box presses Delete, which removes the last tag."""
        if tag_input.input_value():
            tag_input.fill("")

    def _tag_option(self, tag: str, option_label: str) -> Any:
        """Type a tag and wait for its exact option instead of a fixed pause."""
        self.page.locator("input.react-select__input").fill(tag)
        option = self.page.get_by_text(option_label, exact=True)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            self.page.wait_for_timeout(100)
            if option.count():
                # Give a second match time to appear before trusting the first.
                self.page.wait_for_timeout(150)
                break
        return option

    def apply_tag_diff(self, required_tags: dict[str, list[str]]) -> dict[str, Any]:
        """Stage exact removals and additions in Atlas; never click Save."""
        if not self.connected:
            raise UrbanPiperConnectionError("UrbanPiper browser session is not open.")

        before = self.read_current_tags()
        diff = calculate_tag_diff(required_tags, before["selected_tags"])
        if not diff["add"] and not diff["remove"]:
            return {"diff": diff, "current": before, "save_clicked": False}

        # Preflight every addition and removal before making any UI change.
        tag_input = self.page.locator("input.react-select__input")
        for tag, _platform, option_label in diff["add"]:
            option = self._tag_option(tag, option_label)
            option_count = option.count()
            if option_count != 1:
                visible = self.page.locator("[role='option']:visible").all_text_contents()
                self._clear_tag_input(tag_input)
                raise UrbanPiperConnectionError(
                    f"Expected one exact option '{option_label}', found {option_count}. "
                    f"Visible options: {visible[:12]}"
                )
        self._clear_tag_input(tag_input)

        for tag in diff["remove"]:
            if self._find_tag_chip(tag) is None:
                raise UrbanPiperConnectionError(
                    f"Could not preflight removal of selected allergen tag '{tag}'. No changes staged."
                )
            label = self._find_tag_chip(tag)
            remove_control = label.locator("xpath=..").locator(".react-select__multi-value__remove")
            if remove_control.count() != 1:
                raise UrbanPiperConnectionError(
                    f"Could not preflight the remove control for '{tag}'. No changes staged."
                )

        removed = []
        for tag in diff["remove"]:
            self._remove_selected_tag(tag)
            removed.append(tag)

        added = []
        for tag, _platform, option_label in diff["add"]:
            option = self._tag_option(tag, option_label)
            if option.count() != 1:
                raise UrbanPiperConnectionError(
                    f"Option '{option_label}' changed during staging. Changes are unsaved; inspect Atlas before proceeding."
                )
            option.click()
            for _ in range(20):
                self.page.wait_for_timeout(100)
                if self._find_tag_chip(tag) is not None:
                    break
            added.append(option_label)

        after = self.read_current_tags()
        return {
            "diff": diff,
            "removed": removed,
            "added": added,
            "current": after,
            "save_clicked": False,
        }


    def _click_and_wait_for_save(self, control: Any) -> None:
        """Click Save, then wait until Atlas has answered its save request."""
        pending: set[Any] = set()
        sent: list[Any] = []

        def started(request: Any) -> None:
            if request.method in {"POST", "PUT", "PATCH"} and "urbanpiper" in (urlsplit(request.url).hostname or ""):
                sent.append(request)
                pending.add(request)

        listeners = (("request", started), ("requestfinished", pending.discard), ("requestfailed", pending.discard))
        for event, handler in listeners:
            self.page.on(event, handler)
        try:
            control.click(timeout=self.timeout_ms)
            clicked = quiet_since = time.monotonic()
            while time.monotonic() - clicked < 20:
                self.page.wait_for_timeout(100)
                now = time.monotonic()
                if pending:
                    quiet_since = now
                elif now - quiet_since >= 0.6 and (sent or now - clicked >= 2.2):
                    break
        finally:
            for event, handler in listeners:
                self.page.remove_listener(event, handler)

    def save_current_item(self, authorised_plu: str) -> dict[str, Any]:
        """Click one uniquely identified, visible Atlas Save/Update control.

        Atlas currently renders its Save action as a visual footer control that
        may not expose a native button or role=button element. Prefer semantic
        controls, then fall back to one exact visible text match. Never click
        generic Submit or an ambiguous control.
        """
        if not self.connected or not self.current_plu or not self.current_item_name:
            raise UrbanPiperConnectionError(
                "Open and identify one Atlas item before attempting to save."
            )
        if not is_authorised_single_item_plu(self.current_plu, authorised_plu):
            raise UrbanPiperConnectionError(
                "Live Save is restricted to the exact PLU selected and authorised for this single-item run. "
                "No Save action was taken."
            )
        if f"/{atlas_section(self.current_item_type)}/edit/" not in urlsplit(self.page.url).path.casefold():
            raise UrbanPiperConnectionError(
                "The browser is no longer on the expected Atlas item editor. "
                "No Save control was clicked."
            )
        self.read_current_tags()

        candidate_frames = self.page.frames
        candidates = []
        visible_labels = []
        for frame in candidate_frames:
            controls = frame.locator(
                "button:visible, [role='button']:visible, input[type='submit']:visible"
            )
            for index in range(controls.count()):
                control = controls.nth(index)
                try:
                    label = " ".join((control.inner_text() or "").split())
                except Exception:
                    label = ""
                if not label:
                    for attribute in ("value", "aria-label", "title"):
                        try:
                            label = str(control.get_attribute(attribute) or "").strip()
                        except Exception:
                            label = ""
                        if label:
                            break
                if label:
                    visible_labels.append(label)
                if is_exact_save_action_label(label):
                    candidates.append((frame, control, label, "semantic-control"))

        # Some Atlas builds draw footer actions with a non-button wrapper.
        # Search for the exact visible word, not a fuzzy "save" substring.
        if not candidates:
            text_matches = []
            for frame in candidate_frames:
                exact_text = frame.get_by_text("Save", exact=True)
                for index in range(exact_text.count()):
                    target = exact_text.nth(index)
                    try:
                        if not target.is_visible():
                            continue
                        details = target.evaluate(
                            """el => {
                                const chain = [];
                                let node = el;
                                for (let i = 0; node && i < 5; i++, node = node.parentElement) {
                                    chain.push({
                                        tag: node.tagName,
                                        role: node.getAttribute('role'),
                                        ariaLabel: node.getAttribute('aria-label'),
                                        title: node.getAttribute('title'),
                                        className: typeof node.className === 'string' ? node.className : ''
                                    });
                                }
                                return chain;
                            }"""
                        )
                        text_matches.append((frame, target, details))
                    except Exception:
                        continue
            if len(text_matches) == 1:
                frame, target, details = text_matches[0]
                candidates = [(frame, target, "Save", "exact-visible-text")]
            elif len(text_matches) > 1:
                raise UrbanPiperConnectionError(
                    "Atlas exposes more than one visible exact 'Save' text target; no click was made. "
                    f"Targets: {[entry[2] for entry in text_matches]}"
                )
            else:
                text_details = []
                for frame in candidate_frames:
                    exact_text = frame.get_by_text("Save", exact=True)
                    text_details.append({
                        "frame": frame.url,
                        "exact_save_text_matches": exact_text.count(),
                    })
                raise UrbanPiperConnectionError(
                    "Could not identify a visible Atlas Save control; no click was made. "
                    f"Visible semantic button labels: {visible_labels[:30]}. "
                    f"Exact Save text diagnostics: {text_details}"
                )

        if len(candidates) != 1:
            raise UrbanPiperConnectionError(
                "Could not identify exactly one Atlas Save/Update control; no click was made. "
                f"Matching controls: {len(candidates)}. "
                f"Visible button labels: {visible_labels[:30]}"
            )

        frame, control, label, match_method = candidates[0]
        try:
            if not control.is_enabled():
                raise UrbanPiperConnectionError(
                    f"The Atlas '{label}' control is disabled. No Save action was taken."
                )
            self._click_and_wait_for_save(control)
        except UrbanPiperConnectionError:
            raise
        except Exception as exc:
            raise UrbanPiperConnectionError(
                f"Atlas '{label}' was identified by {match_method} but the click did not complete. "
                "Check the item in Atlas before retrying; do not assume it was saved."
            ) from exc

        return {
            "save_clicked": True,
            "save_control": label,
            "save_match_method": match_method,
            "save_frame_url": frame.url,
        }

    def update_current_item(
        self,
        required_tags: dict[str, list[str]],
        authorised_plu: str,
    ) -> dict[str, Any]:
        """Apply, save, reload and verify one already-open item matching the approved PLU."""
        if not is_authorised_single_item_plu(self.current_plu, authorised_plu):
            raise UrbanPiperConnectionError(
                "Live automation is restricted to the exact PLU selected and authorised for this single-item run."
            )
        save_attempted = False
        try:
            reviewed_tags = self._reviewed_tags
            if not is_atlas_item_editor_url(self.page.url):
                self.search_and_open_item(
                    authorised_plu, str(self.current_item_name or ""), self.current_item_type
                )
            before = self.read_current_tags()
            if reviewed_tags is not None and set(before["selected_tags"]) != set(reviewed_tags):
                raise UrbanPiperConnectionError(
                    "This item's tags in Atlas changed after you reviewed the comparison. "
                    "Untick the item, tick it again and review the new comparison."
                )
            initial_diff = calculate_tag_diff(required_tags, before["selected_tags"])

            staged = self.apply_tag_diff(required_tags)
            staged_labels = staged["current"]["selected_tags"]
            staged_diff = calculate_tag_diff(required_tags, staged_labels)
            if staged_diff["add"] or staged_diff["remove"]:
                raise UrbanPiperConnectionError(
                    "The Atlas form did not reach the complete approved tag set after staging. "
                    f"Still missing: {[tag for tag, _platform, _option in staged_diff['add']] or 'none'}. "
                    f"Still to remove: {staged_diff['remove'] or 'none'}."
                )

            staged_tags = {_strip_platform_suffix(tag) for tag in staged_labels}
            lost = [tag for tag in initial_diff["preserve"] if _strip_platform_suffix(tag) not in staged_tags]
            if lost:
                raise UrbanPiperConnectionError(
                    f"The Atlas form lost tags that must stay: {lost}."
                )

            save_result = {"save_clicked": False, "save_control": ""}
            if initial_diff["add"] or initial_diff["remove"]:
                save_attempted = True
                save_result = self.save_current_item(authorised_plu)
                save_attempted = bool(save_result["save_clicked"])
                verified = self.reload_and_verify_current_item()
            else:
                # Nothing was changed, and these tags were read from Atlas a moment ago.
                verified = staged["current"]
        except Exception as exc:
            raise UrbanPiperConnectionError(
                (
                    "SAVE MAY HAVE BEEN CLICKED: the live allergen tags may have changed. "
                    "Check this item in Atlas now. "
                    if save_attempted
                    else "Stopped before Save: the live allergen tags were not changed. "
                )
                + str(exc)
            ) from exc
        verified_diff = calculate_tag_diff(required_tags, verified["selected_tags"])
        missing_preserved = [
            tag for tag in initial_diff["preserve"]
            if tag not in verified["selected_tags"]
        ]
        # Atlas completes a warning across platforms by itself when it saves, such as
        # adding allergen-MUSTARD beside allergen-mustard. A warning that was not there
        # before is an extra one to report; one that should have gone is a failed removal.
        earlier = {_strip_platform_suffix(tag) for tag in before["selected_tags"]}
        atlas_added = [
            tag for tag in verified_diff["remove"] if _strip_platform_suffix(tag) not in earlier
        ]
        verified_diff = {
            **verified_diff,
            "remove": [tag for tag in verified_diff["remove"] if tag not in atlas_added],
        }
        is_verified = (
            not verified_diff["add"]
            and not verified_diff["remove"]
            and not missing_preserved
        )
        return {
            "before": before,
            "staged": staged,
            "save": save_result,
            "verified": verified,
            "verified_diff": verified_diff,
            "missing_preserved": missing_preserved,
            "atlas_added": atlas_added,
            "is_verified": is_verified,
        }

    # Backwards-compatible name for the earlier add-only test flow.
    def select_missing_tags(self, required_tags: dict[str, list[str]]) -> dict[str, Any]:
        return self.apply_tag_diff(required_tags)

    def reload_and_verify_current_item(self) -> dict[str, Any]:
        if not self.connected or not self.items_url:
            raise UrbanPiperConnectionError("Atlas Items page has not been confirmed in this session.")
        if not self.current_plu or not self.current_item_name:
            raise UrbanPiperConnectionError("Search and open an item before requesting read-back.")
        plu, name = self.current_plu, self.current_item_name
        self.page.goto(
            self._section_list_url(atlas_section(self.current_item_type)),
            wait_until="domcontentloaded",
            timeout=90000,
        )
        self._wait_for_search()
        return self.search_and_open_item(plu, name, self.current_item_type)



class UrbanPiperBrowserConnector:
    """Thread-safe facade for the persistent UrbanPiper Playwright session.

    Streamlit reruns application code on different script threads. The
    Playwright sync API must remain on the thread where it was created, so the
    browser session is owned by one dedicated worker thread. Streamlit calls
    are sent to that worker through a queue and never access Playwright objects
    directly.
    """

    _session_factory = _UrbanPiperBrowserSession

    def __init__(
        self,
        profile_dir: str | Path,
        slow_mo_ms: int = 350,
        timeout_ms: int = 12000,
        command_timeout_seconds: int = 180,
        hosted: bool = False,
    ):
        self.profile_dir = Path(profile_dir).expanduser().resolve()
        self.slow_mo_ms = slow_mo_ms
        self.timeout_ms = timeout_ms
        self.command_timeout_seconds = command_timeout_seconds
        self.hosted = bool(hosted)
        self._commands: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._thread_lock = threading.Lock()
        self._worker_ready = threading.Event()
        self._worker_start_error: BaseException | None = None
        # One hosted Atlas browser is shared by this Streamlit server instance.
        # Keep a short operator lease so two reviewers cannot drive it together.
        self._operator_lock = threading.Lock()
        self._operator_owner: str | None = None
        self._operator_last_activity = 0.0
        self._operator_lease_seconds = 1800
        # A closed or refreshed tab frees the browser after this quiet period.
        self._operator_closed_grace_seconds = 10
        self._operator_page_open: Callable[[], bool] | None = None
        self._active_requests = 0
        self._last_request_finished = float("-inf")

    def _free_abandoned_browser(self, now: float) -> None:
        """Drop the lock when its lease ended, or its page has gone and no work is running."""
        if self._operator_owner is None:
            return
        abandoned = now - self._operator_last_activity > self._operator_lease_seconds
        if not abandoned and self._operator_page_open is not None and not self._active_requests:
            quiet = now - max(self._operator_last_activity, self._last_request_finished)
            abandoned = quiet > self._operator_closed_grace_seconds and not self._operator_page_open()
        if abandoned:
            self._operator_owner = None
            self._operator_page_open = None
            self._operator_last_activity = 0.0

    def operator_status(self, operator_id: str) -> str:
        """Return owned, busy or available; refresh the current owner's lease."""
        operator_id = str(operator_id or "").strip()
        now = time.monotonic()
        with self._operator_lock:
            self._free_abandoned_browser(now)
            if self._operator_owner is None:
                return "available"
            if self._operator_owner == operator_id:
                self._operator_last_activity = now
                return "owned"
            return "busy"

    def claim_operator(self, operator_id: str, page_open: Callable[[], bool] | None = None) -> bool:
        """Claim the shared hosted browser for this Streamlit session.

        page_open reports whether the reviewer's browser tab is still connected.
        """
        operator_id = str(operator_id or "").strip()
        if not operator_id:
            return False
        now = time.monotonic()
        with self._operator_lock:
            self._free_abandoned_browser(now)
            if self._operator_owner not in (None, operator_id):
                return False
            self._operator_owner = operator_id
            self._operator_page_open = page_open
            self._operator_last_activity = now
            return True

    def transfer_operator(
        self, from_id: str, to_id: str, page_open: Callable[[], bool] | None = None
    ) -> bool:
        """Hand the browser from its current owner to another holder in one step."""
        with self._operator_lock:
            if not to_id or self._operator_owner != from_id:
                return False
            self._operator_owner = to_id
            self._operator_page_open = page_open
            self._operator_last_activity = time.monotonic()
            return True

    def release_operator(self, operator_id: str) -> None:
        """Release the shared hosted browser only when called by its owner."""
        operator_id = str(operator_id or "").strip()
        with self._operator_lock:
            if self._operator_owner == operator_id:
                self._operator_owner = None
                self._operator_last_activity = 0.0

    def _worker_main(self) -> None:
        try:
            session_kwargs = {
                "slow_mo_ms": self.slow_mo_ms,
                "timeout_ms": self.timeout_ms,
            }
            if self.hosted:
                session_kwargs["hosted"] = True
            session = self._session_factory(self.profile_dir, **session_kwargs)
        except BaseException as exc:
            self._worker_start_error = exc
            self._worker_ready.set()
            return

        self._worker_ready.set()
        while True:
            method, args, response = self._commands.get()
            if method == "_shutdown":
                try:
                    session.close()
                    response.put((True, None))
                except BaseException as exc:
                    response.put((False, exc))
                return

            try:
                if method == "_connected":
                    result = session.connected
                else:
                    result = getattr(session, method)(*args)
                response.put((True, result))
            except BaseException as exc:
                response.put((False, exc))

    def _start_worker(self) -> None:
        with self._thread_lock:
            if self._thread is not None and self._thread.is_alive():
                return

            self._commands = queue.Queue()
            self._worker_ready = threading.Event()
            self._worker_start_error = None
            self._thread = threading.Thread(
                target=self._worker_main,
                name="lkn-urbanpiper-playwright",
                daemon=True,
            )
            self._thread.start()

        if not self._worker_ready.wait(timeout=15):
            raise UrbanPiperConnectionError(
                "The UrbanPiper browser worker did not start within 15 seconds."
            )
        if self._worker_start_error is not None:
            error = self._worker_start_error
            self._thread = None
            raise UrbanPiperConnectionError(
                f"Could not initialise the UrbanPiper browser worker: {error}"
            ) from error

    def _request(
        self,
        method: str,
        *args: Any,
        timeout: float | None = None,
    ) -> Any:
        thread = self._thread
        if thread is None or not thread.is_alive():
            raise UrbanPiperConnectionError(
                "The UrbanPiper browser worker is not running. Open the session again."
            )

        response: queue.Queue = queue.Queue(maxsize=1)
        # "_connected" is asked by every open page, so it does not count as the owner's work.
        tracked = method != "_connected"
        if tracked:
            with self._operator_lock:
                self._active_requests += 1
        wait_for = (
            self.command_timeout_seconds if timeout is None else timeout
        )
        try:
            self._commands.put((method, args, response))
            succeeded, result = response.get(timeout=wait_for)
        except queue.Empty as exc:
            raise UrbanPiperConnectionError(
                f"The UrbanPiper browser operation '{method}' timed out after "
                f"{wait_for:g} seconds. Check the Atlas browser before retrying."
            ) from exc
        finally:
            if tracked:
                with self._operator_lock:
                    self._active_requests -= 1
                    self._last_request_finished = time.monotonic()

        if succeeded:
            return result
        raise result

    @property
    def connected(self) -> bool:
        thread = self._thread
        if thread is None or not thread.is_alive():
            return False
        try:
            return bool(self._request("_connected", timeout=10))
        except Exception:
            return False

    def open(self, visible: bool | None = None) -> str:
        self._start_worker()
        try:
            # A first hosted start may also download Chromium (up to 300 seconds).
            timeout = 420 if self.hosted else 120
            if visible is None:
                return self._request("open", timeout=timeout)
            return self._request("open", visible, timeout=timeout)
        except Exception:
            # Leave the worker available for a controlled retry, but make sure
            # a failed launch has not left a half-open browser context.
            try:
                self._request("close", timeout=20)
            except Exception:
                pass
            raise

    def page_status(self) -> dict[str, Any]:
        return self._request("page_status", timeout=30)

    def open_items_page(self) -> dict[str, Any]:
        return self._request("open_items_page", timeout=120)

    def continue_to_atlas_items(self) -> dict[str, Any]:
        """Use exact visible UrbanPiper navigation labels on the browser worker."""
        return self._request("continue_to_atlas_items", timeout=90)

    def search_and_open_item(self, plu: str, item_name: str, item_type: str = "Product") -> dict[str, Any]:
        return self._request("search_and_open_item", plu, item_name, item_type, timeout=120)

    def apply_tag_diff(self, required_tags: dict[str, list[str]]) -> dict[str, Any]:
        return self._request("apply_tag_diff", required_tags, timeout=180)

    def update_current_item(
        self,
        required_tags: dict[str, list[str]],
        authorised_plu: str,
    ) -> dict[str, Any]:
        return self._request("update_current_item", required_tags, authorised_plu, timeout=240)

    def reload_and_verify_current_item(self) -> dict[str, Any]:
        return self._request("reload_and_verify_current_item", timeout=120)

    def remote_screenshot(self) -> bytes:
        return self._request("remote_screenshot", timeout=30)

    def remote_refresh_page(self) -> dict[str, Any]:
        """Reload the actual UrbanPiper page through the dedicated browser worker."""
        return self._request("remote_refresh_page", timeout=45)

    def remote_form_controls(self) -> dict[str, list[dict[str, Any]]]:
        return self._request("remote_form_controls", timeout=30)

    def remote_submit_active_form(self, field_keys: list[str]) -> dict[str, Any]:
        """Submit a detected UrbanPiper login/MFA form on the browser worker thread."""
        return self._request("remote_submit_active_form", field_keys, timeout=45)

    def remote_fill_form_field(self, field_key: str, value: str) -> dict[str, Any]:
        return self._request("remote_fill_form_field", field_key, value, timeout=30)

    def remote_click_form_button(self, button_key: str) -> dict[str, Any]:
        return self._request("remote_click_form_button", button_key, timeout=60)

    def remote_open_login_option(self, label: str) -> dict[str, Any]:
        return self._request("remote_open_login_option", label, timeout=60)

    def remote_click(self, x: int, y: int) -> dict[str, Any]:
        return self._request("remote_click", x, y, timeout=30)

    def remote_type_text(self, value: str) -> dict[str, Any]:
        return self._request("remote_type_text", value, timeout=30)

    def remote_press_key(self, key: str) -> dict[str, Any]:
        return self._request("remote_press_key", key, timeout=30)

    def close(self) -> None:
        thread = self._thread
        if thread is None:
            return

        try:
            if thread.is_alive():
                try:
                    self._request("close", timeout=30)
                finally:
                    if thread.is_alive():
                        try:
                            self._request("_shutdown", timeout=30)
                        except Exception:
                            pass
            thread.join(timeout=10)
        finally:
            if not thread.is_alive():
                self._thread = None
