from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import threading
import time
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

import streamlit as st

from allergen_engine import (
    ALLERGENS, TAG_MAP, CEREAL_TAGS, NUT_TAGS,
    available_brand_tabs, load_lkn_workbook,
)
from approval_store import ApprovalRegisterError, GoogleSheetsApprovalStore
from app_utils import (
    approved_items_ready_to_publish,
    default_included_source_tabs,
    default_urbanpiper_aggregators,
    is_eligible_approved_urbanpiper_item,
    primary_login_button,
    urbanpiper_actions_enabled,
)
from batch_publish import MAX_ITEMS_PER_RUN, completion_label, keep_existing_warnings, live_identity, run_batch
from bulk_publish import BulkPublish
from menu_batch import MenuBatchError, plan_menu_run
from google_sheets_source import GoogleSheetsSourceError, GoogleSheetsWorkbook
from master_sheet_notes import connect_master_sheet, publish_note, write_publish_notes
from review_rows import review_rows
from urbanpiper_connector import (
    AtlasMatchError,
    UrbanPiperBrowserConnector,
    prepare_chromium,
    UrbanPiperConnectionError,
    calculate_tag_diff,
    default_profile_dir,
    is_authorised_single_item_plu,
    item_name_matches_live_title,
)

MASTER_SOURCE_LABEL = "LKN Master Allergen Google Sheet"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_WORKBOOK = os.path.join(APP_DIR, "LKN_Demo_Data.xlsx")
LKN_LOGO_B64_PATH = os.path.join(APP_DIR, "assets", "lkn_logo.webp.b64")

def current_page_open_check():
    """Return a check that tells whether this reviewer's tab is still connected."""
    try:
        from streamlit.runtime import get_instance
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        session_id = get_script_run_ctx().session_id
        runtime = get_instance()
    except Exception:
        return None

    def page_open() -> bool:
        try:
            return bool(runtime.is_active_session(session_id))
        except Exception:
            return True

    return page_open


@st.cache_resource
def bulk_state() -> dict:
    """Share the background run, its saved results and unmatched items between pages."""
    return {"run": None, "saved": [], "noted": {}, "mismatches": {}, "lock": threading.Lock()}


def bulk_run_active() -> bool:
    run = bulk_state()["run"]
    return run is not None and run.active


@st.cache_resource
def _shared_browser_slot(profile_dir: str, hosted: bool) -> dict:
    if hosted:
        prepare_chromium()
    return {"lock": threading.Lock(), "browser": None}


def get_shared_urbanpiper_browser(
    profile_dir: str,
    hosted: bool = False,
) -> UrbanPiperBrowserConnector:
    """Keep one Playwright browser worker in this Streamlit server process.

    Streamlit keeps cached objects across a code update, so a worker built from
    older code is closed and replaced instead of being used by the new pages.
    """
    slot = _shared_browser_slot(profile_dir, hosted)
    with slot["lock"]:
        browser = slot["browser"]
        if type(browser) is not UrbanPiperBrowserConnector and not (browser and bulk_run_active()):
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
            slot["browser"] = UrbanPiperBrowserConnector(profile_dir, hosted=hosted)
        return slot["browser"]


@st.dialog("Authorise UrbanPiper", width="large")
def show_hosted_urbanpiper_login_dialog(browser: UrbanPiperBrowserConnector) -> None:
    """Compact banking-style authorisation window using detected UrbanPiper controls."""
    st.markdown(
        """
        <div style="display:flex;align-items:center;gap:10px;margin:0 0 .4rem 0;">
          <div style="background:#5423c7;color:#fff;border-radius:9px;padding:7px 10px;font-weight:800;">UP</div>
          <div>
            <div style="font-size:1.1rem;font-weight:750;">UrbanPiper</div>
            <div style="font-size:.78rem;color:#777;">Secure connection for LKN</div>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    st.caption("Sign in to UrbanPiper. Your credentials are not written to the LKN approval register.")

    try:
        status = browser.page_status()
        if status.get("items_page_ready"):
            st.success("Connected to UrbanPiper")
            st.write("Your Atlas Items session is ready.")
            if st.button(
                "Continue to Publish Items",
                key="hosted_up_dialog_continue_publish",
                type="primary",
                use_container_width=True,
            ):
                st.session_state["show_hosted_up_login_dialog"] = False
                st.rerun()
            return

        # Keep a browser preview available even when UrbanPiper's CAPTCHA
        # changes the login/logout controls and the separate auth heuristic is false.
        if status.get("human_verification_required"):
            st.warning(
                "UrbanPiper requires a human security check. The live hosted browser "
                "screen is shown below; complete the challenge yourself."
            )
            try:
                challenge_image = browser.remote_screenshot()
                st.image(
                    challenge_image,
                    caption="Live hosted UrbanPiper browser (1200 × 800)",
                    use_container_width=True,
                )
            except UrbanPiperConnectionError as exc:
                st.error(f"Could not display the hosted verification screen: {exc}")

            st.caption(
                "To select an image tile, enter its centre as a percentage of the full image. "
                "For example, 50% horizontal and 50% vertical clicks the centre of the browser view."
            )
            with st.form("hosted_up_manual_challenge_click"):
                x_col, y_col = st.columns(2)
                with x_col:
                    x_percent = st.number_input(
                        "Horizontal position (%)",
                        min_value=0,
                        max_value=100,
                        value=50,
                        step=1,
                        key="hosted_up_challenge_x_percent",
                    )
                with y_col:
                    y_percent = st.number_input(
                        "Vertical position (%)",
                        min_value=0,
                        max_value=100,
                        value=50,
                        step=1,
                        key="hosted_up_challenge_y_percent",
                    )
                clicked = st.form_submit_button(
                    "Click verification image",
                    use_container_width=True,
                )
            if clicked:
                try:
                    browser.remote_click(
                        round(float(x_percent) * 11.99),
                        round(float(y_percent) * 7.99),
                    )
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.error(f"Could not click the verification screen: {exc}")

            challenge_controls = browser.remote_form_controls()
            challenge_action = primary_login_button(challenge_controls.get("buttons", []))
            if challenge_action:
                if st.button(
                    f"Submit verification ({challenge_action.get('label')})",
                    key="hosted_up_submit_manual_challenge",
                    type="primary",
                    use_container_width=True,
                ):
                    try:
                        browser.remote_click_form_button(str(challenge_action["key"]))
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.error(f"UrbanPiper verification could not be submitted: {exc}")

            if st.button(
                "Refresh verification screen",
                key="hosted_up_refresh_manual_challenge",
                use_container_width=True,
            ):
                try:
                    browser.remote_refresh_page()
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.error(f"Could not refresh the verification screen: {exc}")

            if st.button(
                "Continue to Atlas after verification",
                key="hosted_up_continue_after_challenge",
                use_container_width=True,
            ):
                try:
                    advanced = browser.continue_to_atlas_items()
                    if advanced.get("items_page_ready"):
                        st.session_state["show_hosted_up_login_dialog"] = False
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.warning(str(exc))
            return

        # Fallback screen preview is deliberately available regardless of the
        # authenticated flag. This helps diagnose challenges rendered in frames.
        if st.button(
            "View current UrbanPiper screen",
            key="hosted_up_view_current_screen_any_state",
            use_container_width=True,
        ):
            try:
                st.session_state["hosted_up_current_screen_preview"] = browser.remote_screenshot()
            except UrbanPiperConnectionError as exc:
                st.error(f"Could not capture the hosted browser screen: {exc}")
        preview = st.session_state.get("hosted_up_current_screen_preview")
        if preview:
            st.image(
                preview,
                caption="Hosted UrbanPiper browser screen",
                use_container_width=True,
            )

        if status.get("atlas_launch_pending"):
            st.info(
                "Lean Kitchen Network and Atlas have already been selected. "
                "UrbanPiper is still completing the Atlas sign-in hand-off."
            )
            st.caption(
                "Do not select the business or Atlas tile again. Resume the existing hand-off below."
            )
            if st.button(
                "Resume Atlas loading",
                key="hosted_up_resume_atlas_launch",
                type="primary",
                use_container_width=True,
            ):
                try:
                    with st.spinner("Waiting for the Atlas workspace to finish opening…"):
                        advanced = browser.continue_to_atlas_items()
                    if advanced.get("items_page_ready"):
                        st.session_state["show_hosted_up_login_dialog"] = False
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.warning(str(exc))
            if st.button(
                "View current UrbanPiper screen",
                key="hosted_up_view_auth_handoff",
                use_container_width=True,
            ):
                try:
                    st.image(
                        browser.remote_screenshot(),
                        caption="Current hosted UrbanPiper page",
                        use_container_width=True,
                    )
                except UrbanPiperConnectionError as exc:
                    st.error(f"Could not display the hosted browser: {exc}")
            return

        if status.get("authenticated"):
            if status.get("businesses_loading"):
                st.warning("You are signed in. UrbanPiper is still loading your businesses.")
                st.caption("Refresh the UrbanPiper page once the business list has finished loading.")
            else:
                if status.get("business_selector_visible"):
                    st.info(
                        "Sign-in is complete. The current screen is still the business selector. "
                        "The app will select Lean Kitchen Network, then Atlas."
                    )
                    continue_label = "Select Lean Kitchen Network → Atlas"
                elif status.get("atlas_workspace_open"):
                    st.info(
                        "Lean Kitchen Network and Atlas are open. Continue to Menu → Items."
                    )
                    continue_label = "Continue to Menu → Items"
                else:
                    st.info(
                        "Your UrbanPiper session is signed in. The app will select Lean Kitchen Network, "
                        "open Atlas, then navigate to Menu → Items."
                    )
                    continue_label = "Continue to Atlas"
                if not st.session_state.get("hosted_up_auto_continued"):
                    # Tried once per connection; the button below remains for a retry.
                    st.session_state["hosted_up_auto_continued"] = True
                    try:
                        with st.spinner("Signed in. Opening Lean Kitchen Network → Atlas → Items…"):
                            advanced = browser.continue_to_atlas_items()
                        if advanced.get("items_page_ready"):
                            st.session_state["show_hosted_up_login_dialog"] = False
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.warning(str(exc))
                if st.button(
                    continue_label,
                    key="hosted_up_dialog_continue_to_atlas",
                    type="primary",
                    use_container_width=True,
                ):
                    try:
                        advanced = browser.continue_to_atlas_items()
                        if advanced.get("items_page_ready"):
                            st.session_state["show_hosted_up_login_dialog"] = False
                        else:
                            st.info("Atlas navigation step completed: " + " → ".join(advanced.get("navigation_steps", [])))
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.warning(str(exc))
            if st.button(
                "Refresh UrbanPiper",
                key="hosted_up_dialog_refresh_authenticated",
                type="primary",
                use_container_width=True,
            ):
                try:
                    browser.remote_refresh_page()
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.error(f"UrbanPiper could not be refreshed: {exc}")
            if st.button(
                "Open last-used Atlas Items page",
                key="hosted_up_dialog_open_saved_items",
                use_container_width=True,
                help="Reopen the previously visited Atlas Items page in this hosted browser profile.",
            ):
                try:
                    opened = browser.open_items_page()
                    if opened.get("items_page_ready"):
                        st.session_state["show_hosted_up_login_dialog"] = False
                    else:
                        st.warning("The saved Atlas route opened, but the Items page has not been confirmed.")
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.warning(str(exc))
            if st.button(
                "View current UrbanPiper screen",
                key="hosted_up_view_current_screen",
                use_container_width=True,
                help="Capture the page currently open in the hosted browser so we can diagnose the workspace navigation.",
            ):
                try:
                    st.session_state["hosted_up_current_screen_preview"] = browser.remote_screenshot()
                except UrbanPiperConnectionError as exc:
                    st.error(f"Could not capture the hosted UrbanPiper screen: {exc}")
            preview = st.session_state.get("hosted_up_current_screen_preview")
            if preview:
                st.caption("Hosted browser view — this is the UrbanPiper page running on Streamlit, not your local Chrome tab.")
                st.image(preview, use_container_width=True)

            if st.button(
                "Close window",
                key="hosted_up_dialog_close_authenticated",
                use_container_width=True,
            ):
                st.session_state["show_hosted_up_login_dialog"] = False
                st.rerun()
            return

        controls = browser.remote_form_controls()
        fields = controls.get("fields", [])
        buttons = controls.get("buttons", [])
        action = primary_login_button(buttons)

        if fields:
            st.markdown("### Sign in to UrbanPiper")
            if st.session_state.pop("hosted_up_login_not_advanced", False):
                st.error("UrbanPiper did not accept that step. Check its message below and try again.")
                st.image(browser.remote_screenshot(), use_container_width=True)
            field_values: dict[str, str] = {}
            with st.form("hosted_up_authorisation_form", clear_on_submit=True):
                for index, field in enumerate(fields):
                    field_key = str(field.get("key") or "")
                    label = str(field.get("label") or f"Sign-in field {index + 1}")
                    field_type = str(field.get("type") or "text").casefold()
                    label_lower = label.casefold()
                    secret = (
                        field_type == "password"
                        or any(token in label_lower for token in ("password", "passcode", "secret"))
                    )
                    field_values[field_key] = st.text_input(
                        label,
                        type="password" if secret else "default",
                        placeholder=str(field.get("placeholder") or "") or None,
                        key=f"hosted_up_auth_{field_key.replace(':', '_')}_{label_lower}",
                    )

                submitted = st.form_submit_button(
                    "Continue",
                    type="primary",
                    use_container_width=True,
                    disabled=False,
                )

            if submitted:
                missing = [
                    str(field.get("label") or "Required field")
                    for field in fields
                    if bool(field.get("required", True))
                    and not str(field_values.get(str(field.get("key") or ""), "")).strip()
                ]
                if missing:
                    st.error("Complete the required fields to continue.")
                else:
                    try:
                        for field in fields:
                            value = str(field_values.get(str(field.get("key") or ""), ""))
                            if value:
                                # An identical password control can be rendered twice by
                                # UrbanPiper's page. Ask once, then fill each matched control.
                                field_keys = field.get("keys") or [field.get("key")]
                                for field_key in field_keys:
                                    if field_key:
                                        browser.remote_fill_form_field(str(field_key), value)
                        if action is not None:
                            result = browser.remote_click_form_button(str(action["key"]))
                        else:
                            submit_field_keys = [
                                str(field_key)
                                for field in fields
                                for field_key in (field.get("keys") or [field.get("key")])
                                if field_key
                            ]
                            result = browser.remote_submit_active_form(submit_field_keys)
                        st.session_state["hosted_up_login_not_advanced"] = not result.get("advanced", True)
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.error(f"UrbanPiper sign-in could not continue: {exc}")
        elif action is not None:
            st.info("UrbanPiper is ready for the next authorisation step.")
            if st.button(
                "Continue",
                key="hosted_up_authorisation_continue",
                type="primary",
                use_container_width=True,
            ):
                try:
                    browser.remote_click_form_button(str(action["key"]))
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.error(f"UrbanPiper sign-in could not continue: {exc}")
        else:
            st.info("Waiting for UrbanPiper sign-in or verification fields to appear.")
            if st.button(
                "Refresh UrbanPiper",
                key="hosted_up_dialog_refresh_login",
                type="primary",
                use_container_width=True,
            ):
                try:
                    browser.remote_refresh_page()
                    st.rerun()
                except UrbanPiperConnectionError as exc:
                    st.error(f"UrbanPiper could not be refreshed: {exc}")

        for index, option in enumerate(controls.get("options", [])):
            if st.button(
                option["label"],
                key=f"hosted_up_login_option_{index}",
                use_container_width=True,
            ):
                browser.remote_open_login_option(option["label"])
                st.rerun()

        if st.button(
            "Close window",
            key="hosted_up_dialog_close",
            use_container_width=True,
        ):
            st.session_state["show_hosted_up_login_dialog"] = False
            st.rerun()

    except UrbanPiperConnectionError as exc:
        st.error(f"Hosted UrbanPiper authorisation error: {exc}")

# Live actions are limited to the exact, finally approved PLU selected for a single-item run.

st.set_page_config(
    page_title="LKN Allergen Control Centre",
    page_icon="🛡️",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Streamlit forgets widgets that are not drawn. Re-assigning them on every run keeps
# selections when the reviewer changes page, search, filter or workspace.
for applied_key in st.session_state.pop("applied_rows", []):
    st.session_state[f"row_select_{applied_key}"] = False
    st.session_state[f"row_decision_{applied_key}"] = "No change"
    # A note belongs to the decision it was saved with, not to the next one.
    st.session_state.pop(f"row_note_{applied_key}", None)
    st.session_state.pop("review_table", None)
for kept_key in list(st.session_state):
    if str(kept_key).startswith(
        ("row_select_", "row_decision_", "row_note_", "publish_queue_select_", "reviewer_batch")
    ):
        st.session_state[kept_key] = st.session_state[kept_key]

st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=Barlow+Condensed:wght@500;600;700;800;900&family=Barlow:wght@400;500;600;700&display=swap');
:root {
    --lkn-ink: #171717;
    --lkn-charcoal: #202020;
    --lkn-paper: #f7f7f4;
    --lkn-white: #ffffff;
    --lkn-accent: #d8e21b;
    --lkn-accent-dark: #a9b400;
    --lkn-muted: #6f716a;
    --lkn-line: #e5e6df;
}
html, body, [data-testid="stAppViewContainer"] { background: var(--lkn-paper); color: var(--lkn-ink); }
.block-container {padding-top: .75rem; padding-bottom: 1.1rem; max-width: 1380px;}
[data-testid="stHeader"] {background: rgba(247,247,244,.96);}
[data-testid="stSidebar"] {background: var(--lkn-charcoal); border-right: 1px solid #303030;}
[data-testid="stSidebar"] * {color: #f7f7f4 !important;}
[data-testid="stSidebar"] [data-testid="stFileUploader"] section {background:#2b2b2b; border-color:#555;}
[data-testid="stMetric"] {background: var(--lkn-white); border: 1px solid var(--lkn-line); padding: 7px 10px; border-radius: 8px; box-shadow: none;}
[data-testid="stMetricLabel"] {color: #686a63;}
[data-testid="stMetricValue"] {color: var(--lkn-ink);}
.stButton > button, .stDownloadButton > button {border-radius: 6px; border: 1px solid var(--lkn-ink); background: var(--lkn-ink); color: #fff; font-weight: 600;}
.stButton > button:hover, .stDownloadButton > button:hover {border-color: var(--lkn-accent-dark); background: var(--lkn-accent); color: var(--lkn-ink);}
[data-testid="stTabs"] [role="tab"] {color: var(--lkn-ink); font-weight: 600;}
[data-testid="stTabs"] [aria-selected="true"] {border-bottom-color: var(--lkn-ink) !important; color: var(--lkn-ink) !important;}
[data-testid="stDataFrame"] {border: 1px solid var(--lkn-line); border-radius: 8px; overflow: hidden;}
[data-testid="stAlert"] {border-radius: 8px;}
html, body, [data-testid="stAppViewContainer"], [data-testid="stSidebar"] {
    font-family: 'Barlow', 'Arial', sans-serif !important;
}
h1, h2, h3, h4, h5, h6, .stButton button,
.lkn-brandname, .lkn-table-head, .lkn-status {
    font-family: 'Barlow Condensed', 'Arial Narrow', sans-serif !important;
}
h1, h2, h3, h4 {font-weight:800 !important; letter-spacing:-.015em;}
.lkn-brandbar {display:flex; align-items:center; gap:12px; margin: 0 0 .35rem 0;}
.lkn-brandname {font-size:.9rem; color:#686a63; letter-spacing:.11em; text-transform:uppercase; font-weight:700;}
.lkn-logo-wrap {display:flex; justify-content:flex-end; align-items:flex-start; padding-top:.2rem;}
.lkn-sub {color: var(--lkn-muted); font-size: 0.94rem; margin-top: -0.35rem;}

.info-panel {background:#fff; border:1px solid var(--lkn-line); border-left:4px solid var(--lkn-accent); border-radius:8px; padding:14px 16px;}

/* Keep labels and supporting text readable when the browser uses dark mode. */
[data-testid="stAppViewContainer"] main [data-testid="stWidgetLabel"],
[data-testid="stAppViewContainer"] main [data-testid="stWidgetLabel"] p,
[data-testid="stAppViewContainer"] main label {
    color: var(--lkn-ink) !important;
    opacity: 1 !important;
}
[data-testid="stAppViewContainer"] main [data-testid="stCaptionContainer"],
[data-testid="stAppViewContainer"] main [data-testid="stCaptionContainer"] p {
    color: var(--lkn-muted) !important;
    opacity: 1 !important;
}

/* Disabled selectors can otherwise show pale text on a pale background. */
[data-testid="stAppViewContainer"] main [data-baseweb="select"] > div[aria-disabled="true"] {
    background: #eceee8 !important;
    opacity: 1 !important;
}
[data-testid="stAppViewContainer"] main [data-baseweb="select"] > div[aria-disabled="true"] *,
[data-testid="stAppViewContainer"] main input:disabled,
[data-testid="stAppViewContainer"] main textarea:disabled {
    color: var(--lkn-ink) !important;
    -webkit-text-fill-color: var(--lkn-ink) !important;
    opacity: 1 !important;
}
/* Disabled controls stay legible; disabled must not mean invisible. */
.stButton > button:disabled,
.stDownloadButton > button:disabled,
[data-testid="stButton"] button:disabled {
    background: #e7e9e2 !important;
    color: #33352f !important;
    border-color: #b9bcb2 !important;
    opacity: 1 !important;
    cursor: not-allowed !important;
    box-shadow: none !important;
}
hr {border-color: var(--lkn-line);}

/* Sidebar navigation follows the LKN charcoal/lime identity. */
[data-testid="stSidebar"] div[data-testid="stButton"] button[kind="secondary"] {
    background: #292929 !important;
    color: #f7f7f4 !important;
    border: 1px solid #3b3b3b !important;
    text-align: left !important;
    justify-content: flex-start !important;
    min-height: 2.45rem !important;
}
[data-testid="stSidebar"] div[data-testid="stButton"] button[kind="primary"] {
    background: #d8e21b !important;
    color: #171717 !important;
    border: 1px solid #d8e21b !important;
    text-align: left !important;
    justify-content: flex-start !important;
    font-weight: 800 !important;
    min-height: 2.45rem !important;
}
[data-testid="stSidebar"] div[data-testid="stButton"] button:hover {
    border-color: #d8e21b !important;
}

/* Compact review table and clear status pills. */
.lkn-table-head {
    color: #64665e;
    font-size: .68rem;
    font-weight: 800;
    letter-spacing: .06em;
    padding: .25rem .3rem;
    white-space: nowrap;
}
.lkn-item-name {
    color: #171717;
    font-size: .88rem;
    font-weight: 700;
    line-height: 1.2;
    overflow-wrap: anywhere;
    padding-top: .35rem;
}
.lkn-cell {
    color: #292a26;
    font-size: .84rem;
    min-height: 2.35rem;
    display: flex;
    align-items: center;
    overflow-wrap: anywhere;
}
.lkn-status {
    display: inline-block;
    border-radius: 999px;
    padding: .28rem .5rem;
    font-size: .68rem;
    font-weight: 700;
    line-height: 1.2;
    white-space: normal;
    margin-top: .38rem;
}
.lkn-status.approved { background: #e4f5e8; color: #176534; border: 1px solid #b4dfbf; }
.lkn-status.hold { background: #fff4d8; color: #805000; border: 1px solid #f1d28d; }
.lkn-status.rejected { background: #fde8e8; color: #9b2222; border: 1px solid #efb4b4; }
.lkn-status.pending { background: #f0f1d9; color: #505400; border: 1px solid #dce18a; }
.lkn-status.neutral { background: #eeeeea; color: #45463f; border: 1px solid #d8d9d1; }
.lkn-row-divider { border-bottom: 1px solid #e5e6df; margin: .18rem 0 .35rem; }
[data-testid="stAppViewContainer"] main div[data-testid="stButton"] button[kind="primary"] {
    background: #d8e21b !important;
    color: #171717 !important;
    border: 1px solid #a9b400 !important;
    font-weight: 800 !important;
}
[data-testid="stAppViewContainer"] main div[data-testid="stButton"] button[kind="primary"]:hover {
    background: #cbd519 !important;
    color: #171717 !important;
}

/* Decision dropdowns are deliberately more prominent than ordinary filters. */
[data-testid="stAppViewContainer"] main div[data-testid="stSelectbox"] div[data-baseweb="select"] > div {
    background: #ffffff !important;
    border: 1.5px solid #a9b400 !important;
    color: #171717 !important;
    min-height: 2.35rem !important;
}
[data-testid="stAppViewContainer"] main div[data-testid="stSelectbox"] div[data-baseweb="select"] span {
    color: #171717 !important;
    font-weight: 600 !important;
}
[data-testid="stAppViewContainer"] main [data-baseweb="popover"],
[data-testid="stAppViewContainer"] main [data-baseweb="menu"],
[data-testid="stAppViewContainer"] main [role="listbox"] {
    background: #ffffff !important;
    color: #171717 !important;
    border: 1px solid #d8e21b !important;
}
[data-testid="stAppViewContainer"] main [role="option"] {
    background: #ffffff !important;
    color: #171717 !important;
}
[data-testid="stAppViewContainer"] main [role="option"][aria-selected="true"] {
    background: #eef2b8 !important;
    color: #171717 !important;
}

/* Keep native controls readable regardless of the operating-system theme. */
[data-testid="stAppViewContainer"] main [data-baseweb="select"] > div {
    background: #ffffff !important;
    border: 1.5px solid #a9b400 !important;
    color: #171717 !important;
}
[data-testid="stAppViewContainer"] main [data-baseweb="select"] input,
[data-testid="stAppViewContainer"] main [data-baseweb="select"] div,
[data-testid="stAppViewContainer"] main [data-baseweb="select"] span {
    color: #171717 !important;
}
[data-testid="stAppViewContainer"] main [data-baseweb="popover"],
[data-testid="stAppViewContainer"] main [data-baseweb="menu"],
[data-testid="stAppViewContainer"] main [role="listbox"] {
    background: #ffffff !important;
    color: #171717 !important;
    border: 1px solid #d8e21b !important;
}
[data-testid="stAppViewContainer"] main [role="option"] {
    background: #ffffff !important;
    color: #171717 !important;
}
[data-testid="stAppViewContainer"] main [role="option"][aria-selected="true"] {
    background: #d8e21b !important;
    color: #171717 !important;
}
/* Give decision controls a clear LKN-lime outline and compact sizing. */
[data-testid="stDataEditor"] {
    border: 1px solid #d7d9cf !important;
    border-radius: 8px !important;
    background: #ffffff !important;
}
</style>
""", unsafe_allow_html=True)


def csv_bytes(rows, fields):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8-sig")


@st.cache_resource(show_spinner="Connecting to the approval register…")
def cached_google_sheets_store(spreadsheet_id: str, service_account_json: str):
    """Keep one authenticated Sheets client per register and service account."""
    service_account_info = json.loads(service_account_json)
    return GoogleSheetsApprovalStore.connect(spreadsheet_id, service_account_info)


def get_google_sheets_source_config():
    """Return the master-sheet ID and serialised credentials from Streamlit Secrets."""
    try:
        google_config = dict(st.secrets["google_sheets"])
        service_account_info = dict(st.secrets["gcp_service_account"])
    except Exception:
        return "", "", "Google Sheets source is not configured in Streamlit Secrets."

    master_id = str(google_config.get("master_spreadsheet_id") or "").strip()
    if not master_id:
        return "", json.dumps(service_account_info, sort_keys=True), ""
    return master_id, json.dumps(service_account_info, sort_keys=True), ""


@st.cache_resource(show_spinner=False)
def cached_master_sheet(spreadsheet_id: str, service_account_json: str):
    return connect_master_sheet(spreadsheet_id, json.loads(service_account_json))


def note_results(items: list[tuple[str, dict, dict]], open_sheet, email: str, noted: dict) -> str:
    """Note verified results in the master sheet; return a message when something needs attention."""
    entries = [
        {"key": key, "record": rec, "note": note}
        for key, rec, payload in items
        if (note := publish_note(payload))
    ]
    if not entries:
        return ""
    try:
        outcome = write_publish_notes(open_sheet(), entries)
    except Exception as exc:
        return (
            "The master sheet could not be updated. Publishing itself is not affected. Share the LKN Master "
            f"Allergen Control Sheet with {email} as Editor, then use Update master sheet. ({type(exc).__name__})"
        )
    notes = {entry["key"]: entry["note"] for entry in entries}
    noted.update({key: notes[key] for key in outcome["written"] + outcome["skipped"]})
    if outcome["skipped"]:
        names = [entry["record"]["item"] for entry in entries if entry["key"] in outcome["skipped"]]
        return (
            "Not noted in the master sheet, because the row has moved or its Middleware action cell already "
            "holds other text: " + ", ".join(names[:5]) + ("…" if len(names) > 5 else "") + "."
        )
    return ""


def service_account_email() -> str:
    return json.loads(source_service_account_json or "{}").get("client_email", "the app's service account")


def save_master_sheet_notes(items: list[tuple[str, dict, dict]]) -> str:
    if source_label != MASTER_SOURCE_LABEL:
        return ""
    return note_results(
        items,
        lambda: cached_master_sheet(master_spreadsheet_id, source_service_account_json),
        service_account_email(),
        bulk_state()["noted"],
    )


def refresh_google_sheets_decisions():
    """Reload the source sheet and approval register on the next app rerun."""
    st.session_state.pop("google_sheets_loaded_fingerprint", None)
    cached_google_sheets_analysis.clear()


def reconnect_register():
    st.session_state.pop("google_sheets_loaded_fingerprint", None)
    cached_google_sheets_store.clear()


def get_google_sheets_store():
    """Connect to the separate, writable Google Sheets approval register."""
    try:
        google_config = dict(st.secrets["google_sheets"])
        service_account_info = dict(st.secrets["gcp_service_account"])
    except Exception:
        return None, (
            "Google Sheets is not configured. Add both spreadsheet IDs and the "
            "service-account credentials to Streamlit Secrets."
        )

    spreadsheet_id = str(
        google_config.get("register_spreadsheet_id")
        or google_config.get("spreadsheet_id")
        or ""
    ).strip()
    if not spreadsheet_id:
        return None, "The google_sheets.register_spreadsheet_id secret is missing."

    try:
        store = cached_google_sheets_store(
            spreadsheet_id,
            json.dumps(service_account_info, sort_keys=True),
        )
        return store, ""
    except ApprovalRegisterError as exc:
        return None, str(exc)
    except Exception:
        return None, (
            "Google Sheets approval register could not be initialised. Check the register "
            "spreadsheet ID, service-account credentials and Editor sharing permission."
        )


@st.cache_data(show_spinner="Reading LKN master Google Sheet…", max_entries=3)
def cached_google_sheets_analysis(master_spreadsheet_id: str, service_account_json: str):
    """Read and analyse the live master sheet without modifying it."""
    service_account_info = json.loads(service_account_json)
    reader = GoogleSheetsWorkbook.connect(master_spreadsheet_id, service_account_info)
    try:
        tabs = available_brand_tabs(reader)
        parsed_records, parsed_summary = load_lkn_workbook(reader)
        return tabs, parsed_records, parsed_summary, reader.fingerprint
    finally:
        reader.close()


@st.cache_data(show_spinner="Analysing workbook…", max_entries=3)
def cached_workbook_analysis(workbook_bytes: bytes):
    """Parse an XLSX fallback once per file version."""
    source_for_tabs = io.BytesIO(workbook_bytes)
    source_for_records = io.BytesIO(workbook_bytes)
    tabs = available_brand_tabs(source_for_tabs)
    parsed_records, parsed_summary = load_lkn_workbook(source_for_records)
    return tabs, parsed_records, parsed_summary


def brand_family(tab_name):
    """Group versioned workbook tabs under one operational brand selector."""
    for prefix in ("Twisted London", "Hot Chick", "Koreatown", "Kuro Smash"):
        if tab_name.casefold().startswith(prefix.casefold()):
            return prefix
    return tab_name


def load_lkn_logo_bytes():
    """Load the supplied LKN wordmark stored as base64 text in the repository."""
    try:
        with open(LKN_LOGO_B64_PATH, "r", encoding="ascii") as logo_file:
            return base64.b64decode(logo_file.read().strip(), validate=True)
    except (OSError, ValueError):
        return None


def review_key(rec):
    return f"{workbook_fingerprint}|{rec['brand_tab']}|{rec['source_row']}|{rec['plu']}|{rec['item']}"


def without_publish_result(saved: dict) -> dict:
    """Drop what an earlier publish found, because a new decision needs a new live check."""
    return {
        field: value for field, value in saved.items()
        if not field.startswith(("urbanpiper_", "kept_warnings_"))
    }


def missing_live_warnings(rec, saved) -> list[str]:
    """List required warnings that were not live when Atlas was last read."""
    live = saved.get("urbanpiper_readback_tags")
    if saved.get("urbanpiper_update_status") != "Verified" or live is None:
        return []
    required = rec.get("required_tags") or {}
    return [
        tag for platform in saved.get("urbanpiper_aggregator_scope") or []
        for tag in required.get(platform) or [] if tag not in live
    ]


def approval_is_outdated(rec, saved) -> bool:
    """An approval covers the allergens it was given for, not ones the app reads differently today."""
    approved = saved.get("expected_tags")
    if saved.get("decision") not in ("Approved for mapping", "Checked — awaiting approval") or approved is None:
        return False
    current = rec.get("required_tags") or {}
    return any(set(approved.get(p) or []) != set(current.get(p) or []) for p in {*approved, *current})


def apply_review_decisions(records):
    """Apply blocker-review and final tag-approval decisions product by product."""
    decisions = st.session_state.setdefault("review_decisions", {})
    for rec in records:
        saved = decisions.get(review_key(rec), {})
        rec["approval_outdated"] = approval_is_outdated(rec, saved)
        if rec["approval_outdated"]:
            # Neither the approval nor the earlier live check covers today's allergens.
            saved = {"notes": "The allergens changed after this item was approved. Check and approve it again."}
        decision = saved.get("decision", "Pending")
        rec["review_decision"] = decision
        rec["reviewer"] = saved.get("reviewer", "")
        rec["reviewed_at"] = saved.get("reviewed_at", "")
        rec["review_notes"] = saved.get("notes", "")
        rec["approved_target_plu"] = (
            saved.get("approved_target_plu")
            or rec.get("target_plu")
            or rec.get("plu")
            or ""
        )
        rec["approved_target_name"] = (
            saved.get("approved_target_name")
            or rec.get("middleware_name")
            or rec.get("item")
            or ""
        )
        rec["human_identity_verified"] = bool(saved.get("human_identity_verified", False))
        rec["allergen_tags_reviewed"] = bool(saved.get("allergen_tags_reviewed", False))
        rec["scope_confirmed"] = bool(saved.get("scope_confirmed", False))
        # Carry forward hosted/local UrbanPiper publish outcomes from the saved
        # decision payload so verified items remain visibly verified after reruns.
        for field in (
            "urbanpiper_update_status",
            "urbanpiper_update_attempted_at",
            "urbanpiper_update_error",
            "urbanpiper_update_outcome",
            "urbanpiper_aggregator_scope",
            "urbanpiper_update_before_tags",
            "urbanpiper_update_staged_tags",
            "urbanpiper_save_clicked",
            "urbanpiper_save_control",
            "urbanpiper_save_match_method",
            "urbanpiper_save_frame_url",
            "urbanpiper_last_readback_at",
            "urbanpiper_readback_tags",
            "urbanpiper_missing_required_tags",
            "urbanpiper_unwanted_allergen_tags",
            "urbanpiper_missing_preserved_tags",
            "approval_mode",
        ):
            if field in saved:
                rec[field] = saved[field]
        if missing_live_warnings(rec, saved):
            # Never call an item completed while a required warning is missing.
            rec["urbanpiper_update_status"] = "Not verified — required warnings were missing at the last check"
        rec["manual_mapping_approved"] = False
        rec["mapping_approval_status"] = "Not approved"

        if decision == "Confirmed recipe-builder only":
            rec["platform_scope_status"] = "Confirmed recipe-builder only — excluded from UrbanPiper"
            rec["sync_status"] = "Not a live UrbanPiper item — recipe builder only"
            rec["sync_reasons"] = []
        elif decision == "Rejected — do not publish":
            rec["platform_scope_status"] = "Rejected — do not publish"
            rec["sync_status"] = "Rejected — do not publish"
            rec["sync_reasons"] = list(dict.fromkeys(
                rec["base_sync_reasons"] + [saved.get("notes") or "Reviewer rejected this item"]
            ))
        elif decision == "Held — awaiting PLU":
            rec["mapping_approval_status"] = "On hold — awaiting PLU"
            rec["sync_status"] = "On hold — awaiting PLU"
            rec["sync_reasons"] = [
                saved.get("notes") or "No UrbanPiper PLU exists yet; waiting for PLU allocation."
            ]
        elif decision == "Checked — awaiting approval":
            rec["mapping_approval_status"] = "Awaiting final approval"
            if rec["platform_scope_review_required"] and rec["scope_confirmed"]:
                rec["platform_scope_status"] = "Confirmed live menu item"
            rec["sync_status"] = "Checked — awaiting approval"
            rec["sync_reasons"] = []
        elif decision == "Approved for mapping":
            # Approved LKN allergen declarations are reviewed product by product.
            # Provenance and mapping warnings can be accepted by a named reviewer;
            # the original reasons remain visible in the decision log.
            # Current phase approves the LKN master-sheet source and generated tag plan.
            # Live UrbanPiper identity/tag comparison is deferred until the scraper is integrated.
            review_complete = (
                bool(rec["approved_target_plu"])
                and bool(rec["approved_target_name"])
                and rec["source_validation_status"] == "Validated"
                and not rec.get("missing_data")
                and rec.get("plu_type_valid") is True
                and not rec.get("duplicate_plu")
                and not rec.get("tag_mapping_reasons")
                and bool(rec["reviewer"])
                and (not rec["platform_scope_review_required"] or rec["scope_confirmed"])
            )
            if review_complete:
                if (
                    rec["source_validation_status"] != "Validated"
                    or rec.get("missing_data")
                    or rec.get("tag_mapping_reasons")
                ):
                    rec["source_validation_original_reasons"] = list(
                        rec.get("source_validation_reasons", [])
                    ) + list(rec.get("tag_mapping_reasons", []))
                    rec["source_validation_method"] = "Human review against approved LKN allergen data"
                rec["source_validation_status"] = "Validated"
                rec["source_validation_reasons"] = []
                rec["mapping_approval_status"] = "Approved for mapping"
                rec["sync_status"] = "Ready for dry-run"
                rec["sync_reasons"] = []
                rec["identity_check_status"] = "Pending — live UrbanPiper comparison awaits scraper integration"
                rec["manual_mapping_approved"] = True
                if rec["platform_scope_review_required"]:
                    rec["platform_scope_status"] = "Confirmed live menu item"
            else:
                rec["mapping_approval_status"] = "Awaiting final approval"
                rec["sync_status"] = "Checked — awaiting approval"
                rec["sync_reasons"] = ["Resolve source-data blockers and complete the source-based approval steps before final approval."]
        elif decision == "Released from hold — review again":
            rec["mapping_approval_status"] = "Not approved"
            rec["sync_status"] = rec["base_sync_status"]
            rec["sync_reasons"] = list(rec["base_sync_reasons"])
        elif decision == "Confirmed live menu item":
            rec["platform_scope_status"] = "Confirmed live menu item"
            rec["sync_status"] = rec["base_sync_status"]
            rec["sync_reasons"] = list(rec["base_sync_reasons"])
        else:
            rec["sync_status"] = rec["base_sync_status"]
            rec["sync_reasons"] = list(rec["base_sync_reasons"])
            if rec["platform_scope_review_required"]:
                rec["sync_status"] = "Platform scope review required"
                rec["sync_reasons"] = [
                    "Workbook note says this row is not on the platform menu list; confirm its scope."
                ] + rec["sync_reasons"]
    return records

def build_tag_export(records):
    """Export only validated, explicitly approved, direct and unambiguous targets."""
    out = []
    for rec in records:
        if (
            rec["sync_status"] != "Ready for dry-run"
            or rec.get("mapping_approval_status") != "Approved for mapping"
            or rec.get("source_validation_status") != "Validated"
            or rec.get("plu_status") != "Direct PLU"
            or rec.get("plu_type_valid") is not True
            or rec.get("duplicate_plu")
            or rec.get("missing_data")
            or rec.get("tag_mapping_reasons")
            or not str(rec.get("approved_target_plu") or rec.get("plu") or "").strip()
            or not str(rec.get("approved_target_name") or rec.get("middleware_name") or "").strip()
        ):
            continue
        for platform, tags in rec["required_tags"].items():
            # Keep zero-allergen items visible in the approved dry-run export:
            # an empty tag set may still require obsolete live allergen tags to be removed.
            export_tags = tags or ["No regulated allergen tags"]
            for tag in export_tags:
                out.append({
                    "Brand": rec["brand"],
                    "Workbook tab": rec["brand_tab"],
                    "Internal menu item": rec["item"],
                    "Item type": rec["item_type"],
                    "Workbook PLU": rec["plu"],
                    "Approved UrbanPiper PLU": rec.get("approved_target_plu") or rec["plu"],
                    "Expected UrbanPiper item name": rec.get("approved_target_name") or rec["middleware_name"],
                    "Product/Modifier PLU check": rec["plu_type_status"],
                    "Live PLU/name verification": rec["identity_check_status"],
                    "Human mapping correction": "Yes" if rec.get("manual_mapping_approved") else "No",
                    "Aggregator": platform,
                    "Required tag": tag,
                    "Source validation": rec["source_validation_status"],
                    "Review status": rec["review_status"],
                    "Reviewer decision": rec["review_decision"],
                    "Reviewed by": rec["reviewer"],
                    "Reviewed at": rec["reviewed_at"],
                })
    return out


st.session_state.setdefault("review_decisions", {})
st.session_state.setdefault("test_publish_log", {})


header_title_col, header_logo_col = st.columns([10, 1])
with header_title_col:
    st.markdown(
        '<div class="lkn-brandbar"><span class="lkn-brandname">Lean Kitchen Network</span></div>',
        unsafe_allow_html=True,
    )
    st.title("Allergen Control Centre")
    st.markdown(
        '<div class="lkn-sub">Approved allergen data → tag requirements → UrbanPiper readiness</div>',
        unsafe_allow_html=True,
    )
with header_logo_col:
    lkn_logo_bytes = load_lkn_logo_bytes()
    if lkn_logo_bytes:
        st.markdown('<div class="lkn-logo-wrap">', unsafe_allow_html=True)
        st.image(lkn_logo_bytes, width=52)
        st.markdown('</div>', unsafe_allow_html=True)

st.session_state.setdefault("active_workspace", "Dashboard")
st.session_state.setdefault("active_nav_item", "Dashboard")

# Migrate existing hosted sessions away from the retired standalone integration page.
# The UrbanPiper connection status now sits inside Publish Items.
if st.session_state.get("active_workspace") == "UrbanPiper":
    st.session_state["active_workspace"] = "Publish"
    st.session_state["active_nav_item"] = "Publish Items"

with st.sidebar:
    sidebar_logo_bytes = load_lkn_logo_bytes()
    if sidebar_logo_bytes:
        sidebar_logo_b64 = base64.b64encode(sidebar_logo_bytes).decode("ascii")
        st.markdown(
            f"""
            <div style="
                display: inline-block;
                background: #ffffff;
                border-radius: 8px;
                padding: 5px 7px;
                margin: 0 0 8px 0;
                max-width: 100%;
            ">
                <img
                    src="data:image/webp;base64,{sidebar_logo_b64}"
                    alt="Lean Kitchen Network"
                    style="display: block; width: 52px; max-width: 100%; height: auto;"
                />
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        st.markdown("## LKN")
    st.caption("LEAN KITCHEN NETWORK")
    st.markdown("### ALLERGEN CONTROL")
    st.divider()

    if st.button(
        "Dashboard",
        key="nav_dashboard",
        type="primary" if st.session_state["active_nav_item"] == "Dashboard" else "secondary",
        use_container_width=True,
    ):
        st.session_state["active_workspace"] = "Dashboard"
        st.session_state["active_nav_item"] = "Dashboard"
        st.rerun()

    st.markdown("**ITEMS**")
    if st.button(
        "Decisions · Review & Decide",
        key="nav_decisions",
        type="primary" if st.session_state["active_nav_item"] == "Decisions" else "secondary",
        use_container_width=True,
    ):
        st.session_state["active_workspace"] = "Review & Decide"
        st.session_state["active_nav_item"] = "Decisions"
        st.rerun()
    if st.button(
        "Publish Items",
        key="nav_publish_items",
        type="primary" if st.session_state["active_nav_item"] == "Publish Items" else "secondary",
        use_container_width=True,
    ):
        st.session_state["active_workspace"] = "Publish"
        st.session_state["active_nav_item"] = "Publish Items"
        st.rerun()

    st.markdown("**REPORTS**")
    if st.button(
        "Exports & Audits",
        key="nav_reports",
        type="primary" if st.session_state["active_nav_item"] == "Exports & Audits" else "secondary",
        use_container_width=True,
    ):
        st.session_state["active_workspace"] = "Exports & audit"
        st.session_state["active_nav_item"] = "Exports & Audits"
        st.rerun()

    st.divider()
    if st.button(
        "Tag Reference",
        key="nav_tag_reference",
        type="secondary" if st.session_state["active_nav_item"] != "Tag Reference" else "primary",
        use_container_width=True,
    ):
        st.session_state["active_workspace"] = "Tag reference"
        st.session_state["active_nav_item"] = "Tag Reference"
        st.rerun()

    st.divider()
    uploaded = st.file_uploader(
        "Upload XLSX fallback (optional)",
        type=["xlsx"],
        help="Optional fallback for testing. The connected LKN master Google Sheet is the default read-only source.",
    )
    st.caption("The LKN master Google Sheet is the primary source. Upload an XLSX only when testing a fallback version.")
    st.markdown("---")

    st.divider()
    st.caption("REFERENCE & RULES")
    if st.button(
        "Exceptions & rules",
        key="nav_exceptions",
        type="tertiary" if st.session_state["active_nav_item"] == "Exceptions" else "secondary",
    ):
        st.session_state["active_workspace"] = "Exceptions"
        st.session_state["active_nav_item"] = "Exceptions"
        st.rerun()


try:
    master_spreadsheet_id, source_service_account_json, source_config_error = get_google_sheets_source_config()

    if uploaded is not None:
        workbook_bytes = uploaded.getvalue()
        source_label = uploaded.name
        source_notice = (
            "The uploaded XLSX fallback is being used for this session. "
            "Included workbook tabs are processed for allergen and middleware analysis; "
            "all tabs remain available in Workbook tab scope."
        )
        workbook_fingerprint = hashlib.sha256(workbook_bytes).hexdigest()[:16]
        tab_metadata, records, summary = cached_workbook_analysis(workbook_bytes)
    elif master_spreadsheet_id:
        tab_metadata, records, summary, workbook_fingerprint = cached_google_sheets_analysis(
            master_spreadsheet_id,
            source_service_account_json,
        )
        source_label = MASTER_SOURCE_LABEL
        source_notice = (
            "Live data is being read directly from the LKN master Google Sheet. "
            "Publish results are noted in its Middleware action / mapping column. "
            "Included workbook tabs are controlled by Workbook tab scope."
        )
        summary["source_file"] = source_label
    elif os.path.exists(DEFAULT_WORKBOOK):
        with open(DEFAULT_WORKBOOK, "rb") as workbook_file:
            workbook_bytes = workbook_file.read()
        source_label = "Bundled synthetic demonstration workbook"
        source_notice = (
            "The app is using its bundled synthetic demonstration workbook. "
            "Configure the LKN master Google Sheet in Streamlit Secrets to use production data."
        )
        workbook_fingerprint = hashlib.sha256(workbook_bytes).hexdigest()[:16]
        tab_metadata, records, summary = cached_workbook_analysis(workbook_bytes)
    else:
        st.warning("Connect the LKN master Google Sheet in Streamlit Secrets or upload an XLSX fallback.")
        st.stop()

    if not tab_metadata:
        st.error("No supported LKN brand tabs were found in the selected source.")
        st.stop()
except GoogleSheetsSourceError as exc:
    cause = exc.__cause__
    if cause is not None:
        # Surface the provider's safe error class/message for deployment diagnostics.
        # Do not print secrets, credential dictionaries, or private-key material.
        diagnostic = f"{type(cause).__name__}: {cause}"
        st.error(
            f"Google Sheets source connection failed: {exc}\n\n"
            f"Technical detail: {diagnostic}"
        )
    else:
        st.error(f"Google Sheets source connection failed: {exc}")
    st.stop()
except Exception as exc:
    st.error(f"Source data could not be processed: {exc}")
    st.stop()

# Load this workbook version's saved decisions from Google Sheets before applying
# them to the parsed records. The workbook fingerprint prevents old approvals
# from silently carrying over to a changed source workbook.
approval_store, approval_store_error = get_google_sheets_store()
approval_storage_ready = False
saved_decision_count = 0
if approval_store is not None:
    try:
        loaded_fingerprint = st.session_state.get("google_sheets_loaded_fingerprint")
        saved_by_runs = bulk_state()["saved"]
        saved_count = len(saved_by_runs)
        if loaded_fingerprint != workbook_fingerprint:
            loaded_decisions = approval_store.load_decisions(workbook_fingerprint)
            st.session_state["review_decisions"] = loaded_decisions
            st.session_state["google_sheets_loaded_fingerprint"] = workbook_fingerprint
        else:
            # Pick up what a background run saved since this page last looked.
            for key, payload in saved_by_runs[st.session_state.get("bulk_saved_seen", 0):saved_count]:
                if key.startswith(f"{workbook_fingerprint}|"):
                    st.session_state["review_decisions"][key] = payload
                    if payload.get("urbanpiper_update_status") == "Verified":
                        st.session_state.setdefault("publish_requeued", set()).discard(key)
        st.session_state["bulk_saved_seen"] = saved_count
        saved_decision_count = len(st.session_state.get("review_decisions", {}))
        approval_storage_ready = True
    except Exception as exc:
        approval_store = None
        approval_store_error = (
            "The saved decisions could not be read. Wait one minute, then try again. "
            f"({type(exc).__name__}: {str(exc)[:300]})"
        )

# Keep the whole source intact, but let reviewers remove selected tabs from every
# reporting/review queue. QSR tabs are excluded by default, not deleted or altered.
all_tab_metadata = list(tab_metadata)
all_records = list(records)
available_source_tabs = [str(item["tab"]) for item in all_tab_metadata]
if "included_source_tabs" not in st.session_state:
    st.session_state["included_source_tabs"] = default_included_source_tabs(
        available_source_tabs
    )
else:
    st.session_state["included_source_tabs"] = [
        tab for tab in st.session_state["included_source_tabs"]
        if tab in available_source_tabs
    ]

with st.sidebar:
    with st.expander("Workbook tab scope", expanded=False):
        st.caption(
            "Choose which source tabs count in dashboards, review queues and exports. "
            "QSR tabs are excluded by default but can be switched back on."
        )
        st.multiselect(
            "Tabs included in analysis",
            options=available_source_tabs,
            key="included_source_tabs",
        )
        active_tabs = st.session_state["included_source_tabs"]
        excluded_qsr_count = sum(
            tab.strip().casefold().endswith("qsr") and tab not in active_tabs
            for tab in available_source_tabs
        )
        st.caption(
            f"{len(active_tabs)} of {len(available_source_tabs)} tabs included · "
            f"{excluded_qsr_count} QSR tab(s) excluded."
        )

active_tabs = set(st.session_state["included_source_tabs"])
tab_metadata = [
    item for item in all_tab_metadata if str(item["tab"]) in active_tabs
]
records = [
    record for record in all_records
    if str(record.get("brand_tab") or "") in active_tabs
]
if not tab_metadata or not records:
    st.warning("No workbook tabs are selected. Select at least one tab under Workbook tab scope.")
    st.stop()

with st.sidebar:
    brand_options = sorted({brand_family(item["tab"]) for item in tab_metadata})
    st.divider()
    st.caption(
        f"Workbook detected: {len(brand_options)} brands and {len(tab_metadata)} selected tabs "
        f"({len(all_tab_metadata)} available)."
    )

if not records:
    st.warning("No Product or Modifier records were found in the supported brand tabs.")
    st.stop()

records = apply_review_decisions(records)

validated = [r for r in records if r["source_validation_status"] == "Validated"]
source_blocked = [r for r in records if r["source_validation_status"] != "Validated"]
ready = [r for r in records if r["sync_status"] == "Ready for dry-run"]
not_in_up = [
    r for r in records
    if r["sync_status"] in (
        "Not applicable — QSR is not an UrbanPiper target",
        "Not a live UrbanPiper item — recipe builder only",
    )
]
sync_review = [
    r for r in records
    if r["sync_status"] not in (
        "Ready for dry-run",
        "Not applicable — QSR is not an UrbanPiper target",
        "Not a live UrbanPiper item — recipe builder only",
        "Checked — awaiting approval",
        "Blocked by source validation",
        "Mapped — no repeat action required",
        "Rejected — do not publish",
        "On hold — awaiting PLU",
    )
]
approved_for_mapping = [
    r for r in records if r["mapping_approval_status"] == "Approved for mapping"
]
builder_only = [
    r for r in records if r["sync_status"] == "Not a live UrbanPiper item — recipe builder only"
]

active_workspace = st.session_state.get("active_workspace", "Dashboard")

if active_workspace != "Publish":
    st.caption(
        f"Source: {source_label} · Scope: {len(tab_metadata)} of {len(all_tab_metadata)} tabs · "
        f"{len(records):,} included records · Loaded {datetime.now().strftime('%d %b %Y, %H:%M')} · Read-only"
    )
    if approval_storage_ready:
        status_col, refresh_col = st.columns([3, 1])
        with status_col:
            st.success(
                f"Google Sheets approval register connected · {saved_decision_count:,} saved decision(s) "
                "loaded for this workbook. Verification and decisions are saved to the register."
            )
        with refresh_col:
            st.button(
                "Refresh from Sheets",
                key="refresh_google_sheet_decisions",
                on_click=refresh_google_sheets_decisions,
                help="Reload the latest decisions saved by other reviewers.",
                use_container_width=True,
            )
    else:
        st.error(
            "Google Sheets approval register is not connected. Saving verification and approval "
            "decisions is disabled so decisions are not presented as permanently saved. "
            + approval_store_error
        )
        st.button(
            "Try connecting again",
            key="reconnect_register",
            on_click=reconnect_register,
        )

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Items", f"{len(records):,}")
    k2.metric("Ready for review / approval", f"{len(ready):,}")
    k3.metric("Needs review", f"{len(sync_review):,}")
    k4.metric("On hold — awaiting PLU", f"{sum(r['sync_status'] == 'On hold — awaiting PLU' for r in records):,}")

def clear_publish_preselection():
    """A manual brand change must always take priority over an old approval route."""
    st.session_state.pop("publish_preselect_brand", None)
    st.session_state.pop("publish_preselect_tab", None)


def show_publish_banner() -> None:
    """Keep the latest publish result on screen until the reviewer dismisses it."""
    results = st.session_state.get("publish_banner")
    if not results:
        return

    def lines(outcomes: tuple[str, ...]) -> str:
        rows = []
        for result in results:
            if result["outcome"] not in outcomes:
                continue
            changes = []
            if result["added"]:
                changes.append("added " + ", ".join(f"`{tag}`" for tag in result["added"]))
            if result["removed"]:
                changes.append("removed " + ", ".join(f"`{tag}`" for tag in result["removed"]))
            if not changes and result["outcome"] == "already_correct":
                changes.append("all required tags were already live")
            note = "; ".join(changes) or result["detail"]
            if changes and result["detail"]:
                note += ". " + result["detail"].strip()
            rows.append(
                f"- **{result['item']}** ({result['item_type']}, {result['plu']}) · "
                f"{', '.join(result['platforms'])} · {note}"
            )
        return "\n".join(rows)

    done = [r for r in results if r["outcome"] in ("published", "already_correct")]
    if st.session_state.get("publish_banner_announced") != id(results):
        st.session_state["publish_banner_announced"] = id(results)
        st.toast(
            f"{len(done)} of {len(results)} item(s) completed and verified. Details are at the top of this page.",
            icon="✅" if len(done) == len(results) else "⚠️",
        )
    if done:
        saved = sum(r["outcome"] == "published" for r in done)
        st.success(
            f"**Completed: {saved} updated, {len(done) - saved} up to date with no change needed** · "
            f"verified in Atlas at {done[-1]['at']}\n\n" + lines(("published", "already_correct")),
            icon="✅",
        )
    if any(r["outcome"] == "check" for r in results):
        st.error("**Check these in Atlas now. Do not retry them yet.**\n\n" + lines(("check",)), icon="🚨")
    if any(r["outcome"] in ("not_changed", "not_started") for r in results):
        st.warning("**Not published. Their live tags were not changed.**\n\n" + lines(("not_changed", "not_started")))
    if st.button("Dismiss", key="publish_banner_dismiss"):
        st.session_state.pop("publish_banner", None)
        st.session_state.pop("master_sheet_message", None)
        st.rerun()


def start_bulk_run(browser, operator_id, chosen, platforms) -> bool:
    """Start a background run that no longer depends on this page."""
    shared = bulk_state()
    fingerprint, label = workbook_fingerprint, source_label
    master_id, account_json, email = master_spreadsheet_id, source_service_account_json, service_account_email()
    account = json.loads(account_json or "{}")
    register_config = dict(st.secrets["google_sheets"])
    register_id = str(register_config.get("register_spreadsheet_id") or register_config.get("spreadsheet_id") or "").strip()
    # The run has its own Sheets connections, because pages may use theirs at the same time.
    register = GoogleSheetsApprovalStore.connect(register_id, account)
    from_master = label == MASTER_SOURCE_LABEL
    sheet = {}

    def open_sheet():
        if "book" not in sheet:
            sheet["book"] = connect_master_sheet(master_id, account)
        return sheet["book"]

    def persist(job, payload) -> bool:
        for attempt in range(2):
            try:
                saved = register.save_decisions([{
                    "key": job["key"],
                    "payload": payload,
                    "record": job["record"],
                    "source_label": label,
                    "workbook_fingerprint": fingerprint,
                    "prior_decision": "Approved for mapping",
                }])
                if saved.get("audit_logged"):
                    shared["saved"].append((job["key"], payload))
                    shared["mismatches"].pop(job["key"], None)
                    return True
            except Exception:
                pass
            if attempt == 0:
                time.sleep(30)
        return False

    def source_unchanged() -> bool:
        if not from_master:
            return True
        reader = GoogleSheetsWorkbook.connect(master_id, account)
        try:
            return reader.fingerprint == fingerprint
        finally:
            reader.close()

    jobs = [{
        "key": review_key(rec),
        "record": dict(rec),
        "base": dict(st.session_state["review_decisions"].get(review_key(rec), {})),
        "platforms": list(platforms),
        "required": {platform: list(rec.get("required_tags", {}).get(platform, [])) for platform in platforms},
    } for rec in chosen]
    with shared["lock"]:
        if bulk_run_active():
            return False
        run = BulkPublish(
            browser, jobs, operator_id, current_page_open_check(), persist,
            load_decisions=lambda: register.load_decisions(fingerprint),
            source_unchanged=source_unchanged,
            write_notes=(
                (lambda items: note_results(items, open_sheet, email, shared["noted"])) if from_master
                else (lambda items: "")
            ),
        )
        if not run.start():
            return False
        shared["run"] = run
    return True


def collect_mismatches(run) -> None:
    """Remember, once per result, which items have no Atlas entry with the approved PLU and name."""
    known = bulk_state()["mismatches"]
    results = run.snapshot()["results"]
    seen, run.results_collected = run.results_collected, len(results)
    for result in results[seen:]:
        if "same_plu_names" in result:
            known[result["key"]] = {"names": result["same_plu_names"], "plu": result["plu"]}


def show_background_start(browser, operator_id, chosen, platforms, ready) -> None:
    """Confirm and start a run of more items than one person can review on screen."""
    count = len(chosen)
    st.info(
        f"**{count:,} items are too many to review one by one, so they are published in the background.**\n\n"
        "- Missing allergen warnings are **added**. No warning is ever removed; extra ones are listed for you to check.\n"
        "- Each item is saved, reloaded and verified before the next one starts.\n"
        "- Items that do not match Atlas are skipped and stay in the queue.\n"
        "- An item with an error stays in the queue and the next items are still published.\n"
        "- The run pauses only if five items in a row fail, or if the master sheet changes.\n"
        f"- Expected time: roughly {duration_label(count * 10)} to {duration_label(count * 30)}."
    )
    if not platforms:
        st.caption("Choose at least one aggregator to continue.")
        return
    token = hashlib.sha256(
        "|".join([*platforms, *(review_key(rec) for rec in chosen)]).encode("utf-8")
    ).hexdigest()[:16]
    confirmed = st.checkbox(
        f"Add the missing approved warnings to these {count:,} items on {', '.join(platforms)}, "
        "without showing me each change first.",
        key=f"bulk_confirm_{token}",
    )
    if st.button(
        f"Publish {count:,} items in the background (LIVE)", key="bulk_start", type="primary",
        use_container_width=True, disabled=not (ready and confirmed),
    ):
        try:
            started = start_bulk_run(browser, operator_id, chosen, platforms)
        except Exception as exc:
            st.error(f"The background run could not start: {str(exc)[:300]}")
            return
        if not started:
            st.error("The background run could not start because someone else holds the UrbanPiper browser.")
            return
        for rec in chosen:
            stable_key = hashlib.sha256(review_key(rec).encode("utf-8")).hexdigest()[:16]
            st.session_state[f"publish_queue_select_{stable_key}"] = False
        for key in ("publish_table", "batch_review", "publish_banner", "master_sheet_message"):
            st.session_state.pop(key, None)
        st.rerun()


def save_atlas_matches(confirmed, reviewer) -> bool:
    """Record that a person confirmed which Atlas entry each approved item is."""
    known = bulk_state()["mismatches"]
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = []
    for rec in confirmed:
        key, match = review_key(rec), known[review_key(rec)]
        base = dict(st.session_state["review_decisions"].get(key, {}))
        note = (
            f"Atlas match confirmed by {reviewer}: '{match['names'][0]}' ({match['plu']}) is the same product as "
            f"'{rec['item']}' ({rec['plu']})."
        )
        entries.append({
            "key": key,
            "payload": {
                **base,
                "approved_target_name": match["names"][0],
                "approved_target_plu": match["plu"],
                "human_identity_verified": True,
                "identity_confirmed_by": reviewer,
                "identity_confirmed_at": now,
                "approval_mode": "Atlas name or PLU matched by reviewer",
                "notes": " ".join(part for part in (base.get("notes"), note) if part),
            },
            "record": rec,
            "source_label": source_label,
            "workbook_fingerprint": workbook_fingerprint,
            "prior_decision": "Approved for mapping",
        })
    if not approval_store.save_decisions(entries).get("audit_logged"):
        return False
    for entry in entries:
        st.session_state["review_decisions"][entry["key"]] = entry["payload"]
        known.pop(entry["key"], None)
    return True


APPROVAL_REMOVED = "Approval removed — review again"
RETURNED_TO_REVIEW = "Released from hold — review again"
RETURNABLE_DECISIONS = ("Held — awaiting PLU", "Rejected — do not publish", "Confirmed recipe-builder only")


def reusable_note(saved: dict) -> str:
    """Return the saved note, unless it only explains an earlier removal, rejection or return."""
    ended = (APPROVAL_REMOVED, RETURNED_TO_REVIEW, "Rejected — do not publish")
    return "" if saved.get("decision") in ended else saved.get("notes", "")


def remove_approvals(chosen, reviewer, reason) -> bool:
    """Withdraw the approval of queued items; Atlas is not touched and the history is kept."""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    note = f"Approval removed by {reviewer} before publishing." + (f" Reason: {reason}" if reason else "")
    entries = [{
        "key": review_key(rec),
        "payload": {
            "decision": APPROVAL_REMOVED,
            "reviewer": reviewer,
            "reviewed_at": now,
            "notes": note,
            "approval_mode": "Removed from the publish queue",
        },
        "record": rec,
        "source_label": source_label,
        "workbook_fingerprint": workbook_fingerprint,
        "prior_decision": "Approved for mapping",
    } for rec in chosen]
    if not approval_store.save_decisions(entries).get("audit_logged"):
        return False
    for entry in entries:
        key = entry["key"]
        stable_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        st.session_state["review_decisions"][key] = entry["payload"]
        st.session_state[f"publish_queue_select_{stable_key}"] = False
        for prefix in ("row_select_", "row_decision_", "row_note_"):
            st.session_state.pop(f"{prefix}{key}", None)
        st.session_state.get("publish_requeued", set()).discard(key)
        bulk_state()["mismatches"].pop(key, None)
    for state_key in ("publish_table", "review_table", "batch_review"):
        st.session_state.pop(state_key, None)
    return True


def show_remove_approval(chosen) -> None:
    """Ask who removes the approval of the ticked items, then remove it."""
    with st.popover(
        f"Remove approval ({len(chosen):,})" if chosen else "Remove approval",
        disabled=not chosen or approval_store is None, use_container_width=True,
    ):
        names = [rec["item"] for rec in chosen]
        st.markdown(f"**Remove the approval of {len(chosen):,} item(s)?**")
        st.caption(
            ", ".join(names[:8]) + (f" and {len(names) - 8:,} more" if len(names) > 8 else "")
            + ". They leave this queue and go back to Decisions. Nothing changes in UrbanPiper."
        )
        reviewer = st.text_input("Your name", key="remove_approval_reviewer").strip()
        reason = st.text_input("Reason (optional)", key="remove_approval_reason").strip()
        if st.button(
            f"Remove {len(chosen):,} approval(s)", key="remove_approval_confirm", type="primary",
            use_container_width=True, disabled=not reviewer,
        ):
            try:
                with st.spinner("Saving in the register…"):
                    removed = remove_approvals(chosen, reviewer, reason)
            except Exception:
                removed = False
            if removed:
                st.toast(f"Approval removed from {len(chosen):,} item(s). They are back in Decisions.", icon="↩️")
                st.rerun()
            st.error("The register could not confirm this. Refresh approvals and check before trying again.")


AGGREGATORS = ("Deliveroo", "Just Eat", "Uber Eats")


def allergen_names(tags) -> str:
    """Turn platform tags such as allergen-CELERY and allergy-celery into one plain name."""
    names = dict.fromkeys(str(tag).split("-", 1)[-1].replace("_", " ").casefold().capitalize() for tag in tags)
    return ", ".join(names)


def queue_for_removal(keys) -> None:
    """Put the items back in the queue as the only ticked ones, ready for the reviewed flow."""
    for state_key in list(st.session_state):
        if str(state_key).startswith("publish_queue_select_"):
            st.session_state[state_key] = False
    st.session_state.setdefault("publish_requeued", set()).update(keys)
    for key in keys:
        stable_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        st.session_state[f"publish_queue_select_{stable_key}"] = True
    # Filters could hide the items that were just added.
    st.session_state["publish_item_type"], st.session_state["publish_brand"] = "All", "All brands"
    st.session_state["publish_search"] = ""
    # Start with the aggregators these items were last checked for.
    used = {
        platform for key in keys
        for platform in st.session_state["review_decisions"].get(key, {}).get("urbanpiper_aggregator_scope") or []
    }
    st.session_state["batch_publish_platforms"] = [p for p in AGGREGATORS if p in used] or list(AGGREGATORS)
    for state_key in ("publish_table", "batch_review"):
        st.session_state.pop(state_key, None)


def keep_warnings_reviewed(keys, records_by_key, reviewer) -> bool:
    """Record that a person decided to keep these extra warnings; Atlas is not touched."""
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    entries = []
    for key in keys:
        base = dict(st.session_state["review_decisions"].get(key, {}))
        held = list(base.get("urbanpiper_removals_held") or [])
        entries.append({
            "key": key,
            "payload": {
                **base,
                "kept_warnings_reviewed": held,
                "kept_warnings_reviewed_by": reviewer,
                "kept_warnings_reviewed_at": now,
                "approval_mode": f"Extra warnings kept after review by {reviewer}",
            },
            "record": records_by_key[key],
            "source_label": source_label,
            "workbook_fingerprint": workbook_fingerprint,
            "prior_decision": base.get("decision", ""),
        })
    if not approval_store.save_decisions(entries).get("audit_logged"):
        return False
    for entry in entries:
        st.session_state["review_decisions"][entry["key"]] = entry["payload"]
    return True


def show_kept_warnings(completed_records) -> None:
    """List live items with allergens the master sheet does not have, for removal or a decision to keep them."""
    kept, reviewed = [], []
    for rec in completed_records:
        saved = st.session_state["review_decisions"].get(review_key(rec), {})
        held = saved.get("urbanpiper_removals_held")
        if held:
            # A later check that finds another extra warning brings the item back.
            done = set(held) <= set(saved.get("kept_warnings_reviewed") or [])
            (reviewed if done else kept).append((review_key(rec), rec, held))
    if not kept and not reviewed:
        return
    with st.expander(f"⚠️ Extra warnings kept · {len(kept):,}"):
        st.caption(
            "Atlas shows these allergens but the master sheet does not. Check the recipe and supplier labels first. "
            f"**To delete a warning:** tick up to {MAX_ITEMS_PER_RUN} items and put them back in the queue, where you "
            "confirm each removal. **To keep the warnings:** tick any number and remove them from this list."
        )
        if reviewed and st.toggle(f"Show {len(reviewed):,} already reviewed", key="kept_warnings_show_reviewed"):
            kept = kept + reviewed
        if not kept:
            st.caption("Nothing left to review.")
            return
        keys = [key for key, _rec, _held in kept]
        version = hashlib.sha256("|".join(keys).encode("utf-8")).hexdigest()[:12]

        def tick_kept(count):
            draws = st.session_state.get("kept_warnings_ticks", {}).get("draws", 0) + 1
            st.session_state["kept_warnings_ticks"] = {"version": version, "count": count, "draws": draws}

        # A button press redraws the table with its new starting ticks.
        ticks = st.session_state.get("kept_warnings_ticks", {})
        start = ticks.get("count", 0) if ticks.get("version") == version else 0
        _space, first_col, all_col, none_col = st.columns([1.7, 1.3, 1.3, 1.3])
        if len(kept) > MAX_ITEMS_PER_RUN:
            first_col.button(
                f"Select first {MAX_ITEMS_PER_RUN}", key="kept_warnings_first",
                on_click=tick_kept, args=(MAX_ITEMS_PER_RUN,), use_container_width=True,
            )
        all_col.button(
            f"Select all ({len(kept)})", key="kept_warnings_all",
            on_click=tick_kept, args=(len(kept),), use_container_width=True,
        )
        none_col.button(
            "Clear selection", key="kept_warnings_none", on_click=tick_kept, args=(0,), use_container_width=True
        )
        edited = st.data_editor(
            [{
                "Tick": position < start,
                "Item": rec["item"],
                "Extra warnings in Atlas": allergen_names(held),
                "Allergens in master sheet": ", ".join(rec.get("allergens_present", [])) or "None identified",
                "PLU": live_identity(rec)[0],
                "Menu tab": rec["brand_tab"],
                "Tags": ", ".join(held),
            } for position, (_key, rec, held) in enumerate(kept)],
            key=f"kept_warnings_{version}_{ticks.get('draws', 0)}", hide_index=True, num_rows="fixed", use_container_width=True,
            height=min(40 + 35 * len(kept), 390),
            disabled=["Item", "Extra warnings in Atlas", "Allergens in master sheet", "PLU", "Menu tab", "Tags"],
            column_config={"Tick": st.column_config.CheckboxColumn("Tick", width="small", pinned=True)},
        )
        chosen = [key for (key, _rec, _held), row in zip(kept, edited) if row["Tick"]]
        too_many = len(chosen) > MAX_ITEMS_PER_RUN
        requeue_col, keep_col = st.columns(2)
        requeue_col.button(
            f"Put {len(chosen)} back in the queue to remove warnings", key="kept_warnings_requeue", type="primary",
            on_click=queue_for_removal, args=(chosen,), disabled=not chosen or too_many, use_container_width=True,
            help=f"At most {MAX_ITEMS_PER_RUN} at a time, because each removal is confirmed one by one.",
        )
        if too_many:
            requeue_col.caption(f"Tick at most {MAX_ITEMS_PER_RUN} to delete warnings.")
        with keep_col.popover(
            f"Keep warnings and remove {len(chosen)} from this list", disabled=not chosen or approval_store is None,
            use_container_width=True,
        ):
            st.markdown(f"**Remove {len(chosen)} item(s) from this list?**")
            st.caption("The warnings stay live in UrbanPiper. An item returns only if a new extra warning appears.")
            reviewer = st.text_input("Your name", key="kept_warnings_reviewer").strip()
            if st.button(
                "Keep the warnings", key="kept_warnings_keep", type="primary", use_container_width=True,
                disabled=not reviewer,
            ):
                try:
                    saved = keep_warnings_reviewed(chosen, {key: rec for key, rec, _held in kept}, reviewer)
                except Exception:
                    saved = False
                if saved:
                    st.session_state.pop("kept_warnings_ticks", None)
                    st.toast(f"{len(chosen)} item(s) removed from the list. Their warnings stay live.", icon="✅")
                    st.rerun()
                st.error("The register could not confirm this. Refresh approvals and check before trying again.")


def show_atlas_matching(to_match, browser, can_search) -> None:
    """Let a person confirm items whose name or PLU differs between the sheet and Atlas."""
    known = bulk_state()["mismatches"]
    st.markdown(f"##### Match with Atlas · {len(to_match)}")
    st.caption(
        "These items stay in the queue, but are not published until a person confirms which Atlas entry is the same product."
    )
    by_name = {}
    for rec in all_records:
        for name in {rec["item"], rec.get("middleware_name") or rec["item"]}:
            by_name.setdefault((rec["item_type"], " ".join(str(name).split()).casefold()), set()).add(rec["plu"])

    ready, repeated, missing = [], [], []
    for rec in to_match:
        names = known[review_key(rec)]["names"]
        (ready if len(names) == 1 else repeated if names else missing).append(rec)

    if ready:
        rows = []
        for rec in ready:
            match = known[review_key(rec)]
            others = by_name.get(
                (rec["item_type"], " ".join(match["names"][0].split()).casefold()), set()
            ) - {rec["plu"], match["plu"]}
            rows.append({
                "Same product": False,
                "Name in master sheet": rec["item"],
                "Name in Atlas": match["names"][0],
                "PLU in sheet": rec["plu"],
                "PLU in Atlas": match["plu"],
                "Menu tab": rec["brand_tab"],
                "Allergens to publish": ", ".join(rec.get("allergens_present", [])) or "None identified",
                "Warning": f"Another sheet item has this name: {', '.join(sorted(filter(None, others)))}" if others else "",
            })
        version = hashlib.sha256(
            json.dumps([[r["Name in master sheet"], r["Name in Atlas"], r["PLU in Atlas"]] for r in rows]).encode()
        ).hexdigest()[:12]
        edited = st.data_editor(
            rows, key=f"atlas_match_{version}", hide_index=True, num_rows="fixed", use_container_width=True,
            height=min(40 + 35 * len(rows), 390),
            disabled=[column for column in rows[0] if column != "Same product"],
            column_config={"Same product": st.column_config.CheckboxColumn("Same product", width="medium")},
        )
        confirmed = [rec for rec, row in zip(ready, edited) if row["Same product"]]
        who_col, save_col = st.columns([2, 2], vertical_alignment="bottom")
        reviewer = who_col.text_input("Your name", key="atlas_match_reviewer").strip()
        if save_col.button(
            f"Confirm {len(confirmed)} as the same product", key="atlas_match_save", type="primary",
            use_container_width=True, disabled=not (confirmed and reviewer and approval_store is not None),
        ):
            try:
                saved = save_atlas_matches(confirmed, reviewer)
            except Exception:
                saved = False
            if saved:
                st.session_state.pop("publish_table", None)
                st.session_state.pop("batch_review", None)
                st.toast(f"{len(confirmed)} item(s) matched. They are ready to publish in the queue.", icon="✅")
                st.rerun()
            st.error("The match could not be saved in the register. Nothing was changed. Try again in a minute.")

    if repeated:
        st.warning(
            "Atlas has more than one entry with the same PLU. Correct this in Atlas first: "
            + "; ".join(f"{known[review_key(r)]['plu']}: {', '.join(known[review_key(r)]['names'])}" for r in repeated[:10])
        )
    if missing:
        with st.expander(f"PLU not found in Atlas · {len(missing)}", expanded=len(missing) <= 3):
            st.caption("Copy the item's POS ID from Atlas. The app looks it up, then you confirm the product above.")
            labels = {review_key(rec): f"{rec['item']} · {rec['plu']} · {rec['brand_tab']}" for rec in missing}
            item_col, plu_col, find_col = st.columns([2.4, 1.3, 1], vertical_alignment="bottom")
            chosen = item_col.selectbox("Item", list(labels), format_func=labels.get, key="atlas_missing_item")
            new_plu = plu_col.text_input("POS ID in Atlas", key="atlas_missing_plu").strip()
            if find_col.button(
                "Find in Atlas", key="atlas_missing_find", use_container_width=True, disabled=not (new_plu and can_search)
            ):
                rec = next(r for r in missing if review_key(r) == chosen)
                owner = next((r for r in all_records if str(r["plu"]).casefold() == new_plu.casefold()), None)
                if owner is not None:
                    st.error(f"{new_plu} belongs to {owner['item']} ({owner['brand_tab']}) in the master sheet, so it cannot be used here.")
                else:
                    names = []
                    try:
                        with st.spinner("Looking it up in Atlas…"):
                            browser.search_and_open_item(new_plu, live_identity(rec)[1], rec["item_type"])
                        names = [live_identity(rec)[1]]
                    except AtlasMatchError as exc:
                        names = exc.same_plu_names
                    except Exception as exc:
                        st.error(str(exc)[:300])
                    if names:
                        known[chosen] = {"names": names, "plu": new_plu}
                        st.rerun()
                    else:
                        st.warning(f"Atlas has no {rec['item_type'].lower()} with POS ID {new_plu}.")
            if not can_search:
                st.caption("Connect UrbanPiper above to look items up.")


def duration_label(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes} min" if minutes < 60 else f"{minutes // 60} h {minutes % 60:02d} min"


@st.fragment(run_every=3)
def show_bulk_progress(run) -> None:
    state = run.snapshot()
    if not state["active"]:
        st.rerun()
    results = state["results"]
    published = sum(r["outcome"] == "published" for r in results)
    correct = sum(r["outcome"] == "already_correct" for r in results)
    left = f" · about {duration_label(state['seconds_left'])} left" if state["seconds_left"] else ""
    st.markdown(f"##### Publishing in the background · {state['done']} of {state['total']}")
    st.progress(
        state["done"] / state["total"],
        text=(f"Now: {state['current']}{left}" if state["current"] else f"Starting…{left}"),
    )
    st.markdown(
        f"**{published}** updated · **{correct}** already correct · "
        f"**{len(results) - published - correct}** not published"
    )
    if st.button(
        "Pausing after this item…" if state["pausing"] else "Pause", key="bulk_pause", disabled=state["pausing"]
    ):
        run.pause()
        st.rerun(scope="fragment")
    st.caption(
        "You can close this tab or use other pages; the run continues on the app's server. "
        "Do not reboot the app, and on your own computer keep it awake. "
        f"Started {state['started_at'].astimezone(ZoneInfo('Europe/London')).strftime('%d %b, %H:%M')} UK time. "
        "Only one person can use the UrbanPiper browser at a time."
    )


def show_bulk_summary(run) -> None:
    """Show how the last background run ended until someone dismisses it."""
    state = run.snapshot()
    results = state["results"]
    done = [r for r in results if r["outcome"] in ("published", "already_correct")]
    check = [r for r in results if r["outcome"] == "check"]
    skipped = [r for r in results if r["outcome"] == "not_changed"]
    kept = [r for r in done if r.get("held")]
    updated = sum(r["outcome"] == "published" for r in done)
    headline = (
        f"**Background run: {len(done)} of {state['total']} completed** · {updated} updated, "
        f"{len(done) - updated} already correct, {len(skipped) + len(check)} not published"
        + (f", {len(state['remaining_keys'])} not started" if state["remaining_keys"] else "")
    )
    (st.success if len(done) == state["total"] else st.warning)(headline)
    if state["stopped_because"]:
        st.info(state["stopped_because"])
    unmatched = sum("same_plu_names" in r for r in skipped)
    if unmatched:
        st.info(
            f"{unmatched} item(s) have a different name or PLU in Atlas. Confirm them under **Match with Atlas** "
            "below the queue, then publish them again."
        )
    if check:
        st.error(
            "**Check these in Atlas now:**\n\n" + "\n".join(f"- **{r['item']}** ({r['plu']}): {r['detail']}" for r in check),
            icon="🚨",
        )
    if state["note_message"]:
        st.warning(state["note_message"])
    if skipped:
        with st.expander(f"Not published · {len(skipped)} (their live tags were not changed)"):
            st.dataframe(
                [{"Item": r["item"], "PLU": r["plu"], "Reason": r["detail"]} for r in skipped],
                hide_index=True, use_container_width=True,
            )
    if kept:
        st.caption(f"{len(kept)} item(s) kept extra warnings. See **Extra warnings kept** below the queue.")
    dismiss_col, resume_col, _space = st.columns([1, 2, 3])
    if dismiss_col.button("Dismiss", key="bulk_dismiss", use_container_width=True):
        bulk_state()["run"] = None
        st.rerun()
    if state["remaining_keys"] and resume_col.button(
        f"Select the {len(state['remaining_keys'])} not started", key="bulk_select_rest", use_container_width=True,
        help="Ticks them in the queue. Choose the aggregators and publish again to continue.",
    ):
        for key in state["remaining_keys"]:
            stable_key = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
            st.session_state[f"publish_queue_select_{stable_key}"] = True
        st.session_state.pop("publish_table", None)
        st.rerun()


if active_workspace == "Publish":
    st.markdown("#### Publish approved items")
    bulk_run = bulk_state()["run"]
    if bulk_run is not None:
        collect_mismatches(bulk_run)
        if bulk_run.active:
            show_bulk_progress(bulk_run)
            st.stop()
        show_bulk_summary(bulk_run)
    show_publish_banner()
    if st.session_state.get("master_sheet_message"):
        st.warning(st.session_state["master_sheet_message"])
    st.caption(
        "Final allergen approval happens once in Decisions · Review & Decide. "
        "Select an already-approved item here, confirm its aggregator scope, then publish."
    )

    st.caption(
        "Approval register: connected."
        if approval_storage_ready
        else "Approval register unavailable — live publishing is disabled."
    )
    if approval_storage_ready and st.button(
        "Refresh approvals",
        key="publish_refresh_approvals",
        help="Reload saved approvals from the Google Sheets register.",
    ):
        refresh_google_sheets_decisions()
        st.rerun()

    # The local Mac launcher explicitly enables local UrbanPiper actions.
    # In that mode, open a visible Chromium window on this computer. On
    # Streamlit Cloud, retain the hosted/headless browser and screenshot bridge.
    local_urbanpiper_mode = (
        os.environ.get("LKN_URBANPIPER_ENABLED", "").strip().casefold()
        in {"1", "true", "yes", "on"}
    )
    profile_dir = default_profile_dir(APP_DIR)
    hosted_browser = get_shared_urbanpiper_browser(
        str(profile_dir),
        hosted=not local_urbanpiper_mode,
    )
    operator_id = st.session_state.setdefault("hosted_publish_operator_id", uuid.uuid4().hex)
    operator_state = hosted_browser.operator_status(operator_id)
    operator_is_owner = operator_state == "owned"
    browser_connected = hosted_browser.connected
    browser_status = None

    st.markdown(
        "##### UrbanPiper · Local Chromium"
        if local_urbanpiper_mode
        else "##### UrbanPiper · Hosted Playwright"
    )
    status_col, connect_col, disconnect_col = st.columns([2.2, 1.3, 1])
    with status_col:
        if operator_state == "busy":
            st.warning("Another authorised reviewer is using the hosted UrbanPiper browser.")
        elif operator_is_owner and browser_connected:
            st.success(
                "Local Chromium is running · you hold the publish session"
                if local_urbanpiper_mode
                else "Hosted Playwright browser is running · you hold the publish session"
            )
        elif browser_connected:
            st.warning(
                "Local browser session is available to be claimed."
                if local_urbanpiper_mode
                else "Hosted browser is idle and available to be claimed."
            )
        else:
            st.warning(
                "Local Chromium is disconnected"
                if local_urbanpiper_mode
                else "Hosted Playwright browser is disconnected"
            )
    with connect_col:
        if operator_state == "available" and browser_connected:
            if st.button(
                "Take over idle session",
                key="hosted_up_takeover",
                type="primary",
                use_container_width=True,
            ):
                if hosted_browser.claim_operator(operator_id, current_page_open_check()):
                    st.rerun()
                else:
                    st.warning("Another reviewer has claimed the hosted browser.")
        elif st.button(
            "Connect UrbanPiper",
            key="hosted_up_connect",
            type="primary",
            use_container_width=True,
            disabled=operator_state == "busy" or browser_connected,
        ):
            if not hosted_browser.claim_operator(operator_id, current_page_open_check()):
                st.warning("Another reviewer is using the hosted browser. Try again when they disconnect.")
            else:
                try:
                    with st.spinner(
                        "Starting a visible Chromium window on this Mac…"
                        if local_urbanpiper_mode
                        else "Starting Chromium on the hosted app server…"
                    ):
                        hosted_browser.open(visible=local_urbanpiper_mode)
                    st.session_state.pop("hosted_up_auto_continued", None)
                    st.session_state["show_hosted_up_login_dialog"] = not local_urbanpiper_mode
                    st.rerun()
                except Exception as exc:
                    hosted_browser.release_operator(operator_id)
                    st.error(f"Hosted browser could not start: {exc}")
    with disconnect_col:
        if st.button(
            "Disconnect",
            key="hosted_up_disconnect",
            use_container_width=True,
            disabled=not browser_connected or not operator_is_owner,
        ):
            hosted_browser.close()
            hosted_browser.release_operator(operator_id)
            st.session_state["show_hosted_up_login_dialog"] = False
            for key in (
                "hosted_publish_inspected_key",
                "hosted_publish_current_tags",
                "hosted_publish_inspection_error",
            ):
                st.session_state.pop(key, None)
            st.rerun()

    if browser_connected and operator_is_owner:
        try:
            browser_status = hosted_browser.page_status()
            if local_urbanpiper_mode:
                st.caption("UrbanPiper is running in a separate Chromium window on this Mac.")
                if browser_status.get("items_page_ready"):
                    st.session_state["show_hosted_up_login_dialog"] = False
                    st.success("Atlas → Menu → Items is open and ready.")
                else:
                    if browser_status.get("human_verification_required"):
                        st.warning("Complete the security check manually in the separate Chromium window.")
                    elif browser_status.get("businesses_loading"):
                        st.info("UrbanPiper is loading your businesses. Wait for the list to appear in Chromium.")
                    elif not browser_status.get("authenticated"):
                        st.info("Sign in to UrbanPiper in the separate Chromium window, including OTP/CAPTCHA if requested.")
                    else:
                        st.info("Sign-in is complete. Continue through Lean Kitchen Network → Atlas → Menu → Items.")
                    can_continue = bool(
                        browser_status.get("authenticated")
                        or browser_status.get("business_selector_visible")
                        or browser_status.get("atlas_workspace_open")
                        or browser_status.get("atlas_launch_pending")
                    ) and not browser_status.get("businesses_loading")
                    if st.button(
                        "Continue to Atlas → Menu → Items",
                        key="local_up_continue_to_items",
                        type="primary",
                        use_container_width=True,
                        disabled=not can_continue,
                    ):
                        try:
                            with st.spinner("Opening Lean Kitchen Network → Atlas → Menu → Items…"):
                                advanced = hosted_browser.continue_to_atlas_items()
                            if advanced.get("items_page_ready"):
                                st.success("Atlas Items page is ready.")
                            st.rerun()
                        except UrbanPiperConnectionError as exc:
                            st.warning(str(exc))
                    if st.button(
                        "Check UrbanPiper sign-in",
                        key="local_up_check_signin",
                        use_container_width=True,
                    ):
                        st.rerun()
            else:
                if browser_status.get("items_page_ready"):
                    st.session_state["show_hosted_up_login_dialog"] = False
                    st.success("UrbanPiper Atlas Items page detected on the hosted browser.")
                    st.caption("The browser and authenticated session are running on the Streamlit server.")
                    if st.button(
                        "Reopen last-used Atlas Items page",
                        key="hosted_up_reopen_items",
                        use_container_width=False,
                    ):
                        try:
                            hosted_browser.open_items_page()
                            st.rerun()
                        except UrbanPiperConnectionError as exc:
                            st.warning(str(exc))
                else:
                    if browser_status.get("authenticated"):
                        st.warning("UrbanPiper sign-in is complete, but Atlas Items is not ready.")
                        if browser_status.get("businesses_loading"):
                            st.caption("UrbanPiper is still loading the business list. Use Refresh UrbanPiper in the authorisation window.")
                        else:
                            st.caption("The hosted session is signed in. Continue the secure authorisation flow or retry the UrbanPiper page.")
                    else:
                        st.warning("Complete UrbanPiper authorisation in the secure pop-up.")
                    if st.button(
                        "Open authorisation window",
                        key="hosted_up_open_login_dialog",
                        type="primary",
                        use_container_width=False,
                    ):
                        st.session_state["show_hosted_up_login_dialog"] = True
                        st.rerun()
                    if st.session_state.get("show_hosted_up_login_dialog", True):
                        show_hosted_urbanpiper_login_dialog(hosted_browser)
        except Exception as exc:
            st.error(
                ("Local UrbanPiper browser check failed: " if local_urbanpiper_mode else "Hosted UrbanPiper browser check failed: ")
                + str(exc)
            )
    elif browser_connected and operator_state == "busy":
        st.info(
            "The local UrbanPiper browser is in use by another session."
            if local_urbanpiper_mode
            else "Only one person can publish at a time. If you refreshed or reopened this page, the lock is probably "
            "yours: close your other tabs of this app, wait 10 seconds and check again. Otherwise ask your team who is publishing."
        )
        if st.button("Check again", key="hosted_up_recheck_lock"):
            st.rerun()

    st.markdown("---")

    # Only saved, final-approved, source-validated, unique direct-PLU records
    # enter the publish queue. There is no second approval and no brand selector.
    requeued_keys = st.session_state.setdefault("publish_requeued", set())
    verified_records = [
        rec for rec in records
        if is_eligible_approved_urbanpiper_item(rec)
        and rec.get("urbanpiper_update_status") == "Verified"
    ]
    already_verified = [rec for rec in verified_records if review_key(rec) not in requeued_keys]
    publish_candidates = approved_items_ready_to_publish(records) + [
        rec for rec in verified_records if review_key(rec) in requeued_keys
    ]
    # Clear stale tick-boxes for products that have left the pending queue.
    for verified_record in already_verified:
        verified_key = hashlib.sha256(
            review_key(verified_record).encode("utf-8")
        ).hexdigest()[:16]
        st.session_state[f"publish_queue_select_{verified_key}"] = False

    total_col, verified_col, awaiting_col = st.columns(3)
    total_col.metric("Ready to publish", len(publish_candidates))
    verified_col.metric("Already verified", len(already_verified))
    awaiting_col.metric("Pending live update", len(publish_candidates))

    st.markdown("##### Approved publish queue")
    st.caption(
        "Only items with saved final approval, validated allergen data and an exact direct PLU are listed. "
        f"Tick up to {MAX_ITEMS_PER_RUN} items to review every change first; tick more to publish them in the background."
    )

    mismatches = bulk_state()["mismatches"]

    def publish_select_key(key):
        return f"publish_queue_select_{hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]}"

    def queue_status(rec):
        mismatch = mismatches.get(review_key(rec))
        if mismatch:
            return "Confirm match below" if mismatch["names"] else "PLU not found in Atlas"
        status = str(rec.get("urbanpiper_update_status") or "")
        return (
            "Verified in Atlas" if status == "Verified"
            else "Needs manual verification" if status.startswith("Not verified")
            else "Incomplete — review required" if status.startswith("Incomplete")
            else "Approved · not published"
        )

    def set_publish_ticks(keys, ticked):
        for key in keys:
            st.session_state[publish_select_key(key)] = ticked
        st.session_state.pop("publish_table", None)

    def store_publish_ticks(editor_key, keys):
        for position, changes in st.session_state[editor_key]["edited_rows"].items():
            if "Tick" in changes:
                st.session_state[publish_select_key(keys[int(position)])] = bool(changes["Tick"])

    type_col, brand_col, search_col = st.columns([1.5, 1.2, 1.8], vertical_alignment="bottom")
    publish_type = type_col.radio(
        "Workflow",
        options=["All", "Product", "Modifier"],
        format_func=lambda kind: kind if kind == "All" else kind + "s",
        horizontal=True,
        key="publish_item_type",
        help="Products are updated in Atlas → Menu → Items. Modifiers are updated in Atlas → Menu → Modifiers, matched by POS ID.",
    )
    queue_brands = sorted({brand_family(rec["brand_tab"]) for rec in publish_candidates})
    if st.session_state.get("publish_brand", "All brands") not in ["All brands", *queue_brands]:
        st.session_state["publish_brand"] = "All brands"
    publish_brand = brand_col.selectbox("Brand", ["All brands", *queue_brands], key="publish_brand")
    publish_search = search_col.text_input(
        "Search the queue", placeholder="Item name, PLU or menu…", key="publish_search"
    ).strip().casefold()
    shown_candidates = [
        rec for rec in publish_candidates
        if publish_type in ("All", rec["item_type"])
        and publish_brand in ("All brands", brand_family(rec["brand_tab"]))
        and publish_search in f"{rec['item']} {live_identity(rec)[0]} {rec['brand_tab']}".casefold()
    ]

    selected_publish_records = []
    if not publish_candidates:
        st.info("Nothing here is currently eligible for publishing. Approve items in Decisions first.")
    elif not shown_candidates:
        st.info("No queued items match. Change the filters or clear the search.")
    if shown_candidates:
        shown_keys = [review_key(rec) for rec in shown_candidates]
        shown_statuses = [queue_status(rec) for rec in shown_candidates]
        count_col, tick_col, untick_col, remove_col = st.columns([2.2, 1.2, 1.2, 1.5], vertical_alignment="bottom")
        count_col.caption(f"Showing {len(shown_candidates):,} of {len(publish_candidates):,} items in the queue.")
        with remove_col:
            show_remove_approval([
                rec for rec in publish_candidates if st.session_state.get(publish_select_key(review_key(rec)))
            ])
        tick_col.button(
            f"Select all ({len(shown_candidates):,})", key="publish_select_all",
            on_click=set_publish_ticks, args=(shown_keys, True), use_container_width=True,
        )
        untick_col.button(
            "Clear selection", key="publish_clear_selection", on_click=set_publish_ticks,
            args=([review_key(rec) for rec in publish_candidates], False), use_container_width=True,
        )
        table = st.session_state.get("publish_table")
        if table is None or table["keys"] != shown_keys or table["statuses"] != shown_statuses:
            st.session_state["publish_table_version"] = st.session_state.get("publish_table_version", 0) + 1
            table = st.session_state["publish_table"] = {
                "keys": shown_keys,
                "statuses": shown_statuses,
                "editor_key": f"publish_table_{st.session_state['publish_table_version']}",
                "rows": [{
                    "Tick": bool(st.session_state.get(publish_select_key(key))),
                    "Item": rec["item"],
                    "Menu tab": rec["brand_tab"],
                    "PLU": live_identity(rec)[0],
                    "Type": rec["item_type"],
                    "Approved by": rec.get("reviewer") or "—",
                    "Status": status,
                } for key, rec, status in zip(shown_keys, shown_candidates, shown_statuses)],
            }
        st.data_editor(
            table["rows"],
            key=table["editor_key"],
            on_change=store_publish_ticks,
            args=(table["editor_key"], shown_keys),
            hide_index=True,
            num_rows="fixed",
            use_container_width=True,
            height=min(40 + 35 * len(shown_candidates), 500),
            disabled=["Item", "Menu tab", "PLU", "Type", "Approved by", "Status"],
            column_config={
                "Tick": st.column_config.CheckboxColumn("Tick", width="small", pinned=True),
                "Item": st.column_config.TextColumn("Item", width="medium"),
            },
        )

    show_kept_warnings(already_verified)

    if publish_candidates:
        # Items ticked under another filter stay part of the selection.
        selected_publish_records = [
            rec for rec in publish_candidates if st.session_state.get(publish_select_key(review_key(rec)))
        ]
        to_match = [rec for rec in publish_candidates if review_key(rec) in mismatches]
        if to_match:
            show_atlas_matching(to_match, hosted_browser, bool(browser_status and browser_status.get("items_page_ready")))

        if selected_publish_records:
            st.markdown("---")
            st.markdown(f"##### Publish {len(selected_publish_records)} item(s)")
            in_background = len(selected_publish_records) > MAX_ITEMS_PER_RUN
            names = [rec["item"] for rec in selected_publish_records]
            st.caption(", ".join(names[:12]) + (f" and {len(names) - 12} more" if len(names) > 12 else ""))
            batch_ready = bool(
                hosted_browser.connected
                and operator_is_owner
                and browser_status
                and browser_status.get("items_page_ready")
            )
            if not batch_ready:
                st.info("Connect UrbanPiper above and open Atlas Items first.")
            st.session_state.setdefault("batch_publish_platforms", list(AGGREGATORS))
            batch_platforms = st.multiselect(
                "Aggregators to update",
                options=list(AGGREGATORS),
                key="batch_publish_platforms",
            )
            batch_keys = [review_key(rec) for rec in selected_publish_records]
            if in_background:
                show_background_start(
                    hosted_browser, operator_id, selected_publish_records, batch_platforms,
                    ready=batch_ready and approval_storage_ready and approval_store is not None,
                )
            elif st.button(
                "1 · Check selected items in Atlas (no changes)",
                key="batch_check",
                use_container_width=True,
                disabled=not batch_ready,
            ):
                reviewed = {}
                progress = st.progress(0.0)
                for position, rec in enumerate(selected_publish_records):
                    progress.progress(position / len(selected_publish_records), text=f"Reading {rec['item']}…")
                    try:
                        current = hosted_browser.search_and_open_item(*live_identity(rec), rec["item_type"])
                        reviewed[review_key(rec)] = {"tags": list(current["selected_tags"]), "error": ""}
                        mismatches.pop(review_key(rec), None)
                    except Exception as exc:
                        reviewed[review_key(rec)] = {"tags": [], "error": str(exc)}
                        if isinstance(exc, AtlasMatchError):
                            mismatches[review_key(rec)] = {
                                "names": exc.same_plu_names, "plu": live_identity(rec)[0],
                            }
                st.session_state["batch_review"] = reviewed
                st.session_state["batch_review_id"] = uuid.uuid4().hex
                st.session_state.pop("hosted_publish_inspected_key", None)
                st.session_state.pop("hosted_publish_current_tags", None)
                st.rerun()

            batch_review = st.session_state.get("batch_review") or {}
            if in_background:
                pass
            elif not all(key in batch_review for key in batch_keys):
                st.caption("Step 1 reads the live tags of every selected item, so you can review all changes first.")
            elif not batch_platforms:
                st.info("Choose at least one aggregator to see the changes.")
            else:
                # A new check, selection or aggregator choice always needs a new confirmation.
                review_token = hashlib.sha256(
                    "|".join([st.session_state["batch_review_id"], *batch_keys, *batch_platforms]).encode("utf-8")
                ).hexdigest()[:16]
                batch_jobs, comparison, held = [], [], []
                for rec, key in zip(selected_publish_records, batch_keys):
                    reviewed = batch_review[key]
                    if reviewed["error"]:
                        held.append(f"**{rec['item']}**: {reviewed['error'][:300]}")
                        continue
                    required = {
                        platform: rec.get("required_tags", {}).get(platform, [])
                        for platform in batch_platforms
                    }
                    diff = calculate_tag_diff(required, reviewed["tags"])
                    comparison.append({
                        "Item": rec["item"],
                        "Type": rec["item_type"],
                        "PLU": live_identity(rec)[0],
                        "ADD": ", ".join(tag for tag, _platform, _option in diff["add"]) or "—",
                        "REMOVE": ", ".join(diff["remove"]) or "—",
                    })
                    batch_jobs.append({
                        "key": key,
                        "record": rec,
                        "base": dict(st.session_state["review_decisions"].get(key, {})),
                        "platforms": list(batch_platforms),
                        "required": required,
                        "reviewed_tags": reviewed["tags"],
                        "remove": diff["remove"],
                    })
                if comparison:
                    st.dataframe(comparison, use_container_width=True, hide_index=True)
                if held:
                    st.warning(
                        "These items will be skipped and stay in the queue. If the name or PLU differs in Atlas, "
                        "use **Match with Atlas** above.\n\n" + "\n".join(f"- {line}" for line in held)
                    )
                removal_jobs = [job for job in batch_jobs if job["remove"]]
                if removal_jobs:
                    st.warning(
                        "**Removing an allergen warning can put a customer at risk.** Existing warnings stay live "
                        "unless you tick them below. Tick only after checking the recipe and supplier labels."
                    )
                for job in removal_jobs:
                    confirmed = st.checkbox(
                        f"Remove {', '.join(job['remove'])} from {job['record']['item']}: "
                        "I have checked that it is not an ingredient.",
                        key=f"batch_remove_{review_token}_{hashlib.sha256(job['key'].encode()).hexdigest()[:16]}",
                    )
                    job["held"] = [] if confirmed else job["remove"]
                    if not confirmed:
                        job["required"] = keep_existing_warnings(job["required"], job["remove"])
                removing = sum(bool(job["remove"]) and not job["held"] for job in removal_jobs)
                batch_confirmed = st.checkbox(
                    f"I have reviewed the changes above for {len(batch_jobs)} item(s) on {', '.join(batch_platforms)}. "
                    f"Warnings will be removed from {removing} item(s).",
                    key=f"batch_confirm_{review_token}_"
                    + "".join("0" if job["held"] else "1" for job in removal_jobs),
                    disabled=not batch_jobs,
                )
                if st.button(
                    f"2 · Publish {len(batch_jobs)} item(s) to UrbanPiper (LIVE)",
                    key="batch_publish_live",
                    type="primary",
                    use_container_width=True,
                    disabled=(
                        not batch_ready
                        or not approval_storage_ready
                        or approval_store is None
                        or not batch_jobs
                        or not batch_confirmed
                    ),
                ):
                    def persist_batch_result(job: dict, payload: dict) -> bool:
                        try:
                            saved = approval_store.save_decisions([{
                                "key": job["key"],
                                "payload": payload,
                                "record": job["record"],
                                "source_label": source_label,
                                "workbook_fingerprint": workbook_fingerprint,
                                "prior_decision": "Approved for mapping",
                            }])
                        except Exception:
                            return False
                        if saved.get("audit_logged"):
                            st.session_state["review_decisions"][job["key"]] = payload
                            st.session_state["publish_requeued"].discard(job["key"])
                        return bool(saved.get("audit_logged"))

                    progress = st.progress(0.0)
                    st.caption("Keep this tab open and do not refresh it until the run finishes.")
                    # Spent before the run starts, so an interrupted run cannot be repeated unreviewed.
                    st.session_state.pop("batch_review", None)
                    st.session_state["publish_banner"] = run_batch(
                        hosted_browser,
                        batch_jobs,
                        persist=persist_batch_result,
                        still_owner=lambda: hosted_browser.operator_status(operator_id) == "owned",
                        on_progress=lambda position, job: progress.progress(
                            position / len(batch_jobs),
                            text=f"Publishing {position + 1} of {len(batch_jobs)}: {job['record']['item']}…",
                        ),
                    )
                    finished = {
                        (r["plu"], r["item"]) for r in st.session_state["publish_banner"]
                        if r["outcome"] in ("published", "already_correct")
                    }
                    with st.spinner("Updating the master sheet…"):
                        st.session_state["master_sheet_message"] = save_master_sheet_notes([
                            (job["key"], job["record"], st.session_state["review_decisions"].get(job["key"], {}))
                            for job in batch_jobs
                            if (live_identity(job["record"])[0], job["record"]["item"]) in finished
                        ])
                    st.rerun()
        else:
            st.info("Tick approved items above to publish them.")

    if already_verified:
        show_completed = st.toggle(
            "Show completed items", key="show_completed",
            help="Completed items stay out of the queue. Open the list to search them or check one again.",
        )
        st.caption(f"✅ {len(already_verified)} completed")
        if show_completed:
            st.caption("Every required allergen tag was confirmed live in Atlas for the aggregators shown.")
            completed = []
            for rec in already_verified:
                key = review_key(rec)
                payload = st.session_state["review_decisions"].get(key, {})
                try:
                    finished_at = datetime.fromisoformat(str(payload.get("urbanpiper_last_readback_at")))
                except ValueError:
                    finished_at = None
                completed.append((finished_at, key, rec, payload))
            completed.sort(key=lambda row: row[0].timestamp() if row[0] else 0, reverse=True)

            period_col, find_col, sheet_col = st.columns([1.2, 2.4, 1.4], vertical_alignment="bottom")
            period = period_col.selectbox(
                "Completed in", ["Last 24 hours", "Last 7 days", "Any time"], key="completed_period"
            )
            find = find_col.text_input(
                "Find a completed item", placeholder="Item name, PLU or menu…", key="completed_search"
            ).strip().casefold()
            hours = {"Last 24 hours": 24, "Last 7 days": 168}.get(period)
            now = datetime.now().astimezone()
            listed = [
                row for row in completed
                if (hours is None or find or (row[0] and (now - row[0]).total_seconds() <= hours * 3600))
                and find in f"{row[2]['item']} {row[2]['plu']} {row[2]['brand_tab']}".casefold()
            ]
            noted = bulk_state()["noted"]
            unnoted = [
                (key, rec, payload) for _at, key, rec, payload in completed
                if publish_note(payload) not in (str(rec.get("middleware_action") or "").strip(), noted.get(key))
            ]
            if source_label == MASTER_SOURCE_LABEL and sheet_col.button(
                f"Update master sheet ({len(unnoted)})" if unnoted else "Master sheet up to date",
                key="update_master_sheet",
                disabled=not unnoted,
                use_container_width=True,
                help="Writes the result of each completed item in the Middleware action / mapping column.",
            ):
                with st.spinner("Updating the master sheet…"):
                    st.session_state["master_sheet_message"] = save_master_sheet_notes(unnoted)
                st.rerun()

            if listed:
                st.dataframe(
                    [{
                        "Item": rec["item"],
                        "PLU": live_identity(rec)[0],
                        "Menu tab": rec["brand_tab"],
                        "Type": rec["item_type"],
                        "Result": completion_label(payload),
                        "Aggregators": ", ".join(payload.get("urbanpiper_aggregator_scope") or []),
                        "Completed": at.astimezone(ZoneInfo("Europe/London")).strftime("%d %b %Y, %H:%M") if at else "—",
                        "Approved by": payload.get("reviewer", ""),
                    } for at, _key, rec, payload in listed],
                    use_container_width=True,
                    hide_index=True,
                    height=min(40 + 35 * len(listed), 390),
                )
                st.caption(f"Showing {len(listed)} of {len(completed)}. Times are UK time.")
            else:
                st.info("No completed items match. Choose a longer period or clear the search.")

            completed_names = {
                key: f"{rec['item']} · {live_identity(rec)[0]} · {rec['brand_tab']}" for _at, key, rec, _p in completed
            }

            def requeue_chosen():
                st.session_state["publish_requeued"].update(st.session_state["completed_requeue"])
                st.session_state["completed_requeue"] = []

            again_col, button_col = st.columns([3.6, 1.4], vertical_alignment="bottom")
            chosen_again = again_col.multiselect(
                "Check items again",
                list(completed_names),
                format_func=completed_names.get,
                key="completed_requeue",
                placeholder="Choose items to put back in the publish queue",
            )
            button_col.button(
                "Put back in the queue",
                key="completed_requeue_button",
                on_click=requeue_chosen,
                disabled=not chosen_again,
                use_container_width=True,
            )

    st.markdown("---")
    with st.expander("Publishing controls", expanded=False):
        st.markdown(
            "- Final allergen approval is saved once in Decisions · Review & Decide.\n"
            "- Hosted Playwright runs Chromium on the Streamlit server; it does not use the Mac's browser profile.\n"
            "- Complete the first UrbanPiper sign-in in the hosted browser screen. The hosted profile is then reused.\n"
            f"- Up to {MAX_ITEMS_PER_RUN} items are reviewed on screen before publishing. Larger selections run in the background and only add warnings. An item that needs checking is listed, and the other items continue.\n"
            "- The app verifies the exact PLU and item name, applies only the calculated allergen-tag difference, "
            "preserves unrelated tags, saves, reloads and records the outcome in the Google Sheets audit register."
        )

elif active_workspace == "Dashboard":
    st.markdown("#### Dashboard")
    st.caption("Workbook overview, brand performance and quick item lookup.")
    st.markdown("##### Item finder")
    dashboard_search = st.text_input(
        "Search across all brands",
        placeholder="Enter item name, PLU or middleware name…",
        key="dashboard_item_search",
    )
    dashboard_matches = records
    if dashboard_search.strip():
        dashboard_term = dashboard_search.casefold()
        dashboard_matches = [
            r for r in records
            if dashboard_term in " ".join((
                r["item"], r["plu"], r["target_plu"], r["middleware_name"],
                r["brand"], r["brand_tab"]
            )).casefold()
        ]
    st.caption(f"{len(dashboard_matches):,} matching items")
    if dashboard_search.strip():
        st.dataframe([{
            "Brand": r["brand"],
            "Workbook tab": r["brand_tab"],
            "Item": r["item"],
            "Type": r["item_type"],
            "PLU": r["plu"] or "—",
            "Status": r["sync_status"],
            "Allergens": ", ".join(r["allergens_present"]) or "None identified",
        } for r in dashboard_matches[:100]], use_container_width=True, hide_index=True, height=240)
    st.markdown("---")
    st.markdown("##### Whole-workbook summary")
    st.caption(
        "Only tabs selected under Workbook tab scope contribute to these totals. "
        "Approved Data and Rules are shared reference tabs. The workbook remains read-only."
    )
    summary_rows = [
        {"Control": "Allergen source validation passed", "Records": len(validated)},
        {"Control": "Allergen source validation blocked", "Records": len(source_blocked)},
        {"Control": "Eligible for UrbanPiper dry-run", "Records": len(ready)},
        {"Control": "Not an UrbanPiper target (QSR / recipe-builder only)", "Records": len(not_in_up)},
        {"Control": "UrbanPiper target mapping needs review", "Records": len(sync_review)},
    ]
    st.dataframe(summary_rows, use_container_width=True, hide_index=True)

    st.markdown("#### Brand-level summary")
    brand_summary_rows = []
    for brand in brand_options:
        brand_records = [r for r in records if brand_family(r["brand_tab"]) == brand]
        brand_summary_rows.append({
            "Brand": brand,
            "Workbook tabs": ", ".join(sorted({r["brand_tab"] for r in brand_records})),
            "Records": len(brand_records),
            "Validated": sum(r["source_validation_status"] == "Validated" for r in brand_records),
            "Blocked": sum(r["source_validation_status"] != "Validated" for r in brand_records),
            "Ready for UP dry-run": sum(r["sync_status"] == "Ready for dry-run" for r in brand_records),
            "Needs mapping review": sum(r["sync_status"] not in (
                "Ready for dry-run",
                "Not applicable — QSR is not an UrbanPiper target",
                "Not a live UrbanPiper item — recipe builder only",
                "Checked — awaiting approval",
                "Blocked by source validation",
                "Mapped — no repeat action required",
                "Rejected — do not publish",
            ) for r in brand_records),
            "Approved for mapping": sum(r["mapping_approval_status"] == "Approved for mapping" for r in brand_records),
        })
    st.dataframe(brand_summary_rows, use_container_width=True, hide_index=True)

    st.markdown("#### All records across the workbook")
    st.dataframe([{
        "Brand": r["brand"],
        "Workbook tab": r["brand_tab"],
        "Source validation": r["source_validation_status"],
        "UrbanPiper status": r["sync_status"],
        "Item": r["item"],
        "Type": r["item_type"],
        "PLU": r["plu"] or "—",
        "PLU classification": r["plu_status"],
        "Product/Modifier PLU check": r["plu_type_status"],
        "Allergens present": ", ".join(r["allergens_present"]) or "None identified in approved direct declarations",
        "Tag count": sum(len(v) for v in r["required_tags"].values()),
    } for r in records], use_container_width=True, hide_index=True, height=460)

elif active_workspace == "Review & Decide":
    st.markdown("#### Decisions · Review & Decide")
    st.caption("Submit checked items for approval, then use final approval to release them to Publish Items.")
    for message in st.session_state.pop("review_warnings", []):
        st.warning(message)
    for message in st.session_state.pop("review_success", []):
        st.success(message)

    filter_a, filter_b, filter_c = st.columns([1, 1.35, 1])
    review_brand_options = ["All brands"] + brand_options
    # Move existing sessions from the old first-brand default to the new global default.
    if st.session_state.get("review_brand_filter_version") != "all-brands-default-v1":
        st.session_state["selected_review_brand"] = "All brands"
        st.session_state["review_brand_filter_version"] = "all-brands-default-v1"
    if st.session_state.get("selected_review_brand") not in review_brand_options:
        st.session_state["selected_review_brand"] = "All brands"

    def show_all_items():
        """A newly chosen brand or menu starts with every one of its items."""
        st.session_state["review_queue_global"] = "All items"
        for state_key in list(st.session_state):
            if str(state_key).startswith(("review_search_", "review_type_")):
                del st.session_state[state_key]

    with filter_a:
        selected_review_brand = st.selectbox(
            "Brand", review_brand_options, index=0, key="selected_review_brand", on_change=show_all_items
        )
    all_brand_records = (
        list(records)
        if selected_review_brand == "All brands"
        else [r for r in records if brand_family(r["brand_tab"]) == selected_review_brand]
    )

    def needs_reviewer_action(rec):
        confirmed_scope = rec["review_decision"] in (
            "Confirmed live menu item", "Approved for mapping", "Confirmed recipe-builder only"
        )
        source_block = (
            rec["source_validation_status"] != "Validated"
            and rec["sync_status"] not in (
                "Not a live UrbanPiper item — recipe builder only", "On hold — awaiting PLU"
            )
            and rec["review_decision"] != "Rejected — do not publish"
        )
        mapping_block = (
            rec["base_sync_status"] not in (
                "Ready for dry-run", "Mapped — no repeat action required",
                "Not applicable — QSR is not an UrbanPiper target",
            )
            and rec["sync_status"] not in (
                "Not a live UrbanPiper item — recipe builder only",
                "Rejected — do not publish", "On hold — awaiting PLU",
            )
        )
        scope_pending = rec["platform_scope_review_required"] and not confirmed_scope
        return (
            (source_block or mapping_block or scope_pending)
            and rec["review_decision"] not in ("Checked — awaiting approval", "Held — awaiting PLU")
        )

    def is_ready_for_approval(rec):
        return (
            rec["base_sync_status"] in ("Ready for dry-run", "Mapped — no repeat action required")
            and rec["source_validation_status"] == "Validated"
            and not rec.get("missing_data")
            and rec.get("plu_type_valid") is True
            and not rec.get("duplicate_plu")
            and not rec.get("tag_mapping_reasons")
            and bool(str(rec.get("plu") or "").strip())
            and bool(str(rec.get("middleware_name") or rec.get("item") or "").strip())
            and not rec["platform_scope_review_required"]
            and rec["review_decision"] not in (
                "Checked — awaiting approval", "Approved for mapping",
                "Confirmed recipe-builder only", "Rejected — do not publish",
                "Held — awaiting PLU",
            )
        )

    def is_bulk_approval_eligible(rec):
        return (
            is_ready_for_approval(rec)
            and rec["source_validation_status"] == "Validated"
            and bool(str(rec.get("plu") or "").strip())
            and bool(str(rec.get("middleware_name") or rec.get("item") or "").strip())
            and not rec.get("missing_data")
            and not rec.get("tag_mapping_reasons")
            and not rec["platform_scope_review_required"]
        )

    def status_for_row(rec):
        if rec["mapping_approval_status"] == "Approved for mapping":
            return "Approved"
        if rec["review_decision"] == "Held — awaiting PLU":
            return "On hold (PLU)"
        if rec["review_decision"] == "Checked — awaiting approval":
            return "Awaiting approval"
        if rec["review_decision"] == "Rejected — do not publish":
            return "Rejected"
        if (
            not str(rec.get("plu") or "").strip()
            and rec["sync_status"] not in (
                "Not applicable — QSR is not an UrbanPiper target",
                "Not a live UrbanPiper item — recipe builder only",
            )
        ):
            return "Missing PLU — hold required"
        if needs_reviewer_action(rec):
            return "Needs review"
        if is_ready_for_approval(rec):
            return "Ready for approval"
        return rec["sync_status"]

    queue_options = [
        "Needs review", "Checked — awaiting approval", "Ready for approval",
        "On hold — awaiting PLU", "Approved", "Rejected", "All items",
    ]
    queue_key = "review_queue_global"
    if st.session_state.get("review_queue_default_version") != "all-items-default-v1":
        st.session_state[queue_key] = "All items"
        st.session_state["review_queue_default_version"] = "all-items-default-v1"
    shortcut = st.session_state.pop("queue_shortcut", None)
    if shortcut in queue_options:
        st.session_state[queue_key] = shortcut
    with filter_b:
        review_filter = st.selectbox("Show items", queue_options, index=0, key=queue_key)

    def record_matches_queue(rec):
        if review_filter == "Needs review":
            return needs_reviewer_action(rec)
        if review_filter == "Checked — awaiting approval":
            return rec["review_decision"] == "Checked — awaiting approval"
        if review_filter == "Ready for approval":
            return is_ready_for_approval(rec)
        if review_filter == "On hold — awaiting PLU":
            return rec["review_decision"] == "Held — awaiting PLU"
        if review_filter == "Approved":
            return rec["mapping_approval_status"] == "Approved for mapping"
        if review_filter == "Rejected":
            return rec["review_decision"] == "Rejected — do not publish"
        return True

    # Keep menu navigation independent of the selected decision queue. A menu
    # must remain selectable even when the current queue has no matching rows.
    brand_tab_options = sorted({
        item["tab"] for item in tab_metadata
        if selected_review_brand == "All brands"
        or brand_family(item["tab"]) == selected_review_brand
    })
    tab_choices = ["All tabs"] + brand_tab_options
    # Keep the selected menu when the reviewer switches brands or queue filters.
    tab_key = f"selected_review_tab_{selected_review_brand}"
    if st.session_state.get(tab_key) not in tab_choices:
        st.session_state[tab_key] = "All tabs"
    with filter_c:
        selected_review_tab = st.selectbox(
            "Menu / workbook tab",
            tab_choices,
            key=tab_key,
            on_change=show_all_items,
            disabled=not bool(brand_tab_options),
            help="Choosing a menu shows all of its items. Use Show items to narrow the list.",
        )

    brand_records = all_brand_records
    if selected_review_tab not in ("All tabs", "No items in this queue"):
        brand_records = [r for r in all_brand_records if r["brand_tab"] == selected_review_tab]
    visible_records = [r for r in brand_records if record_matches_queue(r)]

    needs_review_count = sum(needs_reviewer_action(r) for r in brand_records)
    ready_count = sum(is_ready_for_approval(r) for r in brand_records)
    awaiting_count = sum(r["review_decision"] == "Checked — awaiting approval" for r in brand_records)
    hold_count = sum(r["review_decision"] == "Held — awaiting PLU" for r in brand_records)
    approved_count = sum(r["mapping_approval_status"] == "Approved for mapping" for r in brand_records)
    rejected_count = sum(r["review_decision"] == "Rejected — do not publish" for r in brand_records)
    other_count = max(
        0,
        len(brand_records) - sum((
            needs_review_count, ready_count, awaiting_count, hold_count,
            approved_count, rejected_count,
        )),
    )
    kpi = st.columns(8)
    kpi[0].metric("Total items", len(brand_records))
    kpi[1].metric("Needs review", needs_review_count)
    kpi[2].metric("Ready for approval", ready_count)
    kpi[3].metric("Awaiting approval", awaiting_count)
    kpi[4].metric("On hold (PLU)", hold_count)
    kpi[5].metric("Approved", approved_count)
    kpi[6].metric("Rejected", rejected_count)
    kpi[7].metric("Other / non-target", other_count)
    st.caption(
        "Status totals follow the selected brand and workbook tab, not the Show items filter. "
        "Other / non-target includes records outside the six review states."
    )

    search_col, type_col = st.columns([3, 1])
    review_search_key = f"review_search_{selected_review_brand}_{selected_review_tab}"
    with search_col:
        search = st.text_input(
            "Search item",
            placeholder="Search item name or PLU…",
            key=review_search_key,
        )
    with type_col:
        item_type_filter = st.selectbox(
            "Item type", ["All item types", "Product", "Modifier"],
            key=f"review_type_{selected_review_brand}_{selected_review_tab}",
        )

    if search.strip():
        term = search.casefold()
        visible_records = [
            r for r in visible_records
            if term in " ".join((r["item"], r["plu"], r["middleware_name"], r["brand_tab"])).casefold()
        ]
    if item_type_filter != "All item types":
        visible_records = [r for r in visible_records if r["item_type"] == item_type_filter]

    if visible_records:
        def row_actions_for(rec):
            held = rec["review_decision"] == "Held — awaiting PLU"
            is_non_up_target = rec["sync_status"] in (
                "Not applicable — QSR is not an UrbanPiper target",
                "Not a live UrbanPiper item — recipe builder only",
            )
            has_direct_plu = bool(str(rec.get("plu") or "").strip())
            row_actions = (
                ["No change", "Return to review"]
                if rec["review_decision"] in (
                    "Confirmed recipe-builder only",
                    "Rejected — do not publish",
                ) else
                ["No change", "Keep on hold", "Return to review"]
                if held else
                ["No change", "Hold — awaiting PLU", "Reject"]
                if not has_direct_plu and not is_non_up_target else
                ["No change", "Submit for approval", "Approve tags", "Hold — awaiting PLU", "Reject"]
            )
            if (
                rec["platform_scope_review_required"]
                and rec["review_decision"] not in (
                    "Confirmed recipe-builder only",
                    "Rejected — do not publish",
                )
            ):
                row_actions.insert(1, "Confirm recipe-builder only")
            return row_actions

        def can_take_decision(rec, action):
            if action == "Approve tags":
                return rec["review_decision"] == "Checked — awaiting approval" or is_ready_for_approval(rec)
            return action in row_actions_for(rec)

        def redraw_review_table():
            st.session_state.pop("review_table", None)

        def tick_rows(keys, ticked):
            for key in keys:
                st.session_state[f"row_select_{key}"] = ticked
            redraw_review_table()

        def store_row_edits(keys, edits):
            for position, changes in edits.items():
                key = keys[position]
                for field, state_key in (("tick", "row_select_"), ("decision", "row_decision_"), ("note", "row_note_")):
                    if field in changes:
                        st.session_state[f"{state_key}{key}"] = changes[field]

        shown_keys = [review_key(rec) for rec in visible_records]
        shown_statuses = [status_for_row(rec) for rec in visible_records]
        count_col, tick_col, untick_col = st.columns([4, 1.2, 1.2], vertical_alignment="bottom")
        count_col.caption(
            f"Showing all {len(visible_records):,} matching items. Choose decisions in the rows, "
            "tick the items to action, then apply."
        )
        tick_col.button(
            f"Tick all ({len(visible_records):,})", key="review_tick_all",
            on_click=tick_rows, args=(shown_keys, True), use_container_width=True,
        )
        untick_col.button(
            "Untick all", key="review_untick_all",
            on_click=tick_rows, args=(shown_keys, False), use_container_width=True,
        )

        # The list keeps its own edits, so it is redrawn only when its rows change or a
        # button changes the ticks and decisions.
        table = st.session_state.get("review_table")
        if table is None or table["keys"] != shown_keys or table["statuses"] != shown_statuses:
            st.session_state["review_table_version"] = st.session_state.get("review_table_version", 0) + 1
            table = st.session_state["review_table"] = {
                "keys": shown_keys,
                "statuses": shown_statuses,
                "version": f"{uuid.uuid4().hex[:8]}-{st.session_state['review_table_version']}",
                "rows": [{
                    "item": rec["item"],
                    "tab": rec["brand_tab"],
                    "plu": rec["plu"] or "—",
                    "type": rec["item_type"],
                    "status": status,
                    "actions": row_actions_for(rec),
                    "note": reusable_note(st.session_state["review_decisions"].get(key, {})),
                } for key, rec, status in zip(shown_keys, visible_records, shown_statuses)],
            }
        current = {}
        for position, key in enumerate(shown_keys):
            state = {
                field: st.session_state[f"{prefix}{key}"]
                for field, prefix in (("tick", "row_select_"), ("decision", "row_decision_"), ("note", "row_note_"))
                if st.session_state.get(f"{prefix}{key}") or (field == "note" and f"{prefix}{key}" in st.session_state)
            }
            if state:
                current[str(position)] = state
        review_rows(
            table["rows"], current, table["version"],
            on_edit=lambda edits: store_row_edits(shown_keys, edits),
        )

        # Items selected under another brand, filter or search stay part of the selection.
        selected_records = []
        unavailable = []
        for rec in records:
            key = review_key(rec)
            action = st.session_state.get(f"row_decision_{key}", "No change")
            if action == "No change" and not st.session_state.get(f"row_select_{key}"):
                continue
            if action != "No change" and not can_take_decision(rec, action):
                unavailable.append(f"{rec['item']} ({status_for_row(rec)}): {action}")
                action = "No change"
            selected_records.append((rec, action))
        if unavailable:
            st.warning(
                "These decisions are not possible for the item's current status and will be ignored: "
                + "; ".join(unavailable[:5])
                + (f"; and {len(unavailable) - 5} more." if len(unavailable) > 5 else ".")
            )

        def set_selected_decisions(chosen):
            wanted = st.session_state["bulk_decision"]
            for rec, _action in chosen:
                if can_take_decision(rec, wanted):
                    st.session_state[f"row_decision_{review_key(rec)}"] = wanted
            st.session_state["bulk_decision"] = "Choose…"
            redraw_review_table()

        def clear_selected_rows(chosen):
            for rec, _action in chosen:
                st.session_state[f"row_select_{review_key(rec)}"] = False
                st.session_state[f"row_decision_{review_key(rec)}"] = "No change"
            redraw_review_table()

        bulk_note = ""
        if len(selected_records) > 1:
            st.markdown(f"##### {len(selected_records)} items selected")
            bulk_col, note_col, clear_col = st.columns([1.3, 2.2, .9], vertical_alignment="bottom")
            with bulk_col:
                st.selectbox(
                    "Set decision for all selected",
                    ["Choose…", "Submit for approval", "Approve tags", "Return to review", "Hold — awaiting PLU", "Reject"],
                    key="bulk_decision",
                    on_change=set_selected_decisions,
                    args=(selected_records,),
                )
            with note_col:
                bulk_note = st.text_input(
                    "Note for all selected",
                    key="bulk_note",
                    placeholder="Used for items without their own note",
                ).strip()
            with clear_col:
                st.button(
                    "Clear selection",
                    key="clear_selected_rows",
                    on_click=clear_selected_rows,
                    args=(selected_records,),
                    use_container_width=True,
                )

        reviewer_name = st.text_input(
            "Reviewer name",
            key="reviewer_batch",
            placeholder="Enter your name once for this review batch",
        )

        bulk_approval_confirmed = True
        if selected_records:
            if len(selected_records) > 1:
                st.dataframe(
                    [{
                        "Item": rec["item"],
                        "Tab": rec["brand_tab"],
                        "Type": rec["item_type"],
                        "PLU": rec["plu"] or "—",
                        "Decision": action,
                        "Allergens": ", ".join(rec.get("allergens_present", [])) or "None identified",
                        "Blockers": "; ".join(
                            list(rec.get("source_validation_reasons") or [])
                            + list(rec.get("tag_mapping_reasons") or [])
                            + [text for blocked, text in (
                                (not str(rec.get("plu") or "").strip(), "PLU missing"),
                                (rec.get("plu_type_valid") is not True, "PLU does not match item type"),
                                (rec.get("duplicate_plu"), "Duplicate PLU"),
                                (rec.get("missing_data"), "Source data missing"),
                            ) if blocked]
                        ) or "—",
                    } for rec, action in selected_records],
                    use_container_width=True,
                    hide_index=True,
                )
                undecided = sum(action == "No change" for _rec, action in selected_records)
                if undecided:
                    st.info(f"{undecided} selected item(s) have no decision and will be left unchanged. "
                        "Items that are already approved, on hold or blocked cannot be approved here.")
                for rec, action in selected_records:
                    if not rec["platform_scope_review_required"]:
                        continue
                    if action in ("Submit for approval", "Approve tags"):
                        st.checkbox(
                            f"{rec['item']}: I confirmed this is a sellable menu item, not a recipe-builder-only component.",
                            key=f"scope_confirmed_{review_key(rec)}",
                        )
                    elif action == "Confirm recipe-builder only":
                        st.checkbox(
                            f"{rec['item']}: I confirm this is recipe-builder-only and must not be published.",
                            key=f"builder_only_confirmed_{review_key(rec)}",
                        )
                approving = [rec for rec, action in selected_records if action == "Approve tags"]
                if approving:
                    approval_token = hashlib.sha256("|".join(
                        f"{review_key(rec)}:{json.dumps(rec.get('required_tags', {}), sort_keys=True)}"
                        for rec in approving
                    ).encode("utf-8")).hexdigest()[:16]
                    bulk_approval_confirmed = st.checkbox(
                        f"I have checked the allergens listed above for each of these {len(approving)} item(s) "
                        "against the approved recipe.",
                        key=f"bulk_approval_confirmed_{approval_token}",
                    )
            elif selected_records[0][1] in (
                "Submit for approval", "Approve tags", "Return to review",
                "Confirm recipe-builder only",
            ):
                selected_rec, selected_action = selected_records[0]
                selected_key = review_key(selected_rec)
                with st.expander(
                    f"LKN source and generated tag plan · {selected_rec['item']}",
                    expanded=True,
                ):
                    st.caption(
                        "The approved LKN Master Google Sheet is the allergen source of truth. "
                        "The application validates that source and generates the aggregator tag plan. "
                        "No live UrbanPiper comparison is performed in this phase."
                    )
                    st.write(
                        "**Allergens identified from approved source:** "
                        + (", ".join(selected_rec.get("allergens_present", [])) or "None identified in approved source declarations")
                    )
                    st.write("**Approved source detail:**")
                    st.text(selected_rec.get("source_allergen_text") or "No linked approved recipe/source text was returned.")
                    tag_preview = [
                        {
                            "Aggregator": platform,
                            "Required tags": ", ".join(selected_rec.get("required_tags", {}).get(platform, [])) or "No regulated allergen tags",
                        }
                        for platform in ("Deliveroo", "Just Eat", "Uber Eats")
                    ]
                    st.dataframe(tag_preview, use_container_width=True, hide_index=True)
                    if selected_rec["source_validation_status"] != "Validated":
                        st.error(
                            "Source-data blocker: "
                            + ("; ".join(selected_rec.get("source_validation_reasons", [])) or "Source validation has not passed.")
                        )
                    if selected_rec.get("tag_mapping_reasons"):
                        st.warning(
                            "Tag-mapping review required: "
                            + "; ".join(selected_rec["tag_mapping_reasons"])
                        )
                    if selected_rec["platform_scope_review_required"]:
                        if selected_action == "Confirm recipe-builder only":
                            st.checkbox(
                                "I confirm this is a recipe-builder-only component and must not be published to UrbanPiper.",
                                value=bool(
                                    st.session_state.get(
                                        f"builder_only_confirmed_{selected_key}",
                                        st.session_state["review_decisions"].get(selected_key, {}).get("builder_only_confirmed", False),
                                    )
                                ),
                                key=f"builder_only_confirmed_{selected_key}",
                            )
                        else:
                            st.checkbox(
                                "I have confirmed from the LKN menu/source records that this is a sellable menu item, not a recipe-builder-only component.",
                                value=bool(
                                    st.session_state.get(
                                        f"scope_confirmed_{selected_key}",
                                        st.session_state["review_decisions"].get(selected_key, {}).get("scope_confirmed", False),
                                    )
                                ),
                                key=f"scope_confirmed_{selected_key}",
                            )

        # The primary action sits on the left, as in the approved mock-up.
        action_bar_left, action_bar_right = st.columns([1.2, 3])
        with action_bar_left:
            st.markdown(f"**{len(selected_records)} item(s) selected**")
            apply_clicked = st.button(
                "Apply decisions",
                key="apply_selected_decisions",
                disabled=(
                    not approval_storage_ready
                    or not selected_records
                    or not reviewer_name.strip()
                    or not bulk_approval_confirmed
                ),
                type="primary",
                use_container_width=True,
            )
        with action_bar_right:
            st.caption("Apply only the decisions chosen for the selected rows.")

        if apply_clicked:
            updates = []
            errors = []
            for rec, action in selected_records:
                if action in ("No change", "Keep on hold"):
                    continue
                key = review_key(rec)
                previous = st.session_state["review_decisions"].get(key, {})
                note = str(
                    st.session_state.get(f"row_note_{key}", "")
                    or reusable_note(previous)
                    or bulk_note
                ).strip()
                payload = {
                    **without_publish_result(previous),
                    "reviewer": reviewer_name.strip(),
                    "reviewed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                    "source_workbook": source_label,
                    "workbook_fingerprint": workbook_fingerprint,
                    "expected_tags": rec.get("required_tags", {}),
                    "allergens_present": rec.get("allergens_present", []),
                    "source_validation_status": rec.get("source_validation_status", ""),
                    "source_validation_reasons": rec.get("source_validation_reasons", []),
                }
                if note:
                    payload["notes"] = note
                if len(selected_records) > 1:
                    payload["decided_in_batch_of"] = len(selected_records)
                else:
                    payload.pop("decided_in_batch_of", None)

                if action == "Confirm recipe-builder only":
                    builder_only_confirmed = bool(
                        st.session_state.get(
                            f"builder_only_confirmed_{key}",
                            previous.get("builder_only_confirmed", False),
                        )
                    )
                    if not builder_only_confirmed:
                        errors.append(
                            f"{rec['item']}: confirm that this is recipe-builder-only before excluding it from UrbanPiper."
                        )
                        continue
                    if not note:
                        errors.append(
                            f"{rec['item']}: add a note explaining why this record is recipe-builder-only."
                        )
                        continue
                    payload["decision"] = "Confirmed recipe-builder only"
                    payload["scope_confirmed"] = True
                    payload["builder_only_confirmed"] = True
                    payload["notes"] = note
                elif action == "Hold — awaiting PLU":
                    payload["decision"] = "Held — awaiting PLU"
                    payload["notes"] = note or "No UrbanPiper PLU exists; awaiting PLU allocation."
                elif action == "Reject":
                    if not note:
                        errors.append(f"{rec['item']}: add a short rejection reason in Notes.")
                        continue
                    payload["decision"] = "Rejected — do not publish"
                    payload["notes"] = note
                elif action in ("Submit for approval", "Approve tags", "Return to review"):
                    if action in ("Submit for approval", "Approve tags"):
                        # The approved source provides the PLU and target name. They are not
                        # re-entered or manually checked against UrbanPiper in this phase.
                        source_target_plu = str(rec.get("target_plu") or rec.get("plu") or "").strip()
                        source_target_name = str(rec.get("middleware_name") or rec.get("item") or "").strip()
                        scope_confirmed = bool(
                            st.session_state.get(
                                f"scope_confirmed_{key}",
                                previous.get("scope_confirmed", False),
                            )
                        ) or not rec["platform_scope_review_required"]

                        hard_source_block = (
                            rec["source_validation_status"] != "Validated"
                            or bool(rec.get("missing_data"))
                            or rec.get("plu_type_valid") is not True
                            or bool(rec.get("duplicate_plu"))
                            or bool(rec.get("tag_mapping_reasons"))
                            or not source_target_plu
                            or not source_target_name
                        )
                        if hard_source_block:
                            errors.append(
                                f"{rec['item']}: unresolved source, recipe, PLU or duplicate-item blocker. "
                                "Resolve the master/source issue before approval."
                            )
                            continue
                        if not scope_confirmed:
                            errors.append(
                                f"{rec['item']}: confirm whether this is a sellable menu item or recipe-builder-only component."
                            )
                            continue

                        payload["approved_target_plu"] = source_target_plu
                        payload["approved_target_name"] = source_target_name
                        payload["scope_confirmed"] = scope_confirmed
                        payload["human_identity_verified"] = False
                        payload["allergen_tags_reviewed"] = False

                    if action == "Submit for approval":
                        if not note:
                            errors.append(
                                f"{rec['item']}: add a short note explaining how the flagged mapping/scope blocker was reviewed."
                            )
                            continue
                        payload["decision"] = "Checked — awaiting approval"
                    elif action == "Approve tags":
                        if (
                            previous.get("decision") != "Checked — awaiting approval"
                            and not is_ready_for_approval(rec)
                        ):
                            errors.append(f"{rec['item']}: review and resolve its blockers before final approval.")
                            continue
                        if not payload.get("reviewer"):
                            errors.append(f"{rec['item']}: enter the final approving reviewer.")
                            continue
                        payload["decision"] = "Approved for mapping"
                        payload["notes"] = note or (
                            "Final item approval of allergen declarations and generated aggregator tags "
                            "from the approved LKN Master Google Sheet."
                        )
                    else:
                        if previous.get("decision") not in RETURNABLE_DECISIONS:
                            errors.append(f"{rec['item']}: this item is not on hold or rejected.")
                            continue
                        payload["decision"] = RETURNED_TO_REVIEW
                        payload["notes"] = note or f"Returned to review. Earlier decision: {previous['decision']}."
                        for field in ("builder_only_confirmed", "scope_confirmed"):
                            payload.pop(field, None)
                else:
                    continue

                updates.append((key, payload, rec))

            if updates:
                persistence_entries = [{
                    "key": key,
                    "payload": payload,
                    "record": rec,
                    "source_label": source_label,
                    "workbook_fingerprint": workbook_fingerprint,
                    "prior_decision": st.session_state["review_decisions"].get(key, {}).get("decision", "Pending"),
                } for key, payload, rec in updates]
                try:
                    persistence_result = approval_store.save_decisions(persistence_entries)
                except Exception:
                    st.error(
                        "Google Sheets could not save these decisions. No selected items were marked as updated. "
                        "Check the connection and try again."
                    )
                else:
                    if persistence_result.get("audit_logged"):
                        # The audit event is the durable commit record. Only expose the new
                        # decision to this session after the event has been confirmed.
                        for key, payload, rec in updates:
                            st.session_state["review_decisions"][key] = payload
                        if persistence_result.get("current_verified"):
                            st.session_state["review_success"] = [
                                f"Saved and verified {persistence_result.get('saved_count', len(updates))} decision(s) "
                                "and matching audit event(s) in Google Sheets."
                            ]
                        else:
                            st.session_state["review_success"] = [
                                f"Saved and verified {persistence_result.get('saved_count', len(updates))} decision(s) "
                                "in the Audit Log. The Current Decisions summary will be restored from audit history."
                            ]
                    else:
                        # No verified audit event means no decision is applied in this session.
                        st.session_state["review_success"] = []
                        st.session_state["review_warnings"] = (
                            st.session_state.get("review_warnings", [])
                            + ["No decision was applied because Google Sheets could not confirm the matching audit event."]
                        )
                    if persistence_result.get("audit_logged"):
                        # Cleared at the start of the next run, before the rows are drawn.
                        st.session_state["applied_rows"] = [key for key, _, _ in updates]
                    if errors:
                        st.session_state["review_warnings"] = (
                            st.session_state.get("review_warnings", []) + [
                                "  \n".join(errors[:10])
                                + (f"  \n…and {len(errors) - 10} more." if len(errors) > 10 else "")
                            ]
                        )
                    if persistence_result.get("warnings"):
                        st.session_state["review_warnings"] = (
                            st.session_state.get("review_warnings", [])
                            + persistence_result["warnings"]
                        )
                    approved_only = all(
                        payload.get("decision") == "Approved for mapping"
                        for _, payload, _ in updates
                    )
                    if approved_only and persistence_result.get("audit_logged"):
                        approved_record = updates[0][2]
                        st.session_state["publish_preselect_brand"] = brand_family(
                            approved_record["brand_tab"]
                        )
                        st.session_state["publish_preselect_tab"] = approved_record["brand_tab"]
                        st.session_state["active_workspace"] = "Publish"
                        st.session_state["active_nav_item"] = "Publish Items"
                    st.rerun()
            elif errors:
                st.warning("  \n".join(errors[:10]) + (f"  \n…and {len(errors) - 10} more." if len(errors) > 10 else ""))
            else:
                st.info("Choose a decision for at least one selected row.")

    else:
        searching = bool(search.strip()) or item_type_filter != "All item types"
        st.info(
            f"No items under **{review_filter}** match this search or item type."
            if searching else
            f"There are no items under **{review_filter}** here. Of {len(brand_records):,} items: "
            f"{approved_count:,} approved, {ready_count:,} ready for approval, {needs_review_count:,} need review, "
            f"{awaiting_count:,} awaiting approval, {hold_count:,} on hold, {rejected_count:,} rejected."
            + (" Approved items are published from **Publish Items**." if approved_count else "")
        )
        if review_filter != "All items" or searching:
            st.button(f"Show all {len(brand_records):,} items", key="review_show_all", on_click=show_all_items)

    with st.expander("Current decisions · latest state", expanded=False):
        decision_rows = [{
            "Brand": brand_family(r["brand_tab"]),
            "Workbook tab": r["brand_tab"],
            "Source row": r["source_row"],
            "Item": r["item"],
            "Workbook PLU": r["plu"],
            "Approved UrbanPiper PLU": r.get("approved_target_plu", ""),
            "Decision": r["review_decision"],
            "Reviewed by": r["reviewer"],
            "Reviewed at": r["reviewed_at"],
            "Review note": r["review_notes"],
        } for r in brand_records if r["review_decision"] != "Pending"]
        decision_rows.sort(key=lambda row: str(row["Reviewed at"] or ""), reverse=True)
        if decision_rows:
            st.dataframe(decision_rows, use_container_width=True, hide_index=True)
            st.download_button(
                "Download current decisions",
                data=csv_bytes(decision_rows, list(decision_rows[0].keys())),
                file_name=f"LKN_{selected_review_brand.replace(' ', '_')}_Current_Decisions.csv",
                mime="text/csv",
            )
        else:
            st.info("No saved decisions are recorded for this workbook scope yet.")
        st.caption(
            "This table shows the latest saved state per item. The separate audit history below retains each decision event."
        )

    with st.expander("Audit history · all saved events", expanded=False):
        if not approval_storage_ready or approval_store is None:
            st.warning("Connect the Google Sheets approval register to view the audit history.")
        else:
            try:
                audit_events = approval_store.load_audit_events(workbook_fingerprint)
                if selected_review_brand != "All brands":
                    audit_events = [
                        event for event in audit_events
                        if brand_family(event.get("Workbook Tab", "")) == selected_review_brand
                    ]
                if selected_review_tab != "All tabs":
                    audit_events = [
                        event for event in audit_events
                        if event.get("Workbook Tab", "") == selected_review_tab
                    ]
                audit_rows = [{
                    "Event time": event.get("Event Timestamp", ""),
                    "Brand": brand_family(event.get("Workbook Tab", "")),
                    "Workbook tab": event.get("Workbook Tab", ""),
                    "Item": event.get("Item", ""),
                    "PLU": event.get("Workbook PLU", ""),
                    "Previous decision": event.get("Previous Decision", ""),
                    "New decision": event.get("New Decision", ""),
                    "Reviewer": event.get("Reviewer", ""),
                    "Notes": event.get("Notes", ""),
                    "Event ID": event.get("Event ID", ""),
                } for event in audit_events]
                if audit_rows:
                    st.dataframe(audit_rows, use_container_width=True, hide_index=True)
                    st.download_button(
                        "Download audit history",
                        data=csv_bytes(audit_rows, list(audit_rows[0].keys())),
                        file_name=f"LKN_{selected_review_brand.replace(' ', '_')}_Audit_History.csv",
                        mime="text/csv",
                    )
                else:
                    st.info("No audit events are recorded for this workbook scope yet.")
            except Exception as audit_exc:
                st.error(f"Could not load audit history from Google Sheets: {audit_exc}")

        st.caption(
            "Audit history records each saved submission, hold, rejection, release and final approval. "
            "The LKN master allergen workbook remains read-only."
        )

elif active_workspace == "Item finder":
    st.markdown("#### Find an item across all brands")
    search_term = st.text_input(
        "Search by item, PLU or middleware name",
        key="item_search",
    )
    filtered = records
    if search_term.strip():
        q = search_term.casefold()
        filtered = [r for r in records if q in " ".join([
            r["item"], r["plu"], r["target_plu"], r["middleware_name"], r["brand"], r["brand_tab"]
        ]).casefold()]

    st.caption(f"{len(filtered):,} matching records across the workbook")
    st.dataframe([{
        "Brand": r["brand"],
        "Workbook tab": r["brand_tab"],
        "Source validation": r["source_validation_status"],
        "UrbanPiper status": r["sync_status"],
        "Item": r["item"],
        "Type": r["item_type"],
        "PLU": r["plu"] or "—",
        "PLU classification": r["plu_status"],
        "Product/Modifier PLU check": r["plu_type_status"],
        "Review": r["review_status"],
        "Allergens": ", ".join(r["allergens_present"]) or "None identified",
    } for r in filtered], use_container_width=True, hide_index=True, height=340)

    if filtered:
        options = [
            f"{r['brand']} / {r['brand_tab']} | {r['plu'] or '[NO DIRECT PLU]'} | {r['item_type']} | {r['item']}"
            for r in filtered
        ]
        selected_label = st.selectbox("Inspect an item", options, key="detail_item")
        chosen = filtered[options.index(selected_label)]
        st.markdown("---")
        st.markdown(f"### {chosen['item']}")
        c1, c2, c3 = st.columns(3)
        c1.write(f"**Brand:** {chosen['brand']}")
        c1.write(f"**Brand tab:** {chosen['brand_tab']}")
        c2.write(f"**PLU:** {chosen['plu'] or 'Not assigned'}")
        c3.write(f"**Type:** {chosen['item_type']}")
        st.write(f"**PLU classification:** {chosen['plu_status']}")
        st.write(f"**Product / Modifier check:** {chosen['plu_type_status']}")
        st.caption(chosen["plu_type_reason"])
        if chosen["target_plu"]:
            st.write(f"**Candidate shared target PLU:** {chosen['target_plu']} — confirmation required.")
        st.write(f"**Internal menu item name:** {chosen['item']}")
        st.write(f"**Expected UrbanPiper item name:** {chosen['middleware_name'] or 'Not supplied'}")
        st.write(f"**Live PLU/name identity check:** {chosen['identity_check_status']}")
        st.info(
            "Names may legitimately change while the PLU stays fixed. A different live name is a rename "
            "exception, not an automatic match: it needs approval against the same brand tab, PLU, "
            "Product/Modifier type, previous name and new name. The approved current name then replaces "
            "the expected Middleware name; the previous name remains in rename history."
        )
        st.warning(
            "Before any tags are added, the automation must open the UrbanPiper item found by PLU, "
            "read its displayed PLU and item name, and verify both against the workbook PLU and "
            "Expected UrbanPiper item name. A missing or different name is a hard stop. "
            "The internal menu item name can legitimately differ from the mapped UrbanPiper name."
        )
        st.write(f"**Review / middleware status:** {chosen['review_status']} · {chosen['middleware_status']}")
        st.write(f"**Source validation:** {chosen['source_validation_status']}")
        st.write(f"**UrbanPiper sync:** {chosen['sync_status']}")
        st.write("**Approved allergens identified:** " + (", ".join(chosen["allergens_present"]) or "None identified in direct approved declarations"))
        with st.expander("Approved source declarations", expanded=False):
            st.write(chosen["source_allergen_text"] or "No approved source text available")
            st.caption("Precautionary ‘May Contain’ statements are excluded from regulated allergen mapping, in line with the workbook Rules tab.")
        if chosen["source_validation_reasons"]:
            st.error("Source validation block: " + "; ".join(chosen["source_validation_reasons"]))
        elif chosen["sync_reasons"]:
            st.warning("UrbanPiper sync is not eligible: " + "; ".join(chosen["sync_reasons"]))
        else:
            st.success(
                "This item has passed the source and dry-run pre-checks only. "
                "The live UrbanPiper PLU/name identity check is still outstanding; no tags can be applied yet."
            )

        st.markdown("#### Required tags by aggregator")
        st.dataframe([{
            "Aggregator": platform,
            "Required tags": ", ".join(chosen["required_tags"].get(platform, [])) or "No regulated allergen tags",
        } for platform in ("Deliveroo", "Just Eat", "Uber Eats")], use_container_width=True, hide_index=True)
        st.info("This is the required tag plan from approved source data. Current UrbanPiper tags have not yet been read or compared.")
        if chosen["duplicate_plu"]:
            st.error("Duplicate direct PLU found: " + " · ".join(chosen["duplicate_locations"]))

elif active_workspace == "UrbanPiper":
    urbanpiper_setting = os.environ.get("LKN_URBANPIPER_ENABLED")
    if urbanpiper_setting is None:
        try:
            urbanpiper_setting = dict(st.secrets.get("app", {})).get("urbanpiper_enabled")
        except Exception:
            urbanpiper_setting = None
    profile_dir = default_profile_dir(APP_DIR)
    urbanpiper_enabled = urbanpiper_actions_enabled(
        urbanpiper_setting,
        local_profile_available=profile_dir.exists(),
    )
    st.markdown("#### UrbanPiper Atlas connection")
    if not urbanpiper_enabled:
        st.warning(
            "This hosted dashboard cannot open a browser on your computer. "
            "Use the locally installed LKN Allergen Control Centre for live UrbanPiper actions. "
            "Your UrbanPiper login and browser profile stay on this device; no cloud VM is used."
        )
    st.caption(
        "Uses this team member's own local Playwright session and saved UrbanPiper login. "
        "The LKN Master Google Sheet remains the source of truth."
    )
    st.info(
        "This is a browser-based single-item update, not a direct UrbanPiper API integration. "
        "The saved login is reused locally; after the first sign-in, Atlas runs in a hidden browser "
        "session while this LKN app stays on screen. Approved items are loaded automatically from "
        "the Google Sheets register, one at a time, with a visible tag comparison and per-item confirmation. "
        "Whole-catalogue publishing remains disabled."
    )

    browser = get_shared_urbanpiper_browser(str(profile_dir))

    connect_col, close_col = st.columns([1, 0.8])
    with connect_col:
        if st.button(
            "Connect UrbanPiper & open Atlas Items",
            key="open_urbanpiper_session",
            type="primary",
            use_container_width=True,
            disabled=not urbanpiper_enabled,
        ):
            try:
                was_connected = browser.connected
                browser.open()
                if not was_connected:
                    st.session_state.pop("urbanpiper_inspected_key", None)
                    st.session_state.pop("urbanpiper_current_tags", None)
                try:
                    status = browser.open_items_page()
                    if status["items_page_ready"]:
                        st.success("UrbanPiper connected and Atlas Items opened automatically.")
                    else:
                        st.warning(
                            "UrbanPiper is open. On this profile's first use only, sign in if prompted "
                            "and visit Atlas > Menu > Items once. The app will recognise the Items page."
                        )
                except UrbanPiperConnectionError as exc:
                    st.warning(str(exc))
                st.rerun()
            except UrbanPiperConnectionError as exc:
                st.error(str(exc))

    with close_col:
        if st.button(
            "Close session",
            key="close_urbanpiper_session",
            disabled=browser is None,
            use_container_width=True,
        ):
            try:
                browser.close()
            finally:
                st.session_state.pop("urbanpiper_inspected_key", None)
                st.session_state.pop("urbanpiper_current_tags", None)
                st.session_state.pop("urbanpiper_page_status", None)
                st.session_state.pop("urbanpiper_pending_save_key", None)
                st.session_state.pop("urbanpiper_pending_diff", None)
            st.rerun()

    if not browser.connected:
        st.warning(
            "No UrbanPiper session is open. Connect to reuse this computer user's private "
            "UrbanPiper login; once signed in, Atlas will run in the background."
        )
        st.caption(
            "The browser profile is stored in this computer user's private application-data folder. "
            "It is not shared with other team members and is never stored in GitHub."
        )
    else:
        try:
            page_status = browser.page_status()
            st.write(
                f"Browser: connected · {page_status.get('browser_mode', 'visible')} session · "
                f"{page_status.get('title') or 'UrbanPiper'} · "
                f"{'Items page ready' if page_status['items_page_ready'] else 'Waiting for Items page'}"
            )
            if not page_status["items_page_ready"]:
                st.warning(
                    "The saved Atlas Items page is not ready. For first-time sign-in or an expired session, "
                    "open a visible sign-in window below. After sign-in, visit Atlas > Menu > Items once."
                )
                if st.button(
                    "Open visible UrbanPiper sign-in window",
                    key="open_visible_urbanpiper_signin",
                    use_container_width=True,
                ):
                    try:
                        browser.close()
                        browser.open(visible=True)
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.error(str(exc))
                if st.button(
                    "Finish sign-in and switch Atlas to background",
                    key="finish_urbanpiper_signin",
                    use_container_width=True,
                ):
                    try:
                        refreshed_status = browser.page_status()
                        if refreshed_status["items_page_ready"] and refreshed_status.get("headless"):
                            st.success("Sign-in saved. Atlas has moved to the background; this LKN page stays open.")
                        elif refreshed_status["items_page_ready"]:
                            st.success("Atlas Items is ready. Background mode was unavailable, so the browser remains visible.")
                        else:
                            st.warning("Atlas Items is not ready yet. Complete sign-in and open Atlas > Menu > Items first.")
                        st.rerun()
                    except UrbanPiperConnectionError as exc:
                        st.error(str(exc))
            else:
                st.success("Atlas Items page is ready.")

                # Only final-approved, validated, direct-PLU items appear here.
                # The PLU is taken from the approval register; reviewers never re-enter it.
                approved_item_records = [
                    rec for rec in records
                    if is_eligible_approved_urbanpiper_item(rec)
                    and str(rec.get("plu") or "").strip()
                    and rec.get("sync_status") != "Not applicable — QSR is not an UrbanPiper target"
                    and rec.get("sync_status") != "Not a live UrbanPiper item — recipe builder only"
                ]
                # A verified item leaves the live queue; the next approved item
                # is selected automatically after the register refreshes.
                pending_approved_records = [
                    rec for rec in approved_item_records
                    if rec.get("urbanpiper_update_status") != "Verified"
                ]
                item_labels = {
                    f"{rec['brand_tab']} | {rec.get('approved_target_plu') or rec['plu']} | {rec['item']}": rec
                    for rec in pending_approved_records
                }

                if not approved_item_records:
                    st.info(
                        "No items currently meet the final-approval and live UrbanPiper checks. "
                        "Approve and validate an item in Decisions · Review & Decide first."
                    )
                elif not item_labels:
                    st.success(
                        "All currently approved items in this queue have a verified UrbanPiper read-back."
                    )
                else:
                    st.caption(
                        f"{len(approved_item_records)} final-approved item(s) in the register · "
                        f"{len(item_labels)} awaiting their UrbanPiper verification. "
                        "The next item is selected automatically; only one product is handled per run."
                    )
                    selected_up_label, selected_up_record = next(iter(item_labels.items()))
                    st.markdown(f"**Next approved item:** {selected_up_label}")
                    if len(item_labels) > 1:
                        with st.expander(f"Remaining approved queue ({len(item_labels) - 1})"):
                            st.dataframe(
                                [
                                    {
                                        "Approved item": label,
                                        "Decision": rec.get("review_decision", "Approved"),
                                    }
                                    for label, rec in list(item_labels.items())[1:]
                                ],
                                use_container_width=True,
                                hide_index=True,
                            )
                    selected_up_key = review_key(selected_up_record)
                    approved_for_up = (
                        selected_up_record.get("review_decision") == "Approved for mapping"
                        and selected_up_record.get("mapping_approval_status") == "Approved for mapping"
                        and selected_up_record.get("sync_status") == "Ready for dry-run"
                        and selected_up_record.get("source_validation_status") == "Validated"
                        and not selected_up_record.get("missing_data")
                        and not selected_up_record.get("tag_mapping_reasons")
                        and selected_up_record.get("plu_status") == "Direct PLU"
                        and selected_up_record.get("plu_type_valid") is True
                        and not selected_up_record.get("duplicate_plu")
                    )
                    up_plu = (
                        selected_up_record.get("approved_target_plu")
                        or selected_up_record.get("target_plu")
                        or selected_up_record.get("plu")
                    )
                    authorised_up_plu = (
                        selected_up_record.get("approved_target_plu")
                        or selected_up_record.get("plu")
                    )
                    single_item_scope_ok = is_authorised_single_item_plu(
                        up_plu,
                        authorised_up_plu,
                    )

                    item_col, status_col = st.columns([1, 1])
                    with item_col:
                        st.write(f"**LKN item:** {selected_up_record['item']}")
                        st.write(f"**PLU:** {up_plu}")
                        st.write(f"**Type:** {selected_up_record['item_type']}")
                    with status_col:
                        st.write(f"**Brand:** {selected_up_record['brand']}")
                        st.write(f"**Final decision:** {selected_up_record.get('review_decision', 'Pending')}")
                        if approved_for_up and single_item_scope_ok:
                            st.success("Final approval and exact approved PLU match found in Google Sheets.")
                        elif approved_for_up:
                            st.error("The live target PLU does not match the PLU saved in final approval. Update is blocked.")
                        else:
                            st.warning("Read-only inspection only. Final approval is required before selecting tags.")

                    # Read the item automatically when an approved product is selected.
                    # The existing inspection is reused on ordinary Streamlit reruns.
                    if (
                        approved_for_up
                        and single_item_scope_ok
                        and st.session_state.get("urbanpiper_inspected_key") != selected_up_key
                    ):
                        try:
                            approved_live_name = (
                                selected_up_record.get("approved_target_name")
                                or selected_up_record.get("middleware_name")
                                or selected_up_record.get("item")
                                or ""
                            )
                            current = browser.search_and_open_item(
                                str(up_plu),
                                str(approved_live_name),
                                str(selected_up_record["item_type"]),
                            )
                            st.session_state["urbanpiper_inspected_key"] = selected_up_key
                            st.session_state["urbanpiper_current_tags"] = current["selected_tags"]
                            st.session_state["urbanpiper_last_readback"] = current
                            st.success(
                                f"Automatically opened {selected_up_record['item']} in Atlas and read "
                                f"{current['tag_count']} selected tag(s)."
                            )
                        except UrbanPiperConnectionError as exc:
                            st.session_state["urbanpiper_inspection_error"] = str(exc)
                            st.error(str(exc))

                    if st.session_state.get("urbanpiper_inspection_error") and (
                        st.session_state.get("urbanpiper_inspected_key") != selected_up_key
                    ):
                        st.error(st.session_state["urbanpiper_inspection_error"])

                    inspected_key = st.session_state.get("urbanpiper_inspected_key")
                    if inspected_key == selected_up_key:
                        current_labels = st.session_state.get("urbanpiper_current_tags", [])
                        st.markdown("##### Current UrbanPiper tags")
                        if current_labels:
                            st.dataframe(
                                [{"Current tag": value} for value in current_labels],
                                use_container_width=True,
                                hide_index=True,
                            )
                        else:
                            st.info("The Tags field was found, but no selected tag chips were detected.")

                        aggregator_scope_options = ["Deliveroo", "Just Eat", "Uber Eats"]
                        selected_up_platforms = st.multiselect(
                            "Aggregators to reconcile for this item",
                            options=aggregator_scope_options,
                            default=default_urbanpiper_aggregators(
                                selected_up_record,
                                aggregator_scope_options,
                            ),
                            key=f"urbanpiper_platform_scope_v3_{selected_up_key}",
                            help="All aggregators mapped in the approved LKN source are selected automatically. Untick only when you deliberately want to exclude one for this run.",
                        )
                        scoped_required_tags = {
                            platform: selected_up_record.get("required_tags", {}).get(platform, [])
                            for platform in selected_up_platforms
                        }
                        required_rows = [
                            {
                                "Aggregator": platform,
                                "Required tags from LKN": ", ".join(
                                    scoped_required_tags.get(platform, [])
                                ) or "No regulated allergen tags",
                            }
                            for platform in selected_up_platforms
                        ]
                        st.markdown("##### Required tags from the approved LKN source")
                        if required_rows:
                            st.dataframe(required_rows, use_container_width=True, hide_index=True)
                        else:
                            st.warning("Select at least one aggregator to calculate a tag correction plan.")

                        tag_diff = calculate_tag_diff(
                            scoped_required_tags,
                            current_labels,
                        )
                        d_add, d_remove, d_keep, d_preserve = st.columns(4)
                        d_add.metric("ADD", len(tag_diff["add"]))
                        d_remove.metric("REMOVE", len(tag_diff["remove"]))
                        d_keep.metric("KEEP", len(tag_diff["keep"]))
                        d_preserve.metric("PRESERVE", len(tag_diff["preserve"]))

                        if tag_diff["remove"]:
                            st.markdown("**Incorrect / obsolete allergen tags to remove**")
                            st.dataframe(
                                [{"REMOVE": tag} for tag in tag_diff["remove"]],
                                use_container_width=True,
                                hide_index=True,
                            )
                        if tag_diff["add"]:
                            st.markdown("**Approved allergen tags to add**")
                            st.dataframe(
                                [
                                    {"ADD": tag, "Aggregator": platform, "Exact Atlas option": option}
                                    for tag, platform, option in tag_diff["add"]
                                ],
                                use_container_width=True,
                                hide_index=True,
                            )
                        if tag_diff["keep"]:
                            with st.expander(f"Correct allergen tags to keep ({len(tag_diff['keep'])})"):
                                st.write(", ".join(tag_diff["keep"]))
                        if tag_diff["preserve"]:
                            with st.expander(f"Other Atlas tags to preserve ({len(tag_diff['preserve'])})"):
                                st.write(", ".join(tag_diff["preserve"]))
                                st.caption(
                                    "These are not in the LKN allergen tag dictionary. They will not be removed."
                                )

                        has_changes = bool(tag_diff["add"] or tag_diff["remove"])
                        if has_changes:
                            st.warning(
                                "The automated run will remove only recognised obsolete allergen tags, "
                                "add the missing approved tags, preserve unrelated Atlas tags, save the "
                                "single product, and verify it again from a fresh read-back."
                            )
                        else:
                            st.success(
                                "The live allergen tags already match the approved LKN requirements. "
                                "The automated run will still perform a fresh read-back; no Save is needed."
                            )

                        if approval_store is None:
                            st.error(
                                "The Google Sheets approval/audit register is unavailable. "
                                "Live updates are disabled until the audit register is connected."
                            )

                        confirm_live_update = st.checkbox(
                            f"I confirm this exact item (PLU {up_plu} — {selected_up_record['item']}) and only these aggregators will be updated: {', '.join(selected_up_platforms) or 'none selected'}.",
                            key=f"confirm_live_update_{selected_up_key}_{','.join(selected_up_platforms)}",
                            disabled=(not approved_for_up or not selected_up_platforms),
                        )

                        last_update = st.session_state.get("urbanpiper_last_update_result")
                        if last_update and last_update.get("key") == selected_up_key:
                            if last_update.get("verified") and last_update.get("audit_saved"):
                                st.success(last_update.get("message", "Single-product update verified and audited."))
                            elif last_update.get("verified"):
                                st.warning(
                                    "Atlas read-back verified, but the Google Sheets audit entry could not be saved."
                                )
                            else:
                                st.warning(last_update.get("message", "The update has not been verified."))

                        if st.button(
                            "Automatically update, save and verify this product",
                            key=f"urbanpiper_automate_update_{selected_up_key}",
                            disabled=(
                                not urbanpiper_enabled
                                or not browser.connected
                                or not approved_for_up
                                or not single_item_scope_ok
                                or not selected_up_platforms
                                or not confirm_live_update
                                or approval_store is None
                            ),
                            use_container_width=True,
                        ):
                            try:
                                automated = browser.update_current_item(
                                    scoped_required_tags,
                                    authorised_plu=str(authorised_up_plu),
                                )
                                verified = automated["verified"]
                                verified_labels = verified["selected_tags"]
                                verified_diff = automated["verified_diff"]
                                remaining_add = verified_diff["add"]
                                remaining_remove = verified_diff["remove"]
                                audit_saved = False

                                payload = dict(
                                    st.session_state["review_decisions"].get(selected_up_key, {})
                                )
                                payload.update({
                                    "decision": "Approved for mapping",
                                    "approval_mode": "Automated single-product UrbanPiper update",
                                    "urbanpiper_aggregator_scope": list(selected_up_platforms),
                                    "urbanpiper_update_attempted_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    "urbanpiper_update_before_tags": automated["before"]["selected_tags"],
                                    "urbanpiper_update_staged_tags": automated["staged"]["current"]["selected_tags"],
                                    "urbanpiper_save_clicked": automated["save"]["save_clicked"],
                                    "urbanpiper_save_control": automated["save"].get("save_control", ""),
                                    "urbanpiper_save_match_method": automated["save"].get("save_match_method", ""),
                                    "urbanpiper_save_frame_url": automated["save"].get("save_frame_url", ""),
                                    "urbanpiper_last_readback_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                    "urbanpiper_readback_tags": verified_labels,
                                    "urbanpiper_missing_required_tags": [
                                        f"{tag} ({platform})" for tag, platform, _ in remaining_add
                                    ],
                                    "urbanpiper_unwanted_allergen_tags": remaining_remove,
                                    "urbanpiper_missing_preserved_tags": automated["missing_preserved"],
                                    "urbanpiper_update_status": (
                                        "Verified" if automated["is_verified"]
                                        else "Incomplete — tag differences remain"
                                    ),
                                })
                                try:
                                    approval_store.save_decisions([{
                                        "key": selected_up_key,
                                        "payload": payload,
                                        "record": selected_up_record,
                                        "source_label": source_label,
                                        "workbook_fingerprint": workbook_fingerprint,
                                        "prior_decision": "Approved for mapping",
                                    }])
                                    st.session_state["review_decisions"][selected_up_key] = payload
                                    audit_saved = True
                                except Exception as audit_exc:
                                    st.error(
                                        "Atlas automation completed, but the Google Sheets audit write failed: "
                                        f"{audit_exc}"
                                    )

                                message = (
                                    "Atlas tags were saved and independently verified against the approved LKN source."
                                    if automated["is_verified"] and automated["save"]["save_clicked"]
                                    else "Atlas read-back verified: the tags already matched; no Save was required."
                                    if automated["is_verified"]
                                    else "Atlas read-back completed, but differences remain. No successful update is claimed."
                                )
                                st.session_state["urbanpiper_last_readback"] = verified
                                st.session_state["urbanpiper_current_tags"] = verified_labels
                                st.session_state["urbanpiper_last_update_result"] = {
                                    "key": selected_up_key,
                                    "verified": automated["is_verified"],
                                    "audit_saved": audit_saved,
                                    "message": message,
                                }
                                if automated["missing_preserved"]:
                                    st.session_state["urbanpiper_last_update_result"]["message"] += (
                                        " Missing unrelated Atlas tags: "
                                        + ", ".join(automated["missing_preserved"])
                                    )
                                st.rerun()
                            except UrbanPiperConnectionError as exc:
                                st.error(str(exc))
                            except Exception as exc:
                                st.error(f"Automated update stopped: {exc}")
        except Exception as exc:
            st.error(f"UrbanPiper workspace error: {exc}")

elif active_workspace == "Exceptions":
    st.markdown("#### Exception centre")
    st.caption("Exceptions across all brand tabs are separated into source-data blockers, UrbanPiper target-mapping decisions and expected non-target records.")
    hard_blocks = [
        r for r in records
        if r["source_validation_status"] != "Validated"
        and r["sync_status"] != "Not a live UrbanPiper item — recipe builder only"
    ]
    component_warnings = [
        r for r in records
        if r["sync_status"] == "Not a live UrbanPiper item — recipe builder only"
        and r["source_validation_status"] != "Validated"
    ]
    qsr_rows = [r for r in records if r["sync_status"] == "Not applicable — QSR is not an UrbanPiper target"]

    a, b, c, d = st.columns(4)
    a.metric("Source-data hard blocks", len(hard_blocks))
    b.metric("Target mapping decisions", len(sync_review))
    c.metric("Recipe-builder data warnings", len(component_warnings))
    d.metric("Expected non-targets (QSR)", len(qsr_rows))

    if component_warnings:
        st.markdown("##### Recipe-builder-only data warnings")
        st.info(
            "These have been confirmed as recipe-builder-only and are excluded from UrbanPiper targets. "
            "Their ingredient data may still need correction wherever a live sellable item uses that component."
        )
        st.dataframe([{
            "Brand": r["brand"], "Workbook tab": r["brand_tab"],
            "Item": r["item"], "Type": r["item_type"],
            "Source validation": r["source_validation_status"],
            "Reasons": "; ".join(r["source_validation_reasons"]),
            "Workbook note": r["source_notes"],
        } for r in component_warnings], use_container_width=True, hide_index=True)

    if hard_blocks:
        st.markdown("##### Source-data hard blocks")
        st.error("These cannot be overridden to permit allergen publication. Correct the source or approval state, then re-run validation.")
        st.dataframe([{
            "Brand": r["brand"], "Workbook tab": r["brand_tab"],
            "Item": r["item"], "Type": r["item_type"], "PLU": r["plu"] or "—",
            "Review": r["review_status"], "Reasons": "; ".join(r["source_validation_reasons"]),
            "Workbook note": r["source_notes"],
        } for r in hard_blocks], use_container_width=True, hide_index=True)
    else:
        st.success("No source-data hard blocks across the uploaded workbook.")

    if sync_review:
        st.markdown("##### UrbanPiper mapping decisions")
        st.warning("These records are not automatically synced. Confirm a direct PLU, shared-flavour target or parent/variant relationship before dry-run eligibility.")
        st.dataframe([{
            "Brand": r["brand"], "Workbook tab": r["brand_tab"],
            "Item": r["item"], "Type": r["item_type"], "Direct PLU": r["plu"] or "—",
            "PLU classification": r["plu_status"],
            "Product/Modifier PLU check": r["plu_type_status"],
            "Candidate target": r["target_plu"] or "—",
            "UrbanPiper status": r["sync_status"], "Action required": "; ".join(r["sync_reasons"]),
        } for r in sync_review], use_container_width=True, hide_index=True)
    else:
        st.success("No unresolved UrbanPiper target mappings across the uploaded workbook.")

    if qsr_rows:
        with st.expander("Expected non-target records — QSR tab", expanded=False):
            st.info("No UrbanPiper PLU is expected for this QSR tab. These records can still undergo allergen source validation and are not treated as missing-PLU errors.")
            st.dataframe([{
                "Brand": r["brand"], "Workbook tab": r["brand_tab"],
                "Item": r["item"], "Source validation": r["source_validation_status"],
                "Review status": r["review_status"], "Allergens": ", ".join(r["allergens_present"]),
            } for r in qsr_rows], use_container_width=True, hide_index=True)

    st.markdown("---")
    st.markdown("##### Override policy")
    st.error("Critical allergen-source blocks are never overridable: missing or unresolved allergen declarations, unapproved source data, unresolved recipe mappings and unverified allergen status.")
    st.info(
        "Only non-critical operational exceptions may be considered for a controlled override. "
        "Production override requires a named approver separate from the requester, documented rationale, evidence, timestamp, affected item/PLU and immutable audit history. "
        "Override actions are intentionally disabled in this prototype because authenticated roles and persistent audit storage are not yet implemented."
    )

elif active_workspace == "Tag reference":
    st.markdown("#### Exact aggregator tag dictionary")
    st.caption("Tag names are based on the UrbanPiper inventory supplied by LKN. Automation must select the exact dropdown option, not merely type the tag.")
    st.dataframe([{
        "LKN regulated allergen": allergen,
        "Deliveroo": TAG_MAP["Deliveroo"].get(allergen, "—"),
        "Just Eat": TAG_MAP["Just Eat"].get(allergen, "Cereal-specific / nut-specific tag" if allergen in ("Cereals containing Gluten", "Nuts") else "—"),
        "Uber Eats": TAG_MAP["Uber Eats"].get(allergen, "—"),
    } for allergen in ALLERGENS], use_container_width=True, hide_index=True)
    with st.expander("Just Eat cereal-specific tags"):
        st.write([f"{k.title()}: {v}" for k, v in CEREAL_TAGS.items()])
    with st.expander("Just Eat nut-specific tags"):
        st.write([f"{k.title()}: {v}" for k, v in NUT_TAGS.items()])
    st.warning("Where approved data only identifies generic gluten or tree nuts and Just Eat requires a subtype, the item remains blocked for mapping review rather than guessing.")

elif active_workspace == "Exports & audit":
    st.markdown("#### Prepare a brand-specific UrbanPiper handover")
    st.write(
        "All selected workbook tabs have already been analysed together. Select the brand only at this stage because "
        "UrbanPiper menus and updates are brand-specific. Every included workbook tab belonging to the selected "
        "brand will be included in the handover."
    )
    selected_export_brand = st.selectbox(
        "Select brand for UrbanPiper",
        brand_options,
        index=None,
        placeholder="Choose a brand…",
        key="selected_export_brand",
    )
    export_records = [
        r for r in records if selected_export_brand and brand_family(r["brand_tab"]) == selected_export_brand
    ]
    st.caption(
        f"{len(export_records):,} records across "
        f"{len({r['brand_tab'] for r in export_records}):,} tabs selected for this brand."
        if selected_export_brand else "Choose a brand to prepare the handover."
    )
    st.write(
        "This is a proposed tag plan only. Items appear only after source validation, complete PLU/middleware "
        "checks and explicit brand-review approval. Every item still requires a live UrbanPiper PLU and item-name "
        "identity check before any tag is added."
    )
    tag_rows = build_tag_export(export_records)
    st.info(
        "Only items that have passed source validation, PLU/middleware checks and an explicit reviewer approval "
        "are included. A live UrbanPiper PLU/name read-back is still required before any future write."
    )
    tag_fields = [
        "Brand", "Workbook tab", "Internal menu item", "Item type", "Workbook PLU",
        "Approved UrbanPiper PLU", "Expected UrbanPiper item name",
        "Product/Modifier PLU check", "Live PLU/name verification", "Human mapping correction",
        "Aggregator", "Required tag", "Source validation", "Review status",
        "Reviewer decision", "Reviewed by", "Reviewed at",
    ]
    st.download_button(
        "Download approved brand dry-run tag plan (CSV)",
        data=csv_bytes(tag_rows, tag_fields),
        file_name=f"LKN_{(selected_export_brand or 'No_Brand_Selected').replace(' ', '_')}_UrbanPiper_Dry_Run.csv",
        mime="text/csv",
        disabled=not tag_rows,
    )

    audit_rows = [{
        "Source workbook": source_label,
        "Workbook version": workbook_fingerprint,
        "Source validation": r["source_validation_status"],
        "UrbanPiper status": r["sync_status"],
        "Review decision": r["review_decision"],
        "Reviewed by": r["reviewer"],
        "Reviewed at": r["reviewed_at"],
        "Review note": r["review_notes"],
        "Workbook scope note": r["source_notes"],
        "Brand": r["brand"], "Brand tab": r["brand_tab"], "Item": r["item"],
        "Type": r["item_type"], "Workbook PLU": r["plu"],
        "Approved UrbanPiper PLU": r.get("approved_target_plu") or r["plu"],
        "Approved UrbanPiper item name": r.get("approved_target_name") or r["middleware_name"],
        "Human mapping correction": "Yes" if r.get("manual_mapping_approved") else "No",
        "PLU classification": r["plu_status"], "Candidate target PLU": r["target_plu"],
        "Expected UrbanPiper item name": r["middleware_name"],
        "Product/Modifier PLU check": r["plu_type_status"],
        "Live PLU/name verification": r["identity_check_status"],
        "Middleware action": r["middleware_action"],
        "Middleware status": r["middleware_status"], "Review status": r["review_status"],
        "UrbanPiper update status": r.get("urbanpiper_update_status", ""),
        "UrbanPiper update outcome": r.get("urbanpiper_update_outcome", ""),
        "UrbanPiper update error": r.get("urbanpiper_update_error", ""),
        "UrbanPiper update attempted at": r.get("urbanpiper_update_attempted_at", ""),
        "UrbanPiper aggregators": ", ".join(map(str, r.get("urbanpiper_aggregator_scope", []) or [])),
        "UrbanPiper Save clicked": r.get("urbanpiper_save_clicked", ""),
        "UrbanPiper last read-back at": r.get("urbanpiper_last_readback_at", ""),
        "UrbanPiper read-back tags": ", ".join(map(str, r.get("urbanpiper_readback_tags", []) or [])),
        "UrbanPiper missing required tags": ", ".join(map(str, r.get("urbanpiper_missing_required_tags", []) or [])),
        "UrbanPiper unwanted allergen tags": ", ".join(map(str, r.get("urbanpiper_unwanted_allergen_tags", []) or [])),
        "UrbanPiper missing preserved tags": ", ".join(map(str, r.get("urbanpiper_missing_preserved_tags", []) or [])),
        "Approval mode": r.get("approval_mode", ""),
        "Allergens present": ", ".join(r["allergens_present"]),
        "Deliveroo tags": ", ".join(r["required_tags"]["Deliveroo"]),
        "Just Eat tags": ", ".join(r["required_tags"]["Just Eat"]),
        "Uber Eats tags": ", ".join(r["required_tags"]["Uber Eats"]),
        "Source block reasons": "; ".join(r["source_validation_reasons"]),
        "Sync review reasons": "; ".join(r["sync_reasons"]),
        "Approved source declarations": r["source_allergen_text"],
    } for r in export_records]
    audit_fields = list(audit_rows[0].keys()) if audit_rows else []
    st.download_button(
        "Download selected-brand audit and decision report (CSV)",
        data=csv_bytes(audit_rows, audit_fields),
        file_name=f"LKN_{(selected_export_brand or 'No_Brand_Selected').replace(' ', '_')}_Exception_Audit.csv",
        mime="text/csv",
        disabled=not audit_rows,
    )

    st.markdown("---")
    st.markdown("#### Rohit handover — data-source adapter")
    st.write(
        "The workbook reader is isolated from allergen rules and the UI. "
        "Rohit can add Google Sheets or BigQuery adapters that return the same normalized record fields. "
        "The UI and aggregator tag dictionary should not need to be rewritten."
    )
    st.markdown("#### Prototype limitations")
    st.caption(
        "Publishing is restricted to one saved, final-approved item per run. The hosted Publish Items "
        "page uses Playwright for exact PLU/name checks, aggregator-scoped tag comparison, Save, read-back "
        "verification and audit logging. Live batch publishing and source-data overrides remain disabled. "
        "Unresolved source or allergen checks cannot be bypassed."
    )

st.markdown("---")
st.caption(
    f"Workbook information: {source_notice} "
    "Central Approved Data and Rules are reference tabs. The app never changes allergen data in the LKN master sheet."
)
st.caption(
    "LKN Allergen Control Centre · Allergen data read-only · Reviewer decisions and publish outcomes audited."
)
