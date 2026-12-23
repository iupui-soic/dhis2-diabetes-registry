#!/usr/bin/env python3
"""What is lost when five-minute glucose is stored as 15-, 30- or 60-minute events?

Reads source files only;
nothing is sent to DHIS2. Writes aggregate numbers only.

For each event width it reports
  * events written, and raw readings per event
  * share of the raw glucose variance that the bin means no longer carry
  * largest participant-level error in time below, in and above range when it
    is rebuilt from the stored percentages and reading counts
  * share of raw excursions still visible, by three routes: the bin mean, the
    stored minimum or maximum, and the stored list of flagged times
  * share of fast changes (30 mg/dL or more across 15 minutes) whose bin
    still shows a range of 30 mg/dL or more

An excursion is a run of readings beyond the threshold spanning at least 15
minutes (Danne 2017; Battelino 2019). A run ends at a reading back inside the
threshold or at a gap of more than 15 minutes. "Recovered from times" uses
only the list of flagged times, as a registry user would have to.

USAGE (from the repository root, or with --csv anywhere)
  python3 resolution_sensitivity.py                       # AI-READI, all participants
  python3 resolution_sensitivity.py --csv cgm_open.csv    # columns id,time,gl
"""
import argparse, json, os, sys
import numpy as np
import pandas as pd

WIDTHS = (15, 30, 60)
THRESHOLDS = {"below 70": ("lt", 70), "below 54": ("lt", 54),
              "above 180": ("gt", 180), "above 250": ("gt", 250)}
MIN_SPAN, MAX_GAP = 15, 15
NOISE = 0.5            # minutes of timestamp jitter tolerated
LIST_GAP = 7.5         # a longer gap in a list of flagged times ends the run


def load_aireadi(repo):
    sys.path.insert(0, repo)
    from common import aireadi
    manifest = aireadi.load_manifest("wearable_blood_glucose")
    for pid, rows in sorted(manifest.items()):
        out = []
        for row in rows:
            path = aireadi.resolve("wearable_blood_glucose", row.get("glucose_filepath"))
            if not path:
                continue
            with open(path) as fh:
                for r in json.load(fh)["body"]["cgm"]:
                    tf = r["effective_time_frame"]
                    ts = tf.get("date_time") or tf["time_interval"]["start_date_time"]
                    v = r["blood_glucose"]["value"]
                    # markers stand just outside the sensor range, for excursions only
                    out.append((ts, 401 if v == "High" else 39 if v == "Low" else v))
        if out:
            d = pd.DataFrame(out, columns=["time", "gl"])
            d["time"] = pd.to_datetime(d["time"], utc=True).dt.tz_localize(None)
            yield pid, d


def load_csv(path):
    d = pd.read_csv(path, parse_dates=["time"])
    for pid, g in d.groupby("id"):
        yield pid, g[["time", "gl"]]


def runs(minutes, flag, max_gap):
    """(first, last) index of each run of flagged readings."""
    out, start = [], None
    for i in range(len(flag)):
        if flag[i]:
            if start is None or minutes[i] - minutes[i - 1] > max_gap + NOISE:
                if start is not None:
                    out.append((start, i - 1))
                start = i
        elif start is not None:
            out.append((start, i - 1)); start = None
    if start is not None:
        out.append((start, len(flag) - 1))
    return out


def analyse(people):
    tot = {w: dict(events=0, ss_within=0.0, tir_err=0.0,
                   mean_seen={k: 0 for k in THRESHOLDS}, ext_seen={k: 0 for k in THRESHOLDS},
                   fast_seen=0) for w in WIDTHS}
    ss_total = 0.0
    n = people_n = fast_n = 0
    exc_n = {k: 0 for k in THRESHOLDS}
    exc_time = {k: 0 for k in THRESHOLDS}       # recovered from the list of flagged times
    short_n = {k: 0 for k in THRESHOLDS}
    for _, d in people:
        d = d[pd.to_numeric(d["gl"], errors="coerce").notna()].sort_values("time")
        d = d.drop_duplicates("time")
        if len(d) < 24:
            continue
        people_n += 1
        g = d["gl"].astype(float).to_numpy()
        t = (d["time"] - pd.Timestamp("2000-01-01")).dt.total_seconds().to_numpy() / 60
        n += len(g)
        ss_total += ((g - g.mean()) ** 2).sum()

        exc = {}
        for name, (op, lim) in THRESHOLDS.items():
            flag = g < lim if op == "lt" else g > lim
            all_runs = runs(t, flag, MAX_GAP)
            exc[name] = [(a, b) for a, b in all_runs if t[b] - t[a] >= MIN_SPAN - NOISE]
            short_n[name] += len(all_runs) - len(exc[name])
            exc_n[name] += len(exc[name])
            tf = t[flag]
            listed = {(tf[a], tf[b]) for a, b in runs(tf, np.ones(len(tf), bool), LIST_GAP)
                      if tf[b] - tf[a] >= MIN_SPAN - NOISE}
            exc_time[name] += sum((t[a], t[b]) in listed for a, b in exc[name])

        # fast change: a pair of readings about 15 minutes apart, 30 mg/dL or more
        j = np.searchsorted(t, t + 15 - 1.5)
        ok = j < len(t)
        i = np.arange(len(t))[ok]; j = j[ok]
        near = np.abs(t[j] - t[i] - 15) <= 1.5
        i, j = i[near], j[near]
        big = np.abs(g[j] - g[i]) >= 30
        i, j = i[big], j[big]
        fast_n += len(i)

        for w in WIDTHS:
            b = np.floor(t / w).astype(int)
            u, inv = np.unique(b, return_inverse=True)
            s = pd.Series(g).groupby(inv).agg(["mean", "min", "max", "count"]).to_numpy()
            mean, lo, hi, cnt = s.T
            T = tot[w]
            T["events"] += len(u)
            T["ss_within"] += ((g - mean[inv]) ** 2).sum()
            pct = pd.Series((g >= 70) & (g <= 180)).groupby(inv).mean().to_numpy()
            rebuilt = (np.round(100 * pct, 1) * cnt).sum() / cnt.sum()
            T["tir_err"] = max(T["tir_err"], abs(rebuilt - 100 * ((g >= 70) & (g <= 180)).mean()))
            for name, (op, lim) in THRESHOLDS.items():
                for a, z in exc[name]:
                    k = inv[a:z + 1]
                    T["mean_seen"][name] += bool((mean[k] < lim).any() if op == "lt" else (mean[k] > lim).any())
                    T["ext_seen"][name] += bool((lo[k] < lim).any() if op == "lt" else (hi[k] > lim).any())
            T["fast_seen"] += int(((hi - lo)[inv[i]] >= 30).sum()) if len(i) else 0

    pc = lambda a, b: round(100 * a / b, 1) if b else None
    return {
        "participants": people_n, "readings": int(n),
        "excursions_15min": exc_n, "runs_shorter_than_15min": short_n,
        "fast_change_pairs": int(fast_n),
        "excursions_recovered_from_flagged_times_pct": {k: pc(exc_time[k], exc_n[k]) for k in THRESHOLDS},
        "by_width": {w: {
            "events": int(T["events"]), "readings_per_event": round(n / T["events"], 1),
            "variance_lost_by_means_pct": pc(T["ss_within"], ss_total),
            "max_tir_error_points": round(T["tir_err"], 3),
            "excursions_seen_in_mean_pct": {k: pc(T["mean_seen"][k], exc_n[k]) for k in THRESHOLDS},
            "excursions_seen_in_min_max_pct": {k: pc(T["ext_seen"][k], exc_n[k]) for k in THRESHOLDS},
            "fast_changes_with_range_30_pct": pc(T["fast_seen"], fast_n),
        } for w, T in tot.items()},
    }


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--csv"); p.add_argument("--repo", default=".")
    p.add_argument("--out", default="resolution_sensitivity.json")
    a = p.parse_args()
    res = analyse(load_csv(a.csv) if a.csv else load_aireadi(a.repo))
    print(json.dumps(res, indent=1))
    with open(a.out, "w") as fh:
        json.dump(res, fh, indent=1)
