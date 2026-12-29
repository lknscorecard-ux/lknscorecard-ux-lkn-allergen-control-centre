"""Minimal read-only XLSX value reader using the Python standard library.

It reads stored cell values (not formula recalculation) and intentionally never
writes to the workbook. The LKN prototype uses values from Approved data and
PLU/status fields from the brand tabs.
"""
from __future__ import annotations

import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Any

MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_DOC = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS = {"m": MAIN, "r": REL_DOC, "p": PKG_REL}


def _col_index(cell_ref: str) -> int:
    letters = re.match(r"([A-Z]+)", cell_ref.upper())
    if not letters:
        return 0
    n = 0
    for ch in letters.group(1):
        n = n * 26 + ord(ch) - 64
    return n - 1


def _text_from_rich(node: ET.Element) -> str:
    return "".join(t.text or "" for t in node.findall(".//m:t", NS))


class ReadOnlyXlsx:
    def __init__(self, path: str):
        self.path = path
        self.zf = zipfile.ZipFile(path, "r")
        self.shared_strings = self._load_shared_strings()
        self.sheet_paths = self._load_sheet_paths()

    def _load_shared_strings(self) -> list[str]:
        try:
            root = ET.fromstring(self.zf.read("xl/sharedStrings.xml"))
        except KeyError:
            return []
        return [_text_from_rich(si) for si in root.findall("m:si", NS)]

    def _load_sheet_paths(self) -> dict[str, str]:
        wb_root = ET.fromstring(self.zf.read("xl/workbook.xml"))
        rel_root = ET.fromstring(self.zf.read("xl/_rels/workbook.xml.rels"))
        rels = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rel_root.findall("p:Relationship", NS)}
        result = {}
        for sh in wb_root.findall("m:sheets/m:sheet", NS):
            name = sh.attrib["name"]
            rel_id = sh.attrib[f"{{{REL_DOC}}}id"]
            target = rels[rel_id]
            if target.startswith("/"):
                target = target.lstrip("/")
            else:
                target = posixpath.normpath(posixpath.join("xl", target))
            result[name] = target
        return result

    @property
    def sheet_names(self) -> list[str]:
        return list(self.sheet_paths)

    def read_sheet(self, name: str) -> list[list[Any]]:
        if name not in self.sheet_paths:
            raise KeyError(f"Worksheet not found: {name}")
        root = ET.fromstring(self.zf.read(self.sheet_paths[name]))
        cells: dict[tuple[int, int], Any] = {}
        max_row = max_col = 0
        for row in root.findall(".//m:sheetData/m:row", NS):
            r_idx = int(row.attrib.get("r", "1")) - 1
            max_row = max(max_row, r_idx + 1)
            for cell in row.findall("m:c", NS):
                ref = cell.attrib.get("r", "A1")
                c_idx = _col_index(ref)
                max_col = max(max_col, c_idx + 1)
                typ = cell.attrib.get("t")
                v = cell.find("m:v", NS)
                value: Any = None
                if typ == "inlineStr":
                    inline = cell.find("m:is", NS)
                    value = _text_from_rich(inline) if inline is not None else ""
                elif v is not None and v.text is not None:
                    raw = v.text
                    if typ == "s":
                        try:
                            value = self.shared_strings[int(raw)]
                        except (ValueError, IndexError):
                            value = raw
                    elif typ == "b":
                        value = raw == "1"
                    elif typ == "str" or typ == "e":
                        value = raw
                    else:
                        # Keep numeric values textual; PLUs and labels are text in source data.
                        try:
                            value = int(raw) if re.fullmatch(r"-?\d+", raw) else float(raw)
                        except ValueError:
                            value = raw
                if value is not None:
                    cells[(r_idx, c_idx)] = value
        matrix = [[None for _ in range(max_col)] for _ in range(max_row)]
        for (r, c), value in cells.items():
            matrix[r][c] = value
        return matrix

    def close(self):
        self.zf.close()
