import threading
import time
import unittest

from bulk_publish import BulkPublish
from urbanpiper_connector import AtlasMatchError, UrbanPiperBrowserConnector, UrbanPiperConnectionError

MILK, EGGS, SOYA = "allergy-milk", "allergy-eggs", "allergy-soybeans"


class FakeBrowser:
    """Atlas with one tag list per PLU, and the real session lock."""

    def __init__(self, live, errors=None, save_errors=None, on_open=None):
        self.live, self.errors, self.save_errors = live, errors or {}, save_errors or {}
        self.on_open = on_open or (lambda plu: None)
        self.opened, self.lock = [], UrbanPiperBrowserConnector("/tmp/lkn-test-profile")
        self.lock.claim_operator("reviewer")
        self.transfer_operator, self.operator_status = self.lock.transfer_operator, self.lock.operator_status

    def search_and_open_item(self, plu, name, item_type):
        self.opened.append(plu)
        self.on_open(plu)
        if plu in self.errors:
            raise self.errors[plu]
        return {"selected_tags": list(self.live[plu])}

    def update_current_item(self, required, authorised_plu):
        if authorised_plu in self.save_errors:
            raise UrbanPiperConnectionError(self.save_errors[authorised_plu])
        before = list(self.live[authorised_plu])
        wanted = [tag for tags in required.values() for tag in tags]
        self.live[authorised_plu] = [t for t in before if not t.startswith("allergy-") or t in wanted]
        self.live[authorised_plu] += [t for t in wanted if t not in before]
        after = self.live[authorised_plu]
        return {
            "before": {"selected_tags": before},
            "staged": {"current": {"selected_tags": after}, "diff": {
                "add": [(t, "Deliveroo", t) for t in after if t not in before], "remove": []}},
            "save": {"save_clicked": after != before}, "verified": {"selected_tags": after},
            "verified_diff": {"add": [], "remove": []}, "missing_preserved": [], "is_verified": True,
        }


def jobs(*plus):
    return [{
        "key": plu, "record": {"item": plu, "plu": plu, "item_type": "Product"},
        "base": {"decision": "Approved for mapping", "reviewer": "SG"},
        "platforms": ["Deliveroo"], "required": {"Deliveroo": [MILK]},
    } for plu in plus]


class BulkPublishTests(unittest.TestCase):
    def finish(self, browser, items, persist=lambda job, payload: True, decisions=None, source=lambda: True, **extra):
        approved = {job["key"]: job["base"] for job in items}
        run = BulkPublish(
            browser, items, "reviewer", None, persist,
            load_decisions=decisions or (lambda: approved), source_unchanged=source, **extra,
        )
        self.assertTrue(run.start())
        deadline = time.time() + 10
        while run.active and time.time() < deadline:
            time.sleep(0.005)
        self.assertFalse(run.active)
        return run.snapshot()

    def test_large_run_publishes_everything_and_returns_the_session(self):
        plus = [f"P{i}" for i in range(1000)]
        browser, saved, noted = FakeBrowser({p: [] for p in plus}), [], []
        state = self.finish(
            browser, jobs(*plus), persist=lambda job, payload: saved.append(job["key"]) or True,
            write_notes=lambda items: noted.extend(key for key, _r, _p in items) or "",
        )
        self.assertEqual((state["done"], state["stopped_because"], state["remaining_keys"]), (1000, "", []))
        self.assertEqual({r["outcome"] for r in state["results"]}, {"published"})
        self.assertEqual((saved, noted), (plus, plus))
        self.assertEqual(browser.operator_status("reviewer"), "owned")

    def test_existing_warnings_are_never_removed(self):
        browser, saved = FakeBrowser({"P1": [EGGS, SOYA, "dietary-vegetarian"]}), []
        state = self.finish(browser, jobs("P1"), persist=lambda job, payload: saved.append(payload) or True)
        self.assertEqual(set(browser.live["P1"]), {EGGS, SOYA, "dietary-vegetarian", MILK})
        self.assertEqual(state["results"][0]["held"], [EGGS, SOYA])
        self.assertEqual(saved[0]["urbanpiper_removals_held"], [EGGS, SOYA])

    def test_uncertain_save_stops_and_the_rest_is_left_for_resuming(self):
        browser = FakeBrowser({p: [] for p in ("P1", "P2", "P3")}, save_errors={"P2": "SAVE MAY HAVE BEEN CLICKED: x"})
        state = self.finish(browser, jobs("P1", "P2", "P3"))
        self.assertEqual([r["outcome"] for r in state["results"]], ["published", "check"])
        self.assertEqual(state["remaining_keys"], ["P3"])
        self.assertIn("P2 may have been saved", state["stopped_because"])

    def test_different_names_are_skipped_without_stopping(self):
        plus = [f"P{i}" for i in range(30)]
        errors = {p: AtlasMatchError("0 exact matches for PLU", ["Other name"]) for p in plus[:29]}
        state = self.finish(FakeBrowser({"P29": []}, errors=errors), jobs(*plus))
        self.assertEqual(state["results"][0]["same_plu_names"], ["Other name"])
        self.assertEqual((state["done"], state["results"][-1]["outcome"]), (30, "published"))

    def test_repeated_atlas_failures_pause_the_run(self):
        plus = [f"P{i}" for i in range(30)]
        state = self.finish(FakeBrowser({}, errors={p: RuntimeError("Items page not detected") for p in plus}), jobs(*plus))
        self.assertEqual(state["done"], 5)
        self.assertIn("Check the UrbanPiper connection", state["stopped_because"])

    def test_changed_master_sheet_stops_before_anything_is_opened(self):
        browser = FakeBrowser({"P1": []})
        state = self.finish(browser, jobs("P1"), source=lambda: False)
        self.assertEqual((browser.opened, state["done"]), ([], 0))
        self.assertIn("master sheet changed", state["stopped_because"])

    def test_master_sheet_and_approvals_are_checked_again_during_the_run(self):
        now, answers = [0.0], iter([True, False])
        browser = FakeBrowser({"P1": [], "P2": []}, on_open=lambda plu: now.__setitem__(0, now[0] + 601))
        state = self.finish(browser, jobs("P1", "P2"), source=lambda: next(answers), clock=lambda: now[0])
        self.assertEqual((browser.opened, state["remaining_keys"]), (["P1"], ["P2"]))

    def test_brief_sheets_failure_is_retried_and_a_lasting_one_stops(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise ConnectionError
            return True

        self.assertEqual(self.finish(FakeBrowser({"P1": []}), jobs("P1"), source=flaky, retry_wait=0)["done"], 1)
        calls.clear()
        state = self.finish(FakeBrowser({"P1": []}), jobs("P1"), source=lambda: 1 / 0, retry_wait=0)
        self.assertEqual(state["done"], 0)
        self.assertIn("could not be checked", state["stopped_because"])

    def test_withdrawn_approval_is_not_published(self):
        items = jobs("P1", "P2")
        browser = FakeBrowser({"P1": [], "P2": []})
        state = self.finish(browser, items, decisions=lambda: {
            "P1": {"decision": "Rejected — do not publish"}, "P2": items[1]["base"]})
        self.assertEqual([r["outcome"] for r in state["results"]], ["not_changed", "published"])
        self.assertEqual(browser.opened, ["P2"])

    def test_unsaved_register_stops_the_run(self):
        state = self.finish(FakeBrowser({"P1": [], "P2": []}), jobs("P1", "P2"), persist=lambda job, payload: False)
        self.assertEqual((state["done"], state["remaining_keys"]), (1, ["P2"]))
        self.assertIn("record this change manually", state["results"][0]["detail"])

    def test_pause_finishes_the_current_item(self):
        holder, opened = {}, threading.Event()
        browser = FakeBrowser({"P1": [], "P2": []}, on_open=lambda plu: (opened.set(), holder["ready"].wait(5)))
        holder["ready"], items = threading.Event(), jobs("P1", "P2")
        run = BulkPublish(browser, items, "reviewer", None, lambda j, p: True,
                          lambda: {j["key"]: j["base"] for j in items}, lambda: True)
        run.start(); opened.wait(5)
        self.assertEqual(browser.operator_status("reviewer"), "busy")
        run.pause(); holder["ready"].set()
        while run.active:
            time.sleep(0.005)
        self.assertEqual((run.snapshot()["done"], run.snapshot()["stopped_because"]), (1, "Paused."))

    def test_only_the_session_holder_can_start(self):
        run = BulkPublish(FakeBrowser({}), [], "someone else", None, None, dict, lambda: True)
        self.assertFalse(run.start())


if __name__ == "__main__":
    unittest.main()
