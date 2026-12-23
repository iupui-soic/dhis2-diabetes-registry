#!/usr/bin/env python3
"""Are the exported clock times UTC?

Two physiological or physical rhythms are compared with the two possible
readings of each file's own hour labels:
  sleep        share of sleep (light, deep, rem minutes) that falls between
               22:00 and 08:00 local time
  temperature  hour of the daily maximum of indoor temperature, which should
               fall in the afternoon or evening
H_utc   the labels are UTC, so local = label converted to the site's zone
H_local the labels are already local, so local = label
The between-site contrast needs no assumption about bedtime: Birmingham is two
hours ahead of Seattle and San Diego, so in UTC labels its rhythm comes two
hours EARLIER, and in local labels at the same hour.
Each participant counts once (circular mean); sites are summarised with a
bootstrap 95% interval. Daylight saving is handled by the time zone database.
Reads source files only; writes aggregate numbers only.

USAGE (repository root, .env set):  python3 diurnal_check.py
"""
import argparse, json, sys
import numpy as np
import pandas as pd

ZONE = {"UAB": "America/Chicago", "UCSD": "America/Los_Angeles", "UW": "America/Los_Angeles"}
REPS = 2000


def circ(hours, weights=None):
    z = np.average(np.exp(2j * np.pi * np.asarray(hours) / 24), weights=weights)
    return (np.angle(z) * 24 / (2 * np.pi)) % 24


def summary(values, rng):
    v = np.asarray(values, float)
    m = circ(v)
    boot = np.array([circ(rng.choice(v, len(v))) for _ in range(REPS)])
    d = (boot - m + 12) % 24 - 12
    return {"participants": len(v), "mean_hour": round(m, 2),
            "ci95": [round((m + q) % 24, 2) for q in np.percentile(d, [2.5, 97.5])]}


def sleep_minutes(path):
    """One timestamp per minute asleep, as labelled in the file."""
    with open(path) as fh:
        rec = json.load(fh)["body"]["sleep"]
    seen = {(r["effective_time_frame"]["time_interval"]["start_date_time"],
             r["effective_time_frame"]["time_interval"]["end_date_time"])
            for r in rec if r.get("sleep_stage_state") in ("light", "deep", "rem")}
    out = [pd.date_range(a, b, freq="min", inclusive="left") for a, b in seen if a < b]
    return out[0].append(out[1:]) if out else pd.DatetimeIndex([], tz="UTC")


def temperature_peaks(path):
    """Start of the warmest clock hour of each complete labelled day."""
    with open(path) as fh:
        skip = next((i for i, x in enumerate(fh) if x.startswith("ts,")), None)
    if skip is None:
        return pd.DatetimeIndex([], tz="UTC")
    d = pd.read_csv(path, skiprows=skip, usecols=["ts", "temp"], on_bad_lines="skip")
    d["ts"] = pd.to_datetime(d["ts"], errors="coerce", utc=True)
    d["temp"] = pd.to_numeric(d["temp"], errors="coerce")
    h = d.dropna().set_index("ts")["temp"].resample("h").mean().dropna()
    g = h.groupby(h.index.floor("D"))
    return pd.DatetimeIndex([x.idxmax() for _, x in g if len(x) == 24])


def analyse(records):
    """records: iterable of (site, kind, DatetimeIndex as labelled)."""
    rng = np.random.default_rng(42)
    rows = []
    for site, kind, idx in records:
        if not len(idx):
            continue
        lab = idx.hour + idx.minute / 60
        loc = idx.tz_convert(ZONE[site])
        loc = loc.hour + loc.minute / 60
        night = lambda h: 100 * np.mean((h >= 22) | (h < 8))
        rows.append((site, kind, circ(lab), circ(loc), night(lab), night(loc)))
    d = pd.DataFrame(rows, columns=["site", "kind", "label", "local", "night_label", "night_local"])
    out = {}
    for (kind, site), g in d.groupby(["kind", "site"]):
        e = {"as_labelled": summary(g["label"], rng), "converted_to_local": summary(g["local"], rng)}
        if kind == "sleep":
            e["sleep_at_night_pct_if_labels_are_local"] = round(g["night_label"].mean(), 1)
            e["sleep_at_night_pct_if_labels_are_utc"] = round(g["night_local"].mean(), 1)
        out.setdefault(kind, {})[site] = e
    for kind, g in d.groupby("kind"):
        a, b = g[g.site == "UAB"]["label"].to_numpy(), g[g.site != "UAB"]["label"].to_numpy()
        if len(a) and len(b):
            lag = lambda x, y: (circ(y) - circ(x) + 12) % 24 - 12
            boot = [lag(rng.choice(a, len(a)), rng.choice(b, len(b))) for _ in range(REPS)]
            out[kind]["pacific_minus_central_hours"] = {
                "observed": round(lag(a, b), 2), "ci95": [round(x, 2) for x in np.percentile(boot, [2.5, 97.5])],
                "expected_if_utc": 2, "expected_if_local": 0}
    return out


def dataset(repo):
    sys.path.insert(0, repo)
    from common import aireadi
    site = pd.read_csv(aireadi.participants_file(), sep="\t", dtype=str).set_index("person_id")["clinical_site"]
    for modality, column, kind, fn in (
            ("wearable_activity_monitor", "sleep_filepath", "sleep", sleep_minutes),
            ("environment", "env_sensor_filepath", "temperature", temperature_peaks)):
        for pid, rows in sorted(aireadi.load_manifest(modality).items()):
            for row in rows:
                path = aireadi.resolve(modality, row.get(column))
                if path and site.get(pid) in ZONE:
                    yield site[pid], kind, fn(path)
                    break


if __name__ == "__main__":
    p = argparse.ArgumentParser(); p.add_argument("--repo", default="."); p.add_argument("--out", default="diurnal_check.json")
    a = p.parse_args()
    res = analyse(dataset(a.repo))
    print(json.dumps(res, indent=1))
    with open(a.out, "w") as fh:
        json.dump(res, fh, indent=1)
