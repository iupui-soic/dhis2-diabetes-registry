#!/usr/bin/env python3
"""Build cgm_open.csv, the open glucose data behind the upper half of Table R4.

Downloads two example datasets of the iglu R package (GPL-2): 5 adults with type
2 diabetes and 19 with diabetes or prediabetes (Hall et al. 2018).
Needs: pip install pyreadr pandas.  Then: resolution_sensitivity.py --csv cgm_open.csv
"""
import tempfile, urllib.request, os
import pandas as pd, pyreadr
BASE = "https://raw.githubusercontent.com/irinagain/iglu/master/data/"
parts = []
for name in ("example_data_5_subject", "example_data_hall"):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, name + ".rda")
        urllib.request.urlretrieve(BASE + name + ".rda", path)
        parts.append(next(iter(pyreadr.read_r(path).values()))[["id", "time", "gl"]].astype({"id": str}))
pd.concat(parts).to_csv("cgm_open.csv", index=False)
