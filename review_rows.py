"""The Decisions list: one styled row per item, drawn in the browser so long lists stay fast."""
from __future__ import annotations

from typing import Any, Callable

import streamlit as st

_CSS = """
.list { font-family: 'Barlow', Arial, sans-serif; color: #171717; max-height: 720px; overflow-y: auto; }
.row { display: grid; grid-template-columns: 34px minmax(170px, 2.8fr) minmax(90px, .85fr) 76px minmax(110px, 1.15fr) minmax(150px, 1.6fr) 84px;
  gap: 14px; align-items: center; padding: 10px 8px 10px 2px; border-bottom: 1px solid #e5e6df;
  content-visibility: auto; contain-intrinsic-size: auto 66px; }
.head { position: sticky; top: 0; z-index: 1; background: #f7f7f4; padding-top: 4px; padding-bottom: 6px;
  font-family: 'Barlow Condensed', 'Arial Narrow', sans-serif; font-size: 11px; font-weight: 800;
  letter-spacing: .06em; color: #64665e; content-visibility: visible; }
.name { font-size: 15px; font-weight: 700; line-height: 1.25; overflow-wrap: anywhere; }
.tab { font-size: 14px; color: #64665e; margin-top: 3px; }
.cell { font-size: 14px; color: #292a26; overflow-wrap: anywhere; }
.pill { display: inline-block; border-radius: 999px; padding: 4px 9px; font-size: 11.5px; font-weight: 700; line-height: 1.2;
  font-family: 'Barlow Condensed', 'Arial Narrow', sans-serif; }
.approved { background: #e4f5e8; color: #176534; border: 1px solid #b4dfbf; }
.hold { background: #fff4d8; color: #805000; border: 1px solid #f1d28d; }
.rejected { background: #fde8e8; color: #9b2222; border: 1px solid #efb4b4; }
.pending { background: #f0f1d9; color: #505400; border: 1px solid #dce18a; }
.neutral { background: #eeeeea; color: #45463f; border: 1px solid #d8d9d1; }
input[type=checkbox] { width: 18px; height: 18px; margin: 0; accent-color: #171717; cursor: pointer; }
select, .note, textarea { font: inherit; font-size: 14px; color: #171717; background: #fff; border: 1px solid #cfd1c8; border-radius: 8px; }
select { width: 100%; height: 42px; padding: 0 8px; cursor: pointer; }
.note { height: 42px; cursor: pointer; }
.note.filled { font-weight: 700; border-color: #8c9400; background: #f8f9dc; }
textarea { grid-column: 2 / -1; box-sizing: border-box; width: 100%; min-height: 74px; padding: 8px; resize: vertical; }
:focus-visible { outline: 2px solid #8c9400; outline-offset: 1px; }
@media (max-width: 760px) {
  .head { display: none; }
  .row { grid-template-columns: 30px 1fr 1fr; gap: 8px 12px; content-visibility: visible; }
  .item, .status, textarea { grid-column: 2 / -1; }
  .plu, .choice { grid-column: 2; }
  .type, .note { grid-column: 3; }
}
"""

# Item text is only ever set as text, never as HTML.
_JS = """
const PREVIEW = {
  "Submit for approval": "Submit selected — pending apply",
  "Approve tags": "Approval selected — not saved",
  "Hold — awaiting PLU": "Hold selected — pending apply",
  "Reject": "Rejection selected — pending apply",
  "Return to review": "Return selected — pending apply",
  "Confirm recipe-builder only": "Confirming recipe-builder-only scope — not saved",
};
function tone(status) {
  const s = status.toLowerCase();
  if (status.includes("Approved")) return "approved";
  if (s.includes("hold")) return "hold";
  if (status.includes("Reject")) return "rejected";
  return ["awaiting", "decision", "pending", "selected", "not saved"].some(w => s.includes(w)) ? "pending" : "neutral";
}
function make(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}
export default function ({ data, parentElement, setStateValue }) {
  const root = parentElement.querySelector(".list");
  if (!data || root.dataset.version === String(data.version)) return;
  root.dataset.version = String(data.version);
  root.replaceChildren();
  root.scrollTop = 0;
  const edits = {};
  const send = (index, change) => {
    edits[index] = { ...edits[index], ...change };
    // Every edit since the list was drawn is sent, so quick clicks cannot be lost.
    setStateValue("edits", { version: data.version, rows: { ...edits } });
  };
  const head = make("div", "row head");
  ["", "ITEM", "PLU", "TYPE", "STATUS", "DECISION", "NOTES"].forEach(t => head.append(make("div", "", t)));
  const all = document.createDocumentFragment();
  all.append(head);
  data.rows.forEach((item, index) => {
    const now = { tick: false, decision: "No change", note: item.note, ...(data.current[index] || {}) };
    const row = make("div", "row");
    const tick = make("input"); tick.type = "checkbox"; tick.checked = now.tick;
    tick.setAttribute("aria-label", "Select " + item.item);
    tick.onchange = () => send(index, { tick: tick.checked });

    const name = make("div", "item");
    name.append(make("div", "name", item.item), make("div", "tab", item.tab));

    const status = make("div", "status");
    const pill = make("span");
    const showStatus = decision => {
      pill.textContent = PREVIEW[decision] || item.status;
      pill.className = "pill " + tone(pill.textContent);
    };
    status.append(pill);

    const choice = make("div", "choice");
    const select = make("select"); select.setAttribute("aria-label", "Decision for " + item.item);
    item.actions.forEach(a => select.append(new Option(a, a)));
    select.value = item.actions.includes(now.decision) ? now.decision : "No change";
    showStatus(select.value);
    select.onchange = () => {
      if (select.value !== "No change") tick.checked = true;
      showStatus(select.value);
      send(index, { decision: select.value, tick: tick.checked });
    };
    choice.append(select);

    const note = make("button", "note" + (now.note ? " filled" : ""), "Notes \\u25BE"); note.type = "button";
    note.setAttribute("aria-expanded", "false");
    let text = null;
    note.onclick = () => {
      if (!text) {
        text = make("textarea"); text.value = now.note; text.placeholder = "Add note or evidence\\u2026";
        text.setAttribute("aria-label", "Reviewer note for " + item.item);
        text.onchange = () => {
          now.note = text.value;
          note.classList.toggle("filled", Boolean(text.value.trim()));
          send(index, { note: text.value });
        };
        row.append(text); text.focus();
      } else { text.hidden = !text.hidden; text.style.display = text.hidden ? "none" : ""; }
      note.setAttribute("aria-expanded", String(!text.hidden));
    };
    row.append(tick, name, make("div", "cell plu", item.plu), make("div", "cell type", item.type), status, choice, note);
    all.append(row);
  });
  root.append(all);
}
"""

_component = st.components.v2.component(
    "lkn_review_rows", html='<div class="list"></div>', css=_CSS, js=_JS
)


def review_rows(
    rows: list[dict[str, Any]],
    current: dict[str, dict[str, Any]],
    version: str,
    on_edit: Callable[[dict[int, dict[str, Any]]], None],
    key: str = "review_rows",
) -> None:
    """Draw the rows and report every edit made since this version was drawn.

    rows: item, tab, plu, type, status, actions and note. current: ticks, decisions
    and notes that differ from the defaults, by row number.
    """
    def edited() -> None:
        edits = st.session_state[key].get("edits")
        if edits and edits.get("version") == version:
            on_edit({int(index): change for index, change in edits["rows"].items()})

    _component(
        key=key,
        data={"version": version, "rows": rows, "current": current},
        on_edits_change=edited,
    )
