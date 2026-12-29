import unittest

from google_sheets_source import GoogleSheetsWorkbook
from master_sheet_notes import NOTE_HEADER, publish_note, write_publish_notes


HEADER = ["Menu item", "Item type (Product / Modifier)", "PLU", "Middleware item name", NOTE_HEADER, "Middleware status"]


class FakeSheet:
    def __init__(self, title, rows):
        self.title, self.rows, self.writes = title, rows, []

    def get_all_values(self, value_render_option=None):
        return [list(row) for row in self.rows]

    def batch_get(self, ranges):
        found = []
        for item in ranges:
            row = self.rows[int(item.split(":")[0][1:]) - 1][:5]
            while row and row[-1] == "":
                row = row[:-1]
            found.append([row] if row else [])
        return found

    def batch_update(self, updates, value_input_option=None):
        assert value_input_option == "RAW"
        for update in updates:
            assert update["range"][0] == "E"
            self.rows[int(update["range"][1:]) - 1][4] = update["values"][0][0]
            self.writes.append(update["range"])


class FakeBook:
    def __init__(self, *sheets):
        self.sheets = {sheet.title: sheet for sheet in sheets}

    def worksheets(self):
        return list(self.sheets.values())

    def worksheet(self, title):
        return self.sheets[title]


def book():
    return FakeBook(FakeSheet("Byron", [
        ["BYRON"], ["key"], ["approved"], HEADER, ["BEEF BURGERS", "", "", "", "", ""],
        ["Chilli", "Product", "BYBBPBCB01", "CHILLI", "", "Ready to map"],
        ["Shared dip", "Modifier", "", "", "Shared flavour PLU: ABC", "Uses shared flavour PLU"],
        ["Classic", "Product", "BYBBPBCLB01", "CLASSIC", "", "Ready to map"],
    ]))


def entry(row, item, plu, note="UrbanPiper: updated"):
    return {"key": item, "record": {"brand_tab": "Byron", "source_row": row, "item": item, "plu": plu}, "note": note}


class MasterSheetNotesTests(unittest.TestCase):
    def test_notes_do_not_change_the_source_fingerprint(self):
        source = book()
        before = GoogleSheetsWorkbook(source).fingerprint
        write_publish_notes(source, [entry(6, "Chilli", "BYBBPBCB01"), entry(8, "Classic", "BYBBPBCLB01")])
        self.assertEqual(source.sheets["Byron"].writes, ["E6", "E8"])
        self.assertEqual(GoogleSheetsWorkbook(source).fingerprint, before)
        source.sheets["Byron"].rows[5][4] = "Shared flavour PLU: XYZ"
        self.assertNotEqual(GoogleSheetsWorkbook(source).fingerprint, before)

    def test_only_the_matching_row_and_free_cells_are_written(self):
        source = book()
        outcome = write_publish_notes(source, [
            entry(7, "Shared dip", ""), entry(8, "Chilli", "BYBBPBCB01"), entry(6, "Chilli", "BYBBPBCB01"),
        ])
        self.assertEqual(outcome, {"written": ["Chilli"], "skipped": ["Shared dip", "Chilli"]})
        self.assertEqual(source.sheets["Byron"].writes, ["E6"])
        again = write_publish_notes(source, [entry(6, "Chilli", "BYBBPBCB01", "UrbanPiper: already correct")])
        self.assertEqual(again["written"], ["Chilli"])
        self.assertEqual(source.sheets["Byron"].rows[5][4], "UrbanPiper: already correct")

    def test_note_is_written_for_verified_results_only(self):
        payload = {
            "urbanpiper_update_status": "Verified", "urbanpiper_save_clicked": True, "reviewer": "SG",
            "urbanpiper_last_readback_at": "2026-12-29T14:55:00+00:00",
            "urbanpiper_aggregator_scope": ["Deliveroo", "Uber Eats"],
        }
        self.assertEqual(
            publish_note(payload),
            "UrbanPiper: updated and verified 29 Dec 2026 · Deliveroo, Uber Eats · approved by SG",
        )
        self.assertIn("already correct, checked", publish_note({**payload, "urbanpiper_save_clicked": False}))
        self.assertEqual(publish_note({**payload, "urbanpiper_update_status": "Not verified — check Atlas before retry"}), "")


if __name__ == "__main__":
    unittest.main()
