#!/usr/bin/env python3
"""Calibration: does the August loader's request explain its higher rate?

Same instance, participants, stages, sequential client and timing as
scaling_benchmark.py (imported, not changed). Only the event request differs:
  august_request         500 events per batch, importStrategy=CREATE, no
                         reportMode, no event identifiers; the benchmark's events
  august_request_events  the same request, with only the numeric fields filled
Like the benchmark, it refuses an instance that already holds a tracked entity.
--dry-run describes one participant's events and posts nothing.
"""
import argparse, collections, datetime as dt, json, os, sys, time
from urllib.parse import urlparse
import scaling_benchmark as sb

BATCH = 500


def reshape(events, keep):
    for e in events:
        e.pop("event")
        if keep is not None:
            e["dataValues"] = [v for v in e["dataValues"] if v["dataElement"] in keep]
    return events


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--variant", required=True, choices=["august_request", "august_request_events"])
    a.add_argument("--participants", type=int, default=50)
    a.add_argument("--import-metadata"); a.add_argument("--out"); a.add_argument("--dry-run", action="store_true")
    a = a.parse_args()
    if urlparse(os.environ["BENCH_URL"]).hostname != "127.0.0.1":
        sys.exit("Only for the test instance on this machine.")
    c = sb.Client(); info = c.call("GET", "system/info")
    if not a.dry_run:
        sb.must_be_empty(c); sb.setup(c, a.import_metadata)
    p, dense, _ = sb.describe_program(c)
    des = {x["dataElement"]["id"]: x["dataElement"] for s in dense for x in s["programStageDataElements"]}
    numeric = {k for k, d in des.items() if d["valueType"] in ("INTEGER", "NUMBER") and not d.get("optionSet")}
    keep = numeric if a.variant == "august_request_events" else None
    if a.dry_run:
        _, ev = sb.participant(p, dense, 0); full = len(json.dumps(ev)); ev = reshape(ev, keep)
        names = {s["id"]: s["name"] for s in dense}; n = collections.defaultdict(list)
        for e in ev: n[names[e["programStage"]]].append(len(e["dataValues"]))
        for k, v in sorted(n.items()): print(f"{k}: {len(v)} events, {sum(v)/len(v):.1f} fields")
        print("bytes per event: benchmark", full // len(ev), "variant", len(json.dumps(ev)) // len(ev)); return
    lat, fields, n = [], 0, 0
    sampler = sb.Sampler(); sampler.start(); t0 = time.perf_counter()
    for i in range(a.participants):
        tei, events = sb.participant(p, dense, i)
        sb.post(c, {"trackedEntities": [tei]}, "TRACKED_ENTITY", 1)
        reshape(events, keep)
        for k in range(0, len(events), BATCH):
            b = events[k:k + BATCH]; t = time.perf_counter()
            r = c.call("POST", "tracker", params={"async": "false", "importStrategy": "CREATE"}, json={"events": b})
            lat.append(time.perf_counter() - t)
            if r.get("status") not in ("OK", "SUCCESS") or (r.get("stats") or {}).get("created") != len(b):
                sys.exit(f"import not confirmed: {json.dumps(r)[:3000]}")
            n += len(b); fields += sum(len(e["dataValues"]) for e in b)
    s = time.perf_counter() - t0
    res = {"variant": a.variant, "dhis2_version": info.get("version"), "revision": info.get("revision"),
           "run_date": dt.date.today().isoformat(), "participants": a.participants, "events": n, "workers": 1,
           "batch": BATCH, "import_strategy": "CREATE", "event_identifiers": "assigned by the server",
           "report_mode": "server default", "fields_per_event": round(fields / n, 2), "seconds": round(s, 1),
           "events_per_s": round(n / s, 1), "batch_latency": sb.stats(lat), "load_resources": sampler.stop(),
           "retried_responses": dict(c.retries)}
    with open(a.out, "w") as fh: json.dump(res, fh, indent=1)
    print(json.dumps(res, indent=1))


if __name__ == "__main__":
    main()
