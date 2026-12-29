import unittest

from batch_publish import completion_label, keep_existing_warnings, run_batch
from urbanpiper_connector import calculate_tag_diff


def job(name, tags=("a",), item_type="Product"):
    return {
        "key": name,
        "record": {"item": name, "plu": name, "item_type": item_type},
        "base": {"reviewer": "Rohit"},
        "platforms": ["Deliveroo"],
        "required": {"Deliveroo": ["b"]},
        "reviewed_tags": list(tags),
    }


class FakeBrowser:
    def __init__(self, live=None, fail=None, verified=True):
        self.live, self.fail, self.verified = live or {}, fail or {}, verified
        self.opened, self.updated = [], []

    def search_and_open_item(self, plu, name, item_type):
        self.opened.append((plu, item_type))
        return {"selected_tags": self.live.get(plu, ["a"])}

    def update_current_item(self, required, authorised_plu):
        if authorised_plu in self.fail:
            raise RuntimeError(self.fail[authorised_plu])
        self.updated.append(authorised_plu)
        return {
            "before": {"selected_tags": ["a"]},
            "staged": {"current": {"selected_tags": ["a", "b"]}, "diff": {"add": [("b", "Deliveroo", "b")], "remove": []}},
            "save": {"save_clicked": True},
            "verified": {"selected_tags": ["a", "b"]},
            "verified_diff": {"add": [], "remove": []},
            "missing_preserved": [],
            "is_verified": self.verified,
        }


class BatchPublishTests(unittest.TestCase):
    def run_jobs(self, browser, jobs, persist=lambda job, payload: True, owner=lambda: True):
        return [r["outcome"] for r in run_batch(browser, jobs, persist, owner)]

    def test_products_and_modifiers_publish_in_order_and_are_audited(self):
        browser, saved = FakeBrowser(), []
        outcomes = self.run_jobs(
            browser, [job("P1"), job("M1", item_type="Modifier")],
            persist=lambda j, payload: saved.append((j["key"], payload["urbanpiper_update_status"], payload["reviewer"])) or True,
        )
        self.assertEqual(outcomes, ["published", "published"])
        self.assertEqual(browser.opened, [("P1", "Product"), ("M1", "Modifier")])
        self.assertEqual(saved, [("P1", "Verified", "Rohit"), ("M1", "Verified", "Rohit")])

    def test_item_changed_since_review_is_skipped_without_update(self):
        browser = FakeBrowser(live={"P1": ["a", "new"]})
        self.assertEqual(self.run_jobs(browser, [job("P1"), job("P2")]), ["not_changed", "published"])
        self.assertEqual(browser.updated, ["P2"])

    def test_uncertain_save_stops_the_run(self):
        browser = FakeBrowser(fail={"P1": "SAVE MAY HAVE BEEN CLICKED: check"})
        self.assertEqual(self.run_jobs(browser, [job("P1"), job("P2")]), ["check", "not_started"])
        self.assertEqual(browser.updated, [])

    def test_failure_before_save_continues(self):
        browser = FakeBrowser(fail={"P1": "Stopped before Save: no option"})
        self.assertEqual(self.run_jobs(browser, [job("P1"), job("P2")]), ["not_changed", "published"])

    def test_unverified_result_stops_the_run(self):
        self.assertEqual(self.run_jobs(FakeBrowser(verified=False), [job("P1"), job("P2")]), ["check", "not_started"])

    def test_failed_audit_or_lost_session_stops_the_run(self):
        self.assertEqual(
            self.run_jobs(FakeBrowser(), [job("P1"), job("P2")], persist=lambda j, p: False),
            ["published", "not_started"],
        )
        self.assertEqual(self.run_jobs(FakeBrowser(), [job("P1")], owner=lambda: False), ["not_started"])

    def test_unconfirmed_removals_stay_live_while_missing_warnings_are_added(self):
        live = ["allergy-milk", "allergen-milk", "allergen-MILK", "dietary-vegetarian"]
        required = {"Deliveroo": ["allergy-mustard"], "Just Eat": [], "Uber Eats": []}
        removals = calculate_tag_diff(required, live)["remove"]
        self.assertEqual(set(removals), {"allergy-milk", "allergen-milk", "allergen-MILK"})
        safe = calculate_tag_diff(keep_existing_warnings(required, removals), live)
        self.assertEqual(safe["remove"], [])
        self.assertEqual([tag for tag, _p, _o in safe["add"]], ["allergy-mustard"])

    def test_unchanged_item_completes_and_records_kept_warnings(self):
        class Unchanged(FakeBrowser):
            def update_current_item(self, required, authorised_plu):
                return {**super().update_current_item(required, authorised_plu), "save": {"save_clicked": False}}

        saved = []
        results = run_batch(
            Unchanged(), [{**job("P1"), "held": ["allergy-milk"]}],
            lambda j, p: saved.append(p) or True, lambda: True,
        )
        self.assertEqual(results[0]["outcome"], "already_correct")
        self.assertEqual(saved[0]["urbanpiper_update_status"], "Verified")
        self.assertFalse(saved[0]["urbanpiper_save_clicked"])
        self.assertEqual(saved[0]["urbanpiper_removals_held"], ["allergy-milk"])
        self.assertEqual(
            completion_label(saved[0]),
            "Up to date · no change needed · extra warnings kept: allergy-milk",
        )


if __name__ == "__main__":
    unittest.main()
