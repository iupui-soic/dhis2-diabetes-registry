#!/usr/bin/env python3
"""Which source variables of the release have no field in the registry?

WHY THIS EXISTS
---------------
The mapping dictionary lists every stage field with its source variable. It
does not say what was left out. This script reads the variable codes that
occur in the measurement and observation tables of the release, compares
them with the source variables named in the dictionary, and groups the ones
that have no stage field.

Only variable codes are read and written. No participant value is used.

USAGE
-----
    python3 metadata/source_variables_without_field.py "<mapping dictionary>.xlsx"
"""

import datetime
import json
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import pandas as pd  # noqa: E402

from common import aireadi  # noqa: E402

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RESULTS_DIR = os.path.join(HERE, "..", "7. verification data script", "results")


def dictionary_variables(path):
    """Source variables named in the Dictionary sheet (column 'Source variable')."""
    book = zipfile.ZipFile(path)
    sheets = [s.get("name") for s in ET.fromstring(book.read("xl/workbook.xml")).find(NS + "sheets")]
    sheet = ET.fromstring(book.read(f"xl/worksheets/sheet{sheets.index('Dictionary') + 1}.xml"))
    rows = []
    for row in sheet.iter(NS + "row"):
        cells = []
        for cell in row.findall(NS + "c"):
            inline, value = cell.find(NS + "is"), cell.find(NS + "v")
            if inline is not None:
                cells.append("".join(t.text or "" for t in inline.iter(NS + "t")))
            else:
                cells.append(value.text if value is not None else "")
        rows.append(cells)
    column = rows[0].index("Source variable")
    return {r[column].strip().lower() for r in rows[1:] if len(r) > column and r[column].strip()}


def source_variables():
    """Variable codes in the measurement and observation tables of the release."""
    codes = set()
    for table in ("measurement", "observation"):
        column = f"{table}_source_value"
        for chunk in pd.read_csv(aireadi.clinical_file(f"{table}.csv"), usecols=[column],
                                 dtype=str, chunksize=500000):
            codes |= set(chunk[column].dropna().str.split(",").str[0].str.strip().str.lower())
    return codes


def group(code):
    if re.search(r"(dat|ts|dattim\d*|date|_metadata)$", code):
        return "form dates, time stamps and form metadata"
    if re.match(r"rt[a-z]{2}_", code):
        return "retinal imaging forms"
    if code.startswith("mh"):
        return "medical history"
    return "other"


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    in_dictionary = dictionary_variables(sys.argv[1])
    in_source = source_variables()
    without_field = sorted(in_source - in_dictionary)
    groups = {}
    for code in without_field:
        groups.setdefault(group(code), []).append(code)
    summary = {
        "run_date": str(datetime.date.today()),
        "script": "metadata/source_variables_without_field.py",
        "source_variables": len(in_source),
        "with_a_stage_field": len(in_source & in_dictionary),
        "without_a_stage_field": len(without_field),
        "without_a_stage_field_by_group": {name: len(codes) for name, codes in groups.items()},
        "codes_by_group": groups,
        "note": "Some variables without a stage field are held as attributes, such as the year of birth.",
    }
    print(json.dumps({k: v for k, v in summary.items() if k != "codes_by_group"}, indent=1))
    path = os.path.join(RESULTS_DIR, f"source_variables_without_field_{summary['run_date']}.json")
    with open(path, "w") as fh:
        json.dump(summary, fh, indent=1)
    print(f"Results written to {path}")


if __name__ == "__main__":
    main()
