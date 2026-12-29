# LKN Allergen Control Centre — prototype

## Purpose

A product-by-product tool to review approved LKN allergen data, prepare aggregator tag changes, and then update UrbanPiper with an auditable approval process.

## Agreed operating workflow

1. Read the current LKN master allergen Google Sheet (read-only). An XLSX upload remains available as a fallback. Analyse all supported brand tabs together.
2. Automatically derive each product's and modifier's allergen declarations and required Deliveroo, Just Eat and Uber Eats tags from the approved master source. Run source, recipe-link, PLU/type, duplicate and tag-mapping validation.
3. Review flagged blockers individually. Resolve source or mapping issues where possible; keep unresolved or rejected items on hold individually.
4. Move reviewed items with resolved blockers into the final-approval queue. Items with no blockers go directly to that queue.
5. Make a separate final approval decision for each eligible product or modifier. Save each decision and its audit event in the Google Sheets register.
6. Use Publish Items for reviewer-controlled hosted browser updates. The hosted Streamlit app launches the existing Playwright connector in headless Chromium on the Streamlit server. Complete the first UrbanPiper login/MFA in the compact authorisation dialog: fields are detected automatically and each step has one Continue action. After sign-in, use Continue to Atlas to follow the exact Lean Kitchen Network → Atlas → Menu → Items navigation; Refresh UrbanPiper reloads the actual hosted page if the business selector is still loading. The server-side browser profile is reused while that app instance remains available. The local desktop launchers remain available for development, but are not required for hosted publishing.
7. For a live single-item test, the app accepts only the exact PLU stored in that item's saved final approval, requires explicit aggregator selection and a per-run confirmation, stages the exact approved tag difference, clicks Save only when exactly one visible Save/Update control can be identified, reloads the item, verifies all required allergen tags and preserved unrelated tags, then records the result in the Google Sheets audit log. If the Save control is missing or ambiguous, it stops without clicking.
8. Integrate the wider scraper/API process when ready to read menus in bulk, compare current tags against the approved source, support removals and bulk publishing, and record post-upload verification.

An unresolved item stays on hold individually. It must not stop other products from progressing.

## Allergen data and source review

- The approved LKN allergen declarations are the reference for tag decisions.
- The user considers the allergen declarations in the current master workbook correct. Provenance, source-link and middleware mapping issues are being cleaned up separately.
- Those provenance or mapping flags must be reviewed and recorded, but must not automatically prevent other products from being approved.
- The application generates the aggregator tag sets directly from the approved LKN source and tag dictionary. The master sheet remains the allergen source of truth.
- The LKN source-based approval stage does not require reviewers to re-enter live UrbanPiper details. The separate UrbanPiper workspace can now search and inspect an individual live item through the tested browser session after source-based approval.
- Reviewers resolve flagged source/mapping blockers and make a separate final approval decision for each eligible product or modifier.
- Preserve the original automated warnings and the reviewer decision in the audit record.
- Do not infer or invent an allergen or a tag. Where the approved source or tag mapping is incomplete, keep the affected item on hold.

## Current application controls

- Upload once and analyse the source workbook. The Workbook tab scope selector controls which tabs contribute to dashboard totals, review queues, exceptions and exports.
- QSR tabs are excluded from reporting by default to avoid skewing operational counts, but remain available to re-include at any time. Excluding a tab does not modify the source workbook or delete its data.
- The Publish workspace includes a whole-menu batch preview for one exact brand tab. It plans up to 60 finally approved, source-validated items and displays held rows. This is preview-only; it does not yet create a live update queue.
- Initial menu-run pacing is planned as one browser worker, a configurable 10-second pause between products and up to three attempts per product. These are provisional pilot settings, not confirmed UrbanPiper rate limits.
- Decisions defaults to **All brands** and **All items**, so reviewers can see the complete workload and previously saved approvals without opening brands one by one. Reviewers can narrow the view to a brand or workbook tab when needed.
- Review status counters cover total items, needs review, ready for approval, awaiting approval, on hold, approved, rejected and other/non-target records. Counts follow the selected brand and workbook-tab scope, not the item-list queue filter.
- Use the sidebar hierarchy: Dashboard (including Item Finder), Items → Decisions, Publish Items (including hosted UrbanPiper connection), Reports → Exports & Audits, and Reference & Rules → Exceptions.
- The Decisions workspace shows the latest saved decision per item across the selected scope and a separate append-only audit history with each saved action. Both can be downloaded.
- In Decisions, choosing a row action selects that product or modifier. The source panel displays approved LKN allergen declarations and automatically generated aggregator tags. No manual live UrbanPiper verification is required in this phase.
- Use “Submit for approval” after reviewing and documenting a resolvable mapping/scope blocker; the item then waits for a separate final decision. Items with no blockers can go directly to “Approve tags”.
- “Approve tags” is a separate final decision for one product or modifier. The app takes the PLU and item name from the master source; it does not ask the reviewer to re-enter live UrbanPiper details.
- Hold and Reject can be applied to multiple selected items. Submit, Return and final approval are product-by-product actions.
- Final approval routes to Publish Items. The Publish table automatically lists only saved, final-approved, source-validated direct-PLU items. Publishing confirmation selects the exact approved item and aggregators; it is not a second approval decision.
- Already-mapped products remain eligible for tag approval because their existing allergen tags may need updating.
- Exclude recipe-builder-only rows only after a reviewer confirms they are not live platform items.
- Current reviewer decisions and an append-only per-item audit log are stored in Google Sheets. Audit events are written and read back first; only a confirmed event is applied as a decision. The Current Decisions tab is then updated as a convenient latest-state projection. If that projection write fails, the app restores the latest decision from the audit history on reload. If the audit event cannot be confirmed, the new decision is not applied. The register is loaded by workbook fingerprint when the app starts and can be refreshed to pick up another reviewer's updates. The test-publish simulation remains session-only.
- The workbook is read-only; the application does not write back to the source workbook.
- The hosted Publish Items workspace reuses the tested Playwright product search, exact item-title/PLU search check, React Select Tags comparison, ADD / REMOVE / KEEP / PRESERVE logic, unique Save control, reload/read-back verification and Google Sheets audit write. Chromium runs inside the hosted Streamlit server. The compact authorisation dialog detects sign-in/MFA fields, provides one Continue action per step, and offers semantic navigation to Atlas after sign-in. It contains no screen-coordinate controls. The browser profile is stored in that server's private app-data folder and is not copied from a Mac. A process-level operator lease prevents two reviewers from controlling the shared browser at once and expires after 30 minutes of inactivity.
- The supplied LKN wordmark is included in the repository and shown at the top-right of the app. The UI uses Barlow for body text and Barlow Condensed for headings as a visual match to the tall, condensed logo lettering; replace these with official brand fonts if LKN supplies font files or a brand guideline.
- Roy's Deliveroo scraper has a documented adapter contract in `docs/DELIVEROO_SCRAPER_CONTRACT.md`. The scraper itself has not yet been merged because its source code and a sample result are still needed.
- Streamlit Community Cloud requires the Linux packages in `packages.txt`. The hosted connector installs its Playwright Chromium binary on first connection if it is not already present. If the host container is rebuilt or its private profile is lost, an authorised reviewer must sign in again through Publish Items.

- For each approved item, the connector compares the selected Atlas allergen-tag chips with the complete approved LKN requirement and calculates ADD / REMOVE / KEEP / PRESERVE.
- ADD selects missing exact platform-qualified options. REMOVE removes only recognised LKN allergen tags that are not required by the approved source, including obsolete allergen variants and duplicate chips. KEEP retains correct allergen tags. PRESERVE retains tags outside the known allergen dictionary (for example operational tags such as "dummy").
- The connector does not clear the entire Tags field. The automated live workflow handles one exact, finally approved PLU per run. The PLU opened in Atlas must match the PLU saved in the approval register, and the reviewer must explicitly select aggregators and confirm the item before running. It applies only the calculated tag difference, preserves unrelated tags, detects one exact visible Save/Update control, reloads the same PLU/name and verifies the saved result. It stops without saving if the item editor or Save control is ambiguous. The outcome is written to the Google Sheets audit log. Live batch publishing remains disabled.
- Tag changes are enabled only for items with a saved final approval. Read-only inspection can be used for unique PLU items that are not yet approved.
- The Publish Items stage requires explicit selection of the exact approved products/modifiers and aggregator scope. Selecting a brand or workbook tab alone does not select any products for publishing. The confirmation control is reset whenever the item or aggregator selection changes.
- Live batch publishing must use this same item-level and aggregator-level scope; there is no default whole-catalogue publish.
- Direct API scraping/comparison, automated live batch publishing and unattended publishing remain future work. A future durable worker must checkpoint each item, verify every read-back, stop after repeated failures, and resume without replaying already verified products.

## Future workbook and scraper rules

- Meal deals and drinks are intended to be excluded in the next workbook version Rohit prepares. Do not apply these new exclusions to the current workbook.
- Meal-deal modifiers remain eligible for tag management.
- Rohit's scraper is a later post-upload verification stage, not a prerequisite for starting tag approvals or uploads.

## Run locally

Requires Python 3.11+ and the approved local Google Sheets configuration in `.streamlit/secrets.toml`.

For local development or an authorised desktop fallback, use the team launch scripts. Hosted publishing is performed directly from the Streamlit Publish Items page:

- macOS: `bash scripts/run_local_mac.sh`
- Windows: `scripts\\run_local_windows.bat`

See [Local UrbanPiper setup](docs/LOCAL_URBANPIPER_SETUP.md) for the optional desktop development workflow. The hosted app uses its own server-side Playwright profile; do not copy a browser profile or session file from the Mac to the host.

## Google Sheets approval register

The app reads the LKN master allergen Google Sheet by default and requires a separate Google Sheets approval register before it enables reviewer verification, menu-level approval or Apply decisions. Configure both spreadsheet IDs and the service account in Streamlit Secrets using the instructions in `docs/GOOGLE_SHEETS_SETUP.md`. The app creates two tabs automatically: `Current Decisions` (latest state per item and workbook version) and `Audit Log` (append-only event history). Do not rename the tabs or edit their header rows. The service account needs Editor access to the spreadsheet. Credentials must never be committed to GitHub or shared in chat.

Each saved record includes the workbook fingerprint, item identity, reviewer, timestamp, decision, verification flags, review notes, expected tag snapshot and source-validation context. A changed workbook receives a different fingerprint, so earlier approvals are not silently applied to a new workbook version.

## Data-source architecture

Google Sheets is the primary source adapter for the LKN master allergen data. The master is read-only; the separate approval register stores decisions and audit events. An XLSX upload remains available as a fallback. The app uses a normalised internal record model and interchangeable source adapters so BigQuery can replace Google Sheets later without rewriting the dashboard, review flow or tag dictionary.

## On-demand GitHub-hosted runner preflight

The repository includes a manually triggered **LKN hosted worker preflight** workflow. It launches a clean headless Chromium session on a temporary GitHub-hosted runner and checks that the UrbanPiper login host is reachable. It does not sign in, restore browser state, open an Atlas item, edit tags, or write to Google Sheets.

Read-only Google Sheets verification runs when all three GitHub Actions repository secrets are configured:
- `LKN_MASTER_SPREADSHEET_ID` — the existing LKN master allergen spreadsheet ID.
- `LKN_APPROVAL_REGISTER_SPREADSHEET_ID` — the existing separate approval-register spreadsheet ID.
- `LKN_GCP_SERVICE_ACCOUNT_JSON` — the service-account JSON used by the app.

The preflight uses read-only Sheets OAuth access for both spreadsheets. The service account must already have Viewer access to the master and access to the approval register. The application itself uses its separate register adapter to save decisions and audit events; the hosted preflight never writes to either spreadsheet.

While the workflow is on the feature branch, changes to its workflow/script files automatically trigger the preflight. After the workflow is merged to the default branch, it can also be started from **GitHub → Actions → LKN hosted worker preflight → Run workflow**. This is an on-demand bridge/test only: GitHub-hosted runners are temporary and do not retain browser sessions between jobs. Do not add UrbanPiper cookies or storage-state secrets until LKN has approved a secure session bootstrap and rotation procedure.

## Tests

```bash
python -m py_compile app.py allergen_engine.py xlsx_reader.py approval_store.py google_sheets_source.py
python -m unittest discover -s tests -v
```

## Data protection

- Do not commit the production LKN allergen workbook, supplier specifications, credentials, browser profiles or screenshots.
- The bundled LKN demo workbook must contain synthetic data only.
- Keep the deployed Streamlit app restricted to named viewers.
- Host and process the production source workbook only in an environment approved by LKN.
