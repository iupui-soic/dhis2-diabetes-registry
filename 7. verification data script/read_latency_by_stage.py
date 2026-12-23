#!/usr/bin/env python3
"""Read latency against data volume, measured on the loaded registry.

WHY THIS EXISTS
---------------
The registry holds one total volume. How latency behaves across total volumes
needs a separate installation loaded to several sizes, which is what
scaling_benchmark.py does. What can be measured on the registry without
writing anything is how two kinds of read request respond to the volume that
already differs inside it:

  * retrieving one participant's events from one stage, for stages that hold
    between 73,001 and 870,911 events, and
  * asking the server for the total count of events in each of those stages.

If retrieval of a participant slowed with the size of the stage, a larger
cohort would slow every request. If it follows only the number of events
returned, the cost of a participant stays the same as the cohort grows.

WHAT IT DOES
------------
Read requests only. It draws a fixed random sample of participants, issues
one request per participant and stage in random order, and times each one.
It then times a count request per stage three times. Aggregate timings only
are written to results/; no participant identifier or value is kept.

USAGE
-----
    python3 "7. verification data script/read_latency_by_stage.py"
    python3 "7. verification data script/read_latency_by_stage.py" --participants 20
"""

import argparse
import datetime
import json
import os
import random
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from common import dhis2  # noqa: E402
from common import metadata_uids as M  # noqa: E402

STAGES = (
    "Wearable - SpO2",
    "Wearable - Calories",
    "Wearable - Stress",
    "Wearable - Heart Rate",
    "CGM - Glucose",
    "Environment - Humidity",
    "Wearable - Activity",
)
SEED = 20261222
PAGE_SIZE = 500
RESULTS_DIR = os.path.join(HERE, "results")


def quantiles(values):
    """Median, quartiles and 95th percentile in milliseconds."""
    ordered = sorted(values)
    if not ordered:
        return None
    pick = lambda q: ordered[min(len(ordered) - 1, int(round(q * (len(ordered) - 1))))]
    return {"median_ms": round(1000 * statistics.median(ordered), 1),
            "q1_ms": round(1000 * pick(0.25), 1), "q3_ms": round(1000 * pick(0.75), 1),
            "p95_ms": round(1000 * pick(0.95), 1), "requests": len(ordered)}


def spearman(xs, ys):
    """Rank correlation, with average ranks for ties."""
    def ranks(values):
        order = sorted(range(len(values)), key=values.__getitem__)
        out = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = (i + j) / 2 + 1
            i = j + 1
        return out
    rx, ry = ranks(xs), ranks(ys)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den = (sum((a - mx) ** 2 for a in rx) * sum((b - my) ** 2 for b in ry)) ** 0.5
    return round(num / den, 3) if den else None


def least_squares(xs, ys):
    """Intercept and slope of y on x."""
    mx, my = statistics.mean(xs), statistics.mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if not sxx:
        return None, None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return my - slope * mx, slope


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--participants", type=int, default=100)
    args = parser.parse_args()

    session = dhis2.get_session(read_only=True)
    registry = M.load(session)
    stage_uids = {name: registry.stage(name) for name in STAGES}

    entities = dhis2.fetch_all_pages(
        session, "tracker/trackedEntities",
        {"program": M.PROGRAM_UID, "fields": "trackedEntity,attributes[attribute,value]"},
        ("trackedEntities", "instances"),
    )
    # Only participants loaded from the source: an entity without the person
    # identifier is not part of the loaded dataset (a test record, for instance).
    teis = sorted(
        e["trackedEntity"] for e in entities
        if any(a.get("attribute") == M.PERSON_ID_ATTR_UID and a.get("value")
               for a in e.get("attributes", []))
    )
    rng = random.Random(SEED)
    sample = rng.sample(teis, min(args.participants, len(teis)))

    # Total events per stage, timed three times each.
    counts, count_seconds = {}, {}
    for name, uid in stage_uids.items():
        count_seconds[name] = []
        for _ in range(3):
            t0 = time.perf_counter()
            body = dhis2.get_json(session, "tracker/events", {
                "program": M.PROGRAM_UID, "programStage": uid, "orgUnitMode": "ALL",
                "pageSize": 1, "totalPages": "true", "fields": "event"})
            count_seconds[name].append(time.perf_counter() - t0)
            pager = body.get("pager") or body
            counts[name] = pager.get("total")
        print(f"count {name}: {counts[name]} events, "
              f"{statistics.median(count_seconds[name]):.2f}s", flush=True)

    # One participant, one stage, one request; random order over all pairs.
    pairs = [(tei, name) for tei in sample for name in STAGES]
    rng.shuffle(pairs)
    timings = {name: [] for name in STAGES}
    for index, (tei, name) in enumerate(pairs, start=1):
        t0 = time.perf_counter()
        body = dhis2.get_json(session, "tracker/events", {
            "program": M.PROGRAM_UID, "programStage": stage_uids[name],
            "trackedEntity": tei, "fields": dhis2.EVENT_FIELDS,
            "order": "createdAt:asc", "page": 1, "pageSize": PAGE_SIZE})
        seconds = time.perf_counter() - t0
        returned = len(dhis2.extract_items(body, "events", "instances"))
        timings[name].append((returned, seconds))
        if index % 100 == 0:
            print(f"[{index}/{len(pairs)}] requests timed", flush=True)

    per_stage = []
    xs, ys = [], []
    for name in STAGES:
        with_events = [(n, s) for n, s in timings[name] if n]
        row = {"stage": name, "events_in_stage": counts[name],
               "count_request_seconds": round(statistics.median(count_seconds[name]), 2),
               "participants_with_events": len(with_events),
               "participants_without_events": len(timings[name]) - len(with_events),
               "full_pages": sum(n >= PAGE_SIZE for n, _ in with_events)}
        if with_events:
            row["events_returned_median"] = statistics.median(n for n, _ in with_events)
            row.update(quantiles([s for _, s in with_events]))
        empty = [s for n, s in timings[name] if not n]
        if empty:
            row["empty_response_median_ms"] = round(1000 * statistics.median(empty), 1)
        per_stage.append(row)
        xs += [n for n, _ in with_events]
        ys += [s for _, s in with_events]

    intercept, slope = least_squares(xs, ys)
    medians = [(r["events_in_stage"], r["median_ms"]) for r in per_stage if "median_ms" in r]
    summary = {
        "run_date": str(datetime.date.today()),
        "script": "7. verification data script/read_latency_by_stage.py",
        "dhis2_version": dhis2.get_json(session, "system/info").get("version"),
        "method": (f"read requests only, one client, sequential; {len(sample)} of "
                   f"{len(teis)} participants drawn with seed {SEED}; one request per "
                   f"participant and stage "
                   f"(page size {PAGE_SIZE}, loader field list) in random order; "
                   f"count request per stage three times, median reported"),
        "per_stage": per_stage,
        "across_requests": {
            "requests_with_events": len(xs),
            "spearman_latency_vs_events_returned": spearman(xs, ys),
            "least_squares_intercept_ms": round(1000 * intercept, 1) if intercept is not None else None,
            "least_squares_ms_per_event": round(1000 * slope, 3) if slope is not None else None,
        },
        "across_stages": {
            "spearman_median_latency_vs_events_in_stage": spearman(
                [a for a, _ in medians], [b for _, b in medians]),
            "spearman_count_seconds_vs_events_in_stage": spearman(
                [r["events_in_stage"] for r in per_stage],
                [r["count_request_seconds"] for r in per_stage]),
        },
    }
    print(json.dumps(summary, indent=1))
    if args.participants >= 100:
        os.makedirs(RESULTS_DIR, exist_ok=True)
        path = os.path.join(RESULTS_DIR, f"read_latency_by_stage_{summary['run_date']}.json")
        with open(path, "w") as fh:
            json.dump(summary, fh, indent=1)
        print(f"Results written to {path}")


if __name__ == "__main__":
    main()
