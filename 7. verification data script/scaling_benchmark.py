#!/usr/bin/env python3
"""Loading rate, query latency, resource use and analytics against data volume.

Writes SYNTHETIC participants to a separate TEST instance and never reads
AI-READI. It refuses the registry's host name and any instance that already
holds a tracked entity, so it cannot write into a loaded registry even when
both run on one machine.

Run it against an empty DHIS2 instance on any machine with Docker, once with
the registry's own build and once with a stable release, so that the version is
the only difference. benchmark_instance/run_on_server.sh starts such an instance
and calls this script. By hand:

  export BENCH_URL=http://127.0.0.1:8081 BENCH_USER=admin BENCH_PASS=district
  python3 scaling_benchmark.py --confirm-test-instance --local --analytics \
      --import-metadata ../metadata/diabetes_registry_program.json \
      --levels 100,500,1000,2280

--import-metadata  import the program and give the user its organisation units
--local            the script runs on the server: sample CPU, memory and disk
--analytics        generate the analytics tables after each level and keep the
                   server's own messages, including the one that names a failure
--analytics-levels 100,500   generate them only at these levels (default: all)
--min-free-gib N   stop loading below N GiB of free disk; skip analytics when
                   the new tables, sized from the last ones, would not fit;
                   leave with exit code 3 when analytics eats into half of N
--workers 1,4,8    compare a sequential client with concurrent ones (reads)
"""
import argparse, datetime as dt, hashlib, json, os, random, shutil, statistics, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse
import requests

PRODUCTION = {"t2d-registry.plhi.us"}
HOURS, BATCH, REPEATS = 230, 200, 30
RETRY = {429, 502, 503, 504}
ALPHA = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
# The field list the loader reads back, as in read_latency_by_stage.py.
EVENT_FIELDS = ("event,programStage,orgUnit,enrollment,trackedEntity,"
                "occurredAt,createdAt,status,dataValues[dataElement,value]")
local = threading.local()


class LowDisk(Exception):
    pass


def uid(*parts):
    h = hashlib.sha256("\x1f".join(map(str, ("bench",) + parts)).encode()).digest()
    return ALPHA[h[0] % 52] + "".join(ALPHA[b % 62] for b in h[1:11])


class Client:
    def __init__(self):
        self.base = os.environ["BENCH_URL"].rstrip("/") + "/api"
        self.auth = (os.environ["BENCH_USER"], os.environ["BENCH_PASS"])
        self.retries = {}
        self.lock = threading.Lock()

    def call(self, method, path, quiet=False, **kw):
        if not hasattr(local, "s"):
            local.s = requests.Session(); local.s.auth = self.auth
        for attempt in range(6):
            r = local.s.request(method, f"{self.base}/{path}", timeout=1800, **kw)
            if r.status_code not in RETRY or attempt == 5:
                if r.status_code >= 400 and not quiet:   # the server's own words, for the person running this
                    sys.stderr.write(f"{method} {path} -> HTTP {r.status_code}\n{r.text[:3000]}\n")
                r.raise_for_status()
                return r.json() if r.content else {}
            with self.lock:
                self.retries[r.status_code] = self.retries.get(r.status_code, 0) + 1
            time.sleep(2 ** attempt)


def pct(values, q):
    v = sorted(values)
    return round(v[min(len(v) - 1, int(q * len(v)))], 4) if v else None


def stats(values):
    return {"n": len(values), "p50_s": pct(values, .5), "p95_s": pct(values, .95), "max_s": pct(values, 1)}


def total_of(body, *keys):
    pager = body.get("pager") or body
    if pager.get("total") is not None:
        return pager["total"]
    return max((len(body.get(k) or []) for k in keys), default=0)


def must_be_empty(c):
    """A registry holds tracked entities; a new test instance holds none."""
    types = c.call("GET", "trackedEntityTypes", params={"paging": "false", "fields": "id"})["trackedEntityTypes"]
    for t in types:
        body = c.call("GET", "tracker/trackedEntities", params={
            "trackedEntityType": t["id"], "orgUnitMode": "ALL", "pageSize": 1, "totalPages": "true",
            "fields": "trackedEntity"})
        n = total_of(body, "trackedEntities", "instances")
        if n:
            sys.exit(f"This instance already holds {n} tracked entities. The benchmark only writes to an empty "
                     "test instance. Nothing was written.")


def setup(c, path):
    """Import the exported program and put the benchmark user at the root of its organisation units."""
    with open(path, encoding="utf-8") as fh:
        package = json.load(fh)
    r = c.call("POST", "metadata", params={"importStrategy": "CREATE_AND_UPDATE", "atomicMode": "ALL"}, json=package)
    report = r.get("response") or r
    if report.get("status") != "OK":
        sys.exit(f"metadata import not confirmed: {json.dumps(report)[:3000]}")
    roots = [{"id": o["id"]} for o in package["organisationUnits"] if not o.get("parent")]
    me = c.call("GET", "me", params={"fields": "id"})["id"]
    c.call("PATCH", f"users/{me}", headers={"Content-Type": "application/json-patch+json"},
           data=json.dumps([{"op": "add", "path": f"/{k}", "value": roots} for k in
                            ("organisationUnits", "dataViewOrganisationUnits", "teiSearchOrganisationUnits")]))
    del local.s                     # the open session still holds the user without organisation units
    return report.get("stats")


def describe_program(c):
    p = c.call("GET", "programs", params={"filter": "name:eq:Diabetes Registry", "paging": "false",
               "fields": "id,trackedEntityType[id],organisationUnits[id],programStages[id,name,"
                         "programStageDataElements[dataElement[id,name,valueType,optionSet[options[code]]]]]"})["programs"]
    if not p:
        sys.exit("The Diabetes Registry program is not in this instance. Add --import-metadata <file>.")
    p = p[0]
    norm = lambda s: s.replace("\u2013", "-")
    stages = {norm(s["name"]): s for s in p["programStages"]}
    dense = [s for n, s in stages.items() if n.startswith(("Wearable", "Environment", "CGM - Glucose")) and "Sleep" not in n]
    return p, dense, stages["CGM - Glucose"]


def participant(p, dense, i):
    rng = random.Random(i)
    ou = rng.choice(p["organisationUnits"])["id"]
    start = dt.datetime(2024, 1, 1) + dt.timedelta(days=rng.randrange(300))
    tei, enr = uid("tei", i), uid("enr", i)
    events = []
    for s in dense:
        for h in range(HOURS):
            t = start + dt.timedelta(hours=h)
            values = []
            for x in s["programStageDataElements"]:
                d = x["dataElement"]
                if d.get("optionSet"):
                    v = rng.choice(d["optionSet"]["options"])["code"]
                elif d["valueType"] == "INTEGER":
                    v = rng.randrange(60)
                elif d["valueType"] == "NUMBER":
                    v = round(rng.uniform(0, 100), 2)
                elif "Timestamps" in d["name"]:
                    v = ", ".join(f"{t.hour:02d}:{m:02d}:00" for m in range(0, rng.choice([0, 5, 20])))
                else:
                    v = t.strftime("%Y-%m-%d %H:%M UTC")
                if v != "":
                    values.append({"dataElement": d["id"], "value": str(v)})
            events.append({"event": uid("ev", i, s["id"], h), "program": p["id"], "programStage": s["id"],
                           "trackedEntity": tei, "enrollment": enr, "orgUnit": ou, "status": "COMPLETED",
                           "occurredAt": t.isoformat(), "dataValues": values})
    day = start.date().isoformat()
    return ({"trackedEntity": tei, "trackedEntityType": p["trackedEntityType"]["id"], "orgUnit": ou,
             "enrollments": [{"enrollment": enr, "program": p["id"], "orgUnit": ou, "enrolledAt": day,
                              "occurredAt": day, "status": "ACTIVE"}]}, events)


def post(c, payload, kind, expect):
    r = c.call("POST", "tracker", params={"async": "false", "importStrategy": "CREATE_AND_UPDATE", "reportMode": "FULL"}, json=payload)
    s = r["bundleReport"]["typeReportMap"][kind]["stats"]
    if r["status"] not in ("OK", "SUCCESS") or s["created"] != expect:
        raise SystemExit(f"import not confirmed: {r['status']} {s}")


class Sampler(threading.Thread):
    """CPU, memory and disk of the whole machine, once a second."""
    def __init__(self):
        super().__init__(daemon=True); self.cpu, self.mem, self.on = [], [], True
        import psutil; self.ps = psutil; self.d0 = psutil.disk_io_counters()

    def run(self):
        while self.on:
            self.cpu.append(self.ps.cpu_percent(1)); self.mem.append(self.ps.virtual_memory().used / 2**30)

    def stop(self):
        self.on = False; self.join(); d = self.ps.disk_io_counters()
        return {"cpu_mean_pct": round(sum(self.cpu) / max(1, len(self.cpu)), 1), "cpu_p95_pct": pct(self.cpu, .95),
                "memory_peak_gib": round(max(self.mem, default=0), 2),
                "disk_written_gib": round((d.write_bytes - self.d0.write_bytes) / 2**30, 2)}


def load(c, p, dense, ids, workers, disk_ok):
    lat, n, lock, skipped = [], [0], threading.Lock(), []

    def one(i):                     # one writer per participant, as the loader works
        if skipped or not disk_ok():
            skipped.append(i); return
        tei, events = participant(p, dense, i)
        post(c, {"trackedEntities": [tei]}, "TRACKED_ENTITY", 1)
        for k in range(0, len(events), BATCH):
            b = events[k:k + BATCH]; t = time.perf_counter()
            post(c, {"events": b}, "EVENT", len(b))
            with lock:
                lat.append(time.perf_counter() - t); n[0] += len(b)
    t = time.perf_counter()
    with ThreadPoolExecutor(workers) as ex:
        list(ex.map(one, ids))
    s = time.perf_counter() - t
    return {"participants": len(ids) - len(skipped), "events": n[0], "workers": workers, "seconds": round(s, 1),
            "events_per_s": round(n[0] / s, 1), "batch_latency": stats(lat), "stopped_for_disk": bool(skipped)}


def queries(c, p, glucose, total, workers):
    tir = next(x["dataElement"]["id"] for x in glucose["programStageDataElements"]
               if x["dataElement"]["name"] == "Time in Range Percent")
    base = {"program": p["id"], "programStage": glucose["id"]}

    def timed(params):
        t = time.perf_counter(); c.call("GET", "tracker/events", params=params); return time.perf_counter() - t
    one = lambda i: timed({**base, "trackedEntity": uid("tei", i), "fields": EVENT_FIELDS,
                           "order": "createdAt:asc", "page": 1, "pageSize": 500})
    count = {**base, "orgUnitMode": "ALL", "pageSize": 1, "totalPages": "true", "fields": "event"}
    rng = random.Random(7); pick = [rng.randrange(total) for _ in range(min(200, max(REPEATS, total)))]
    out = {"one_participant_glucose": stats([one(i) for i in pick[:REPEATS]]),
           "count_all_glucose_hours": stats([timed(count) for _ in range(5)]),
           "count_hours_below_70pct_tir": stats([timed({**count, "filter": f"{tir}:lt:70"}) for _ in range(5)])}
    for w in workers:
        t = time.perf_counter()
        with ThreadPoolExecutor(w) as ex:
            each = list(ex.map(one, pick))
        s = time.perf_counter() - t
        out[f"cohort_scan_{w}_workers"] = {"participants": len(pick), "seconds": round(s, 2),
                                           "requests_per_s": round(len(pick) / s, 1), **stats(each)}
    return out


def analytics(c, floor_ok, stall_minutes, limit=12 * 3600):
    before = c.call("GET", "system/info").get("lastAnalyticsTableSuccess")
    t = time.perf_counter()
    job = c.call("POST", "resourceTables/analytics")["response"]["id"]
    notes, seen, last_news, ended = [], 0, t, "time limit"
    early = None   # DHIS2 marks a task completed after ten minutes without a message, even while it still works
    while time.perf_counter() - t < limit:
        time.sleep(5)
        try:
            notes = c.call("GET", f"system/tasks/ANALYTICS_TABLE/{job}", quiet=True)
        except requests.RequestException:
            continue
        if len(notes) != seen:
            seen, last_news = len(notes), time.perf_counter()
        if any(x.get("completed") for x in notes):
            try:
                now = c.call("GET", "system/info", quiet=True).get("lastAnalyticsTableSuccess")
            except requests.RequestException:
                continue
            if (now and now != before) or any(x.get("level") == "ERROR" for x in notes):
                ended = "completed"; break
            if early is None:   # neither a success nor an error yet: keep waiting, at most 45 minutes without news
                early, stall_minutes = round(time.perf_counter() - t, 1), min(stall_minutes, 45)
        if any(x.get("level") == "ERROR" for x in notes):
            ended = "error message"; break
        if not floor_ok():
            raise LowDisk("free disk fell below half of --min-free-gib while analytics tables were being built")
        if time.perf_counter() - last_news > stall_minutes * 60:
            ended = f"no new message for {stall_minutes} minutes"; break
    seconds = round(time.perf_counter() - t, 1)
    info = c.call("GET", "system/info")
    after = info.get("lastAnalyticsTableSuccess")
    return {"seconds": seconds, "ended": ended, "succeeded": bool(after) and after != before,
            "marked_completed_early_at_s": early,
            "last_success": after, "runtime_reported": info.get("lastAnalyticsTableRuntime"),
            "errors": [x for x in notes if x.get("level") == "ERROR"],
            "messages": [f"{x.get('time', '')} {x.get('level', '')} {x.get('message', '')}".strip() for x in notes][:80]}


def analytics_queries(c, p, glucose, root):
    """Event analytics over the generated tables; each failure is recorded, never raised."""
    tir = next(x["dataElement"]["id"] for x in glucose["programStageDataElements"]
               if x["dataElement"]["name"] == "Time in Range Percent")
    path, common = f"analytics/events/aggregate/{p['id']}", {"stage": glucose["id"], "filter": "pe:2024"}
    cases = {"glucose_hours_by_site": {**common, "dimension": f"ou:{root};LEVEL-2"},
             "mean_time_in_range_by_site": {**common, "dimension": f"ou:{root};LEVEL-2", "value": tir,
                                            "aggregationType": "AVERAGE"},
             "glucose_hours_below_70pct_tir_by_site": {"stage": glucose["id"], "dimension": f"ou:{root};LEVEL-2",
                                                       "filter": ["pe:2024", f"{tir}:LT:70"]}}
    out = {}
    for name, params in cases.items():
        times = []
        try:
            for _ in range(3):
                t = time.perf_counter(); body = c.call("GET", path, params=params, quiet=True)
                times.append(round(time.perf_counter() - t, 3))
            out[name] = {"seconds": times, "median_s": statistics.median(times), "rows": len(body.get("rows", []))}
        except requests.RequestException as e:
            out[name] = {"failed": str(e)[:300]}
    return out


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--confirm-test-instance", action="store_true"); a.add_argument("--local", action="store_true")
    a.add_argument("--levels", default="100,500,1000,2280"); a.add_argument("--workers", default="1,4,8")
    a.add_argument("--load-workers", type=int, default=1); a.add_argument("--analytics", action="store_true")
    a.add_argument("--import-metadata", default=None); a.add_argument("--out", default=None)
    a.add_argument("--min-free-gib", type=float, default=0); a.add_argument("--disk-path", default="/")
    a.add_argument("--analytics-stall-minutes", type=float, default=180)
    a.add_argument("--analytics-levels", default=None)
    a = a.parse_args()
    if not a.confirm_test_instance or urlparse(os.environ["BENCH_URL"]).hostname in PRODUCTION:
        sys.exit("This writes synthetic participants. Point BENCH_URL at a test instance and add --confirm-test-instance.")
    c = Client(); info = c.call("GET", "system/info")
    must_be_empty(c)
    imported = setup(c, a.import_metadata) if a.import_metadata else None
    p, dense, glucose = describe_program(c)
    root = c.call("GET", "organisationUnits", params={"level": 1, "paging": "false", "fields": "id"})["organisationUnits"][0]["id"]
    levels, workers = [int(x) for x in a.levels.split(",")], [int(x) for x in a.workers.split(",")]
    free = lambda: shutil.disk_usage(a.disk_path).free / 2**30
    an_levels = set(levels) if a.analytics_levels is None else {int(x) for x in a.analytics_levels.split(",") if x}
    an_gib, an_events = 0.0, 0      # analytics tables now on disk, and the events they cover
    res = {"dhis2_version": info.get("version"), "revision": info.get("revision"), "build_time": info.get("buildTime"),
           "database": (info.get("databaseInfo") or {}).get("databaseVersion"), "java": info.get("javaVersion"),
           "server_cpus": info.get("cpuCores"), "server_memory": info.get("memoryInfo"),
           "run_date": dt.date.today().isoformat(), "client": "on the server" if a.local else "remote",
           "hours_per_stream": HOURS, "dense_stages": len(dense), "batch": BATCH, "metadata_import": imported,
           "min_free_gib": a.min_free_gib, "disk_free_gib_at_start": round(free(), 1), "levels": []}
    if a.local:
        import psutil
        res["machine"] = {"cpus": psutil.cpu_count(), "memory_gib": round(psutil.virtual_memory().total / 2**30, 1),
                          "swap_gib": round(psutil.swap_memory().total / 2**30, 1)}
    out = a.out or f"scaling_benchmark_{info.get('version')}_{res['run_date']}.json"

    def save():
        with open(out, "w") as fh: json.dump(res, fh, indent=1)
    done, code = 0, 0
    for level in levels:
        sampler = Sampler() if a.local else None
        if sampler: sampler.start()
        e = {"participants_total": level, "load": load(c, p, dense, range(done, level), a.load_workers,
                                                       lambda: free() >= a.min_free_gib)}
        if sampler: e["load_resources"] = sampler.stop()
        e["participants_total"] = done + e["load"]["participants"]
        e["events_total"] = e["participants_total"] * HOURS * len(dense)
        e["disk_free_gib_after_load"] = round(free(), 1)
        res["levels"].append(e); save()
        if e["load"]["stopped_for_disk"]:
            print(f"Stopped loading: less than {a.min_free_gib} GiB free.", flush=True); break
        e["queries"] = queries(c, p, glucose, level, workers); save()
        want = a.analytics and level in an_levels
        # New tables are built beside the old ones and then swapped, so the whole new size must fit.
        need = 1.2 * an_gib * e["events_total"] / an_events if an_events else 0.0
        if want and (free() < a.min_free_gib or free() - need < a.min_free_gib / 2):
            e["analytics"] = {"skipped": f"{free():.1f} GiB free, about {need:.1f} GiB needed for the new tables"}
        elif want:
            before = free()
            sampler = Sampler() if a.local else None
            if sampler: sampler.start()
            try:
                e["analytics"] = analytics(c, lambda: free() >= a.min_free_gib / 2, a.analytics_stall_minutes)
            except LowDisk as x:
                e["analytics"] = {"aborted": str(x)}; code = 3
            if sampler: e["analytics_resources"] = sampler.stop()
            e["disk_free_gib_after_analytics"] = round(free(), 1)
            if e["analytics"].get("succeeded"):
                an_gib, an_events = max(0.0, an_gib + before - free()), e["events_total"]
                e["analytics_tables_gib"] = round(an_gib, 2)
                e["analytics_queries"] = analytics_queries(c, p, glucose, root)
        e["retried_responses"] = dict(c.retries)
        done = level; save()
        print(json.dumps(e, indent=1), flush=True)
        if code:
            break
    sys.exit(code)


if __name__ == "__main__":
    main()
