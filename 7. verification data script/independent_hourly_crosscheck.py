#!/usr/bin/env python3
"""Independent check of the wearable and environmental aggregation.

stratified_sample_verification.py recomputes hourly
values with the importer's own functions, so a mistake in those functions
passes. cgm_iglu_crosscheck.py removes them from the loop for glucose; this
script does the same for the other fifteen hourly and segment stages. Nothing
here imports the aggregation, threshold, numeric or time modules. Files are
parsed, filtered, bucketed and summarised with pandas and numpy, from the
written definitions of the stage fields, not from the importer's code.

Two modes
  --synthetic N   Differential test. Writes N random participants' exports in
                  the AI-READI layouts, full of awkward cases (not-a-number,
                  negative markers, zero fill, one-reading hours, segments over
                  hour, day and year boundaries, repeated and reversed sleep
                  segments), runs the importer's functions on them and compares
                  every field. Needs no dataset and no server.
  (default)       Draws --participants at random, recomputes every field from
                  the raw AI-READI files and compares it with what the registry
                  stores. Read-only. Needs .env, as the other scripts do.

Tolerance is half a unit in the last stored decimal of each field, not a
single 0.01. Counts, statuses, times and hour labels must be identical.

USAGE (from the repository root)
  python3 independent_hourly_crosscheck.py --synthetic 200
  python3 independent_hourly_crosscheck.py --participants 200
"""
import argparse, datetime as dt, hashlib, json, math, os, random, sys, tempfile
import numpy as np
import pandas as pd

EPS = 1e-9
# decimals stored per field; None means exact
DECIMALS = {"wear": {"mean": 2, "min": 6, "max": 6, "sd": 2},
            "env": {"mean": 3, "min": 6, "max": 6, "sd": 3},
            "seg": {"sum": 1, "duration_minutes": 1}}
REFERENCE = {"HR": (60, 100), "RR": (12, 20)}
ENV_COLUMNS = ["pm1", "pm2.5", "pm4", "pm10", "hum", "temp", "voc", "nox"]
CAP = 20

# ------------------------------------------------------------ independent side


def utc(values):
    return pd.to_datetime(pd.Series(values, dtype="object"), utc=True, format="ISO8601")


def point_series(path, section, key, keep):
    """Valid readings of a point stream as a time-indexed frame."""
    with open(path) as fh:
        records = json.load(fh)["body"][section]
    t, v = [], []
    for r in records:
        if key not in r:
            continue
        frame = r["effective_time_frame"]
        t.append(frame["date_time"] if "date_time" in frame
                 else frame["time_interval"]["start_date_time"])
        v.append(r[key]["value"])
    d = pd.DataFrame({"t": utc(t), "v": pd.to_numeric(pd.Series(v, dtype="object"), errors="coerce")})
    d = d[np.isfinite(d["v"].astype(float))]
    return d[keep(d["v"])]


def clock(series):
    return ", ".join(series.sort_values().dt.strftime("%H:%M:%S")) or None


def label(ts):
    return ts.strftime("%Y-%m-%d %H:%M")


def summarise(d, metric):
    out = {}
    for hour, g in d.groupby(d["t"].dt.floor("h")):
        v = g["v"].to_numpy(float)
        e = {"mean": v.mean(), "min": v.min(), "max": v.max(), "count": len(v),
             "hour_start": label(hour), "hour_end": label(hour + pd.Timedelta(hours=1))}
        if metric:
            e["sd"] = float(np.std(v)) if len(v) > 1 else None
            e["sufficiency"] = "Sufficient" if len(v) >= 3 else "Limited"
        if metric in REFERENCE:
            lo, hi = REFERENCE[metric]
            low, high = g[g["v"] < lo], g[g["v"] > hi]
            e.update(low_count=len(low), high_count=len(high),
                     low_ts=clock(low["t"]), high_ts=clock(high["t"]))
            e["status"] = ("Both low and high readings present" if len(low) and len(high)
                           else "Low readings present" if len(low)
                           else "High readings present" if len(high) else "Within range")
        if metric == "SPO2":
            mild, marked = g[(g["v"] >= 90) & (g["v"] < 95)], g[g["v"] < 90]
            e.update(mild_low_count=len(mild), marked_low_count=len(marked),
                     mild_low_ts=clock(mild["t"]), marked_low_ts=clock(marked["t"]))
            e["status"] = ("Both mild-low and marked-low readings present" if len(mild) and len(marked)
                           else "Marked-low readings present" if len(marked)
                           else "Mild-low readings present" if len(mild) else "Expected range only")
        out[hour] = e
    return out


def activity(path):
    """Steps shared over clock hours in proportion to overlap, hour by hour."""
    with open(path) as fh:
        records = json.load(fh)["body"]["activity"]
    total, touched = {}, {}
    for r in records:
        steps = (r.get("base_movement_quantity") or {}).get("value")
        if isinstance(steps, bool) or not isinstance(steps, (int, float)) or not math.isfinite(steps):
            continue
        span = r["effective_time_frame"]["time_interval"]
        a, b = pd.Timestamp(span["start_date_time"]), pd.Timestamp(span["end_date_time"])
        if b <= a:
            parts = [(a.floor("h"), 1.0)]
        else:
            grid = pd.date_range(a.floor("h"), b, freq="h")
            parts = [(h, (min(b, h + pd.Timedelta(hours=1)) - max(a, h)) / (b - a)) for h in grid]
            parts = [p for p in parts if p[1] > 0]
        for hour, share in parts:
            total[hour] = total.get(hour, 0.0) + steps * share
            touched[hour] = touched.get(hour, 0) + 1
    return {h: {"sum": s, "count": touched[h], "hour_start": label(h),
                "hour_end": label(h + pd.Timedelta(hours=1))} for h, s in total.items()}


def calories(path):
    with open(path) as fh:
        records = [r for r in json.load(fh)["body"]["activity"] if r.get("activity_name") == "kcal_burned"]
    f = [r["effective_time_frame"] for r in records]
    d = pd.DataFrame({"t": utc([x["date_time"] if "date_time" in x else
                                x["time_interval"]["start_date_time"] for x in f]),
                      "v": pd.to_numeric(pd.Series([r["calories_value"]["value"] for r in records],
                                                   dtype="object"), errors="coerce")})
    d = d[np.isfinite(d["v"].astype(float))]
    g = d.groupby(d["t"].dt.floor("h"))["v"].agg(["sum", "count"])
    return {h: {"sum": float(r["sum"]), "count": int(r["count"]), "hour_start": label(h),
                "hour_end": label(h + pd.Timedelta(hours=1))} for h, r in g.iterrows()}


def sleep(path):
    """{(start, stage, minutes to 0.1): fields}; repeats and reversed segments removed."""
    with open(path) as fh:
        records = json.load(fh)["body"]["sleep"]
    out = {}
    for r in records:
        stage = r.get("sleep_stage_state")
        if stage not in ("awake", "light", "deep", "rem"):
            continue
        span = r["effective_time_frame"]["time_interval"]
        a, b = pd.Timestamp(span["start_date_time"]), pd.Timestamp(span["end_date_time"])
        minutes = (b - a).total_seconds() / 60
        if minutes < 0:
            continue
        out[(a, stage, round(minutes, 1))] = {"stage": stage, "duration_minutes": minutes,
                                              "hour_start": label(a)}
    return out


def environment(path):
    with open(path) as fh:
        lines = fh.read().splitlines()
    top = next((i for i, x in enumerate(lines) if x.startswith("ts,")), None)
    if top is None:
        return {c: {} for c in ENV_COLUMNS}
    names = lines[top].strip().split(",")
    body = [x.split(",") for x in lines[top + 1:] if x]
    body = [x for x in body if len(x) >= len(names)]
    d = pd.DataFrame([x[:len(names)] for x in body], columns=names)
    d["ts"] = pd.to_datetime(d["ts"], format="%Y-%m-%d %H:%M:%S", utc=True, errors="coerce")
    d = d[d["ts"].notna()]
    out = {}
    for c in ENV_COLUMNS:
        out[c] = {}
        if c not in d:
            continue
        v = pd.to_numeric(d[c], errors="coerce")
        ok = np.isfinite(v)
        s = pd.DataFrame({"t": d["ts"][ok], "v": v[ok]})
        for hour, g in s.groupby(s["t"].dt.floor("h")):
            x = g["v"].to_numpy(float)
            e = {"mean": x.mean(), "min": x.min(), "max": x.max(), "count": len(x),
                 "sd": float(np.std(x)) if len(x) > 1 else None,
                 "hour_start": label(hour), "hour_end": label(hour + pd.Timedelta(hours=1))}
            if c == "hum":
                for side, part in (("above", g[g["v"] > 50]), ("below", g[g["v"] < 30])):
                    times = list(part["t"].sort_values().dt.strftime("%H:%M:%S"))
                    e[f"{side}_count"] = len(times)
                    e[f"{side}_ts_full"] = ", ".join(times) or None
                    e[f"{side}_ts"] = (", ".join(times[:CAP]) + f", ... and {len(times) - CAP} more"
                                       if len(times) > CAP else ", ".join(times) or None)
            out[c][hour] = e
    return out


STREAMS = {  # stage: (manifest column, section, key, filter, metric)
    "Wearable - Heart Rate": ("heartrate_filepath", "heart_rate", "heart_rate", lambda v: v > 0, "HR"),
    "Wearable - Respiratory Rate": ("respiratory_rate_filepath", "breathing", "respiratory_rate", lambda v: v >= 0, "RR"),
    "Wearable - SpO2": ("oxygen_saturation_filepath", "breathing", "oxygen_saturation", lambda v: v >= 0, "SPO2"),
    "Wearable - Stress": ("stress_level_filepath", "stress", "stress", lambda v: v >= 0, None),
}

# ------------------------------------------------------------------ comparison


class Count:
    def __init__(self):
        self.stage, self.examples = {}, []

    def entry(self, stage):
        return self.stage.setdefault(stage, dict(events=0, compared=0, agree=0, empty_both=0,
                                                 mismatch=0, only_ours=0, only_theirs=0))

    def field(self, stage, name, ours, theirs, decimals):
        e = self.entry(stage)
        e["compared"] += 1
        blank = lambda x: x is None or (isinstance(x, float) and math.isnan(x)) or (isinstance(x, str) and not x.strip())
        if blank(ours) and blank(theirs):
            e["empty_both"] += 1
            return
        try:
            same = (not blank(ours) and not blank(theirs)
                    and abs(float(ours) - float(theirs)) <= (0.5 * 10 ** -decimals if decimals else 0) * (1 + 1e-6) + EPS)
        except (TypeError, ValueError):
            same = str(ours).strip() == str(theirs).strip()
        e["agree" if same else "mismatch"] += 1
        if not same and len(self.examples) < 20:
            self.examples.append((stage, name, str(ours)[:80], str(theirs)[:80]))

    def keyed(self, stage, ours, theirs, kind, fields=None):
        e = self.entry(stage)
        e["only_ours"] += len(set(ours) - set(theirs))
        e["only_theirs"] += len(set(theirs) - set(ours))
        for k in set(ours) & set(theirs):
            e["events"] += 1
            for name, value in ours[k].items():
                if name.endswith("_full") or (fields and name not in fields):
                    continue
                other = theirs[k].get(name)
                if name in ("above_ts", "below_ts") and other and other == ours[k].get(name + "_full"):
                    value = other       # list stored in full before the 20-entry cap
                self.field(stage, name, value, other, DECIMALS[kind].get(name))

    def report(self):
        total = {k: sum(s[k] for s in self.stage.values()) for k in
                 ("events", "compared", "agree", "empty_both", "mismatch", "only_ours", "only_theirs")}
        return {"by_stage": self.stage, "total": total}


# ------------------------------------------------------------- synthetic files


def make_files(folder, rng):
    """One random participant, with the awkward cases the source contains."""
    z = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    start = dt.datetime(rng.choice([2023, 2024]), rng.choice([2, 3, 11, 12]), rng.randint(27, 28),
                        rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))
    paths, hours = {}, rng.randint(60, 120)

    def walk(lo, hi, step, bad):
        t, out, v = start, [], rng.uniform(lo, hi)
        end = start + dt.timedelta(hours=hours)
        while t < end:
            v = min(hi, max(lo, v + rng.gauss(0, (hi - lo) / 12)))
            out.append((t, rng.choice(bad) if rng.random() < .12 else round(v)))
            t += dt.timedelta(seconds=rng.choice(step))
            if rng.random() < .004:                         # gap, leaves sparse hours
                t += dt.timedelta(minutes=rng.randint(40, 200))
        return out

    nan = float("nan")
    point = lambda t, interval: ({"date_time": z(t)} if not interval else
                                 {"time_interval": {"start_date_time": z(t), "end_date_time": z(t + dt.timedelta(minutes=1))}})
    for name, section, key, lo, hi, bad in (
            ("hr", "heart_rate", "heart_rate", 45, 130, [0, 0, 60, 100]),
            ("rr", "breathing", "respiratory_rate", 8, 26, [-1, -2, nan, 12, 20]),
            ("spo2", "breathing", "oxygen_saturation", 82, 100, [nan, nan, 90, 95]),
            ("stress", "stress", "stress", 0, 99, [-1, -2])):
        iv = rng.random() < .5
        body = [{"effective_time_frame": point(t, iv), key: {"value": v, "unit": "x"}}
                for t, v in walk(lo, hi, (60, 60, 120, 180), bad)]
        if section == "breathing":
            body.append({"effective_time_frame": point(start, False)})      # record without the key
        rng.shuffle(body)
        paths[name] = os.path.join(folder, name + ".json")
        json.dump({"body": {section: body}}, open(paths[name], "w"))

    act, t = [], start
    for _ in range(rng.randint(150, 300)):
        length = rng.choice([0, 30, 60, 300, 900, 3600, 10020, rng.randint(1, 9000)])
        e = t + dt.timedelta(seconds=length)
        rec = {"effective_time_frame": {"time_interval": {"start_date_time": z(t), "end_date_time": z(e)}}}
        if rng.random() > .05:
            rec["base_movement_quantity"] = {"value": rng.choice([0, nan, rng.randint(1, 4000)])}
        act.append(rec)
        t = e + dt.timedelta(seconds=rng.choice([0, 0, 600, 3000]))
        if rng.random() < .1:
            t = t.replace(minute=0, second=0)                # starts exactly on the hour
    paths["act"] = os.path.join(folder, "act.json")
    json.dump({"body": {"activity": act}}, open(paths["act"], "w"))

    cal = [{"activity_name": rng.choice(["kcal_burned"] * 9 + ["other"]), "effective_time_frame": point(t, False),
            "calories_value": {"value": v}} for t, v in walk(0, 300, (300, 900, 1800), [nan, 0])]
    paths["cal"] = os.path.join(folder, "cal.json")
    json.dump({"body": {"activity": cal}}, open(paths["cal"], "w"))

    slp, t = [], start
    for _ in range(rng.randint(30, 90)):
        length = rng.choice([60, 90, 1230, rng.randint(30, 7000)]) * (-1 if rng.random() < .02 else 1)
        e = t + dt.timedelta(seconds=length)
        rec = {"sleep_stage_state": rng.choice(["awake", "light", "deep", "rem", "unknown"]),
               "effective_time_frame": {"time_interval": {"start_date_time": z(t), "end_date_time": z(e)}}}
        slp += [rec] * (2 if rng.random() < .3 else 1)       # repeated verbatim
        t = max(t, e) + dt.timedelta(seconds=rng.choice([0, 0, 3600]))
    paths["sleep"] = os.path.join(folder, "sleep.json")
    json.dump({"body": {"sleep": slp}}, open(paths["sleep"], "w"))

    cols = ENV_COLUMNS[:]
    rng.shuffle(cols)
    state = {c: rng.uniform(20, 60) if c == "hum" else rng.uniform(1, 200) for c in cols}
    lines, t = ["# device header", "# second line", "ts," + ",".join(cols)], start
    for _ in range(rng.randint(9000, 16000)):
        row = []
        for c in cols:
            state[c] = max(0, state[c] + rng.gauss(0, .4))
            row.append("nan" if rng.random() < .01 or (c == "nox" and t < start + dt.timedelta(hours=2))
                       else "inf" if rng.random() < .0005 else f"{state[c]:.2f}")
        lines.append(t.strftime("%Y-%m-%d %H:%M:%S") + "," + ",".join(row))
        if rng.random() < .001:
            lines.append("broken,row")
        t += dt.timedelta(seconds=rng.choice([5, 5, 5, 5, 6]))
        if rng.random() < .0006:
            t += dt.timedelta(minutes=rng.randint(30, 150))
    paths["env"] = os.path.join(folder, "env.csv")
    open(paths["env"], "w").write("\n".join(lines) + "\n")
    return paths


def synthetic(n, seed, repo):
    for sub in ("", "2. wearable script", "4. envt"):
        sys.path.insert(0, os.path.join(repo, sub))
    import hourly_aggregation_logic_final as H
    import env_aggregation_logic_v2 as E
    from threshold_step2_backfill import compute_hr_rr, compute_spo2, group_by_hour
    from common import dhis2
    from common.timeutil import hour_key, parse_instant, format_display
    import common.metadata_uids as M
    dhis2.option_value = lambda _set, name: name            # names, so no server cache is needed
    rng, count = random.Random(seed), Count()
    stamp = lambda h: pd.Timestamp(parse_instant(h))
    minute = lambda h: format_display(h)[:-4]
    extract = {"HR": ("hr", H.extract_heart_rate), "RR": ("rr", H.extract_respiratory_rate),
               "SPO2": ("spo2", H.extract_oxygen_saturation), None: ("stress", H.extract_stress)}
    for _ in range(n):
        with tempfile.TemporaryDirectory() as folder:
            p = make_files(folder, rng)
            for stage, (_, section, key, keep, metric) in STREAMS.items():
                name, fn = extract[metric]
                readings = fn(p[name])
                theirs = {stamp(h): dict(v, hour_start=minute(h), hour_end=minute(stamp(h) + pd.Timedelta(hours=1)))
                          for h, v in H.aggregate_simple(readings).items()}
                if metric:
                    for k, hour_readings in group_by_hour(readings).items():
                        extra = (compute_spo2(hour_readings) if metric == "SPO2"
                                 else compute_hr_rr(hour_readings, *REFERENCE[metric]))
                        theirs[pd.Timestamp(*k, tz="UTC")].update(extra)
                count.keyed(stage, summarise(point_series(p[name], section, key, keep), metric), theirs, "wear")
            for stage, ours, fn, f in (("Wearable - Activity", activity, H.aggregate_activity, "act"),
                                       ("Wearable - Calories", calories, H.aggregate_calories, "cal")):
                count.keyed(stage, ours(p[f]), {stamp(h): v for h, v in fn(p[f]).items()}, "seg", ("sum", "count"))
            theirs = {}
            for a, s, m in H.extract_sleep_segments(p["sleep"]):
                k = (stamp(a), s, m)
                while k in theirs:                           # a repeat must not hide
                    k = (k, "repeat")
                theirs[k] = {"stage": s, "duration_minutes": m, "hour_start": minute(a)}
            count.keyed("Wearable - Sleep", sleep(p["sleep"]), theirs, "seg")
            rows, ours = E.read_env_csv(p["env"]), environment(p["env"])
            for c in ENV_COLUMNS:
                keep = ("mean", "min", "max", "sd", "count") + (
                    ("above_count", "below_count", "above_ts", "below_ts") if c == "hum" else ())
                count.keyed("Environment - " + c, ours[c],
                            {stamp(h): v for h, v in E.aggregate_env_column(rows, c).items()}, "env", keep)
    return count


# ------------------------------------------------------------- registry values


def against_registry(n, repo):
    for sub in ("", "2. wearable script"):
        sys.path.insert(0, os.path.join(repo, sub))
    from common import aireadi, dhis2, metadata_uids as M
    from threshold_step1_metadata import FIELD_NAMES, HR_RR_STATUS_SET, SPO2_STATUS_SET, SUFFICIENCY_SET
    session = dhis2.get_session(read_only=True)
    reg = M.load(session)
    tei = {}
    for item in dhis2.fetch_all_pages(session, "tracker/trackedEntities",
                                      {"program": M.PROGRAM_UID, "fields": "trackedEntity,attributes[attribute,value]"},
                                      ("trackedEntities", "instances")):
        for a in item.get("attributes", []):
            if a.get("attribute") == M.PERSON_ID_ATTR_UID and a.get("value"):
                tei[a["value"]] = item["trackedEntity"]
    wear, env = aireadi.load_manifest("wearable_activity_monitor"), aireadi.load_manifest("environment")
    eligible = sorted(p for p in tei if p in wear or p in env)
    seed = int(hashlib.sha256(b"42:independent-hourly").hexdigest()[:8], 16)
    sample = random.Random(seed).sample(eligible, min(n, len(eligible)))
    hours = {"hour_start": reg.data_element("Hour Start"), "hour_end": reg.data_element("Hour End")}
    count = Count()

    def stored(stage_uid, person, uids, key=None):
        out = {}
        for e in dhis2.fetch_events(session, M.PROGRAM_UID, stage_uid, tei[person]):
            values = {d["dataElement"]: d.get("value") for d in e.get("dataValues", [])}
            rec = {k: values.get(u) for k, u in uids.items()}
            for h in ("hour_start", "hour_end"):
                if rec.get(h):
                    rec[h] = rec[h].replace(" UTC", "").strip()
            t = pd.Timestamp(e["occurredAt"])
            t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
            k = key(t, rec) if key else t
            while k in out:                                  # a duplicate must not hide
                k = (k, "duplicate")
            out[k] = rec
        return out

    def path_of(manifest, modality, person, column):
        for row in manifest.get(person, []):
            p = aireadi.resolve(modality, row.get(column))
            if p:
                return p

    for i, person in enumerate(sample, 1):
        for stage, (column, section, key, keep, metric) in STREAMS.items():
            p = path_of(wear, "wearable_activity_monitor", person, column)
            ours = summarise(point_series(p, section, key, keep), metric) if p else {}
            uids = dict(reg.wearable_shared_uids(), **hours)
            if metric:
                uids.update({k: reg.data_element(v) for k, v in FIELD_NAMES[metric].items()})
                for rec in ours.values():
                    rec["status"] = dhis2.option_value(SPO2_STATUS_SET if metric == "SPO2" else HR_RR_STATUS_SET, rec["status"])
                    rec["sufficiency"] = dhis2.option_value(SUFFICIENCY_SET, rec["sufficiency"])
            count.keyed(stage, ours, stored(reg.stage(stage), person, uids), "wear")
        for stage, column, fn, s, c in (
                ("Wearable - Activity", "physical_activity_filepath", activity, "Steps Sum", "Steps Reading Count"),
                ("Wearable - Calories", "active_calories_filepath", calories, "Calories Sum", "Calories Reading Count")):
            p = path_of(wear, "wearable_activity_monitor", person, column)
            count.keyed(stage, fn(p) if p else {},
                        stored(reg.stage(stage), person, dict(hours, sum=reg.data_element(s), count=reg.data_element(c))), "seg")
        p = path_of(wear, "wearable_activity_monitor", person, "sleep_filepath")
        uids = dict(hours, stage=reg.data_element("Sleep Stage"), duration_minutes=reg.data_element("Sleep Segment Duration Minutes"))
        count.keyed("Wearable - Sleep", sleep(p) if p else {},
                    stored(reg.stage("Wearable - Sleep"), person, uids,
                           lambda t, r: (t, r["stage"], round(float(r["duration_minutes"]), 1))), "seg")
        p = path_of(env, "environment", person, "env_sensor_filepath")
        ours = environment(p) if p else {c: {} for c in ENV_COLUMNS}
        for c in ENV_COLUMNS:
            uids = dict(reg.env_field_uids())
            if c == "hum":
                uids.update(M.ENV_HUMIDITY_EXTRA_UIDS)
                uids["above_ts"] = reg.data_element("Humidity Above Comfort Range (>50%) - Timestamps")
                uids["below_ts"] = reg.data_element("Humidity Below Comfort Range (<30%) - Timestamps")
            count.keyed("Environment - " + c, ours[c], stored(reg.environment_stage(c), person, uids), "env")
        if i % 10 == 0:
            print(f"  {i}/{len(sample)}", flush=True)
    return count, seed, len(sample)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--synthetic", type=int); a.add_argument("--participants", type=int, default=200)
    a.add_argument("--seed", type=int, default=20261216); a.add_argument("--repo", default=".")
    a.add_argument("--out")
    a = a.parse_args()
    if a.synthetic:
        c = synthetic(a.synthetic, a.seed, a.repo)
        res = {"mode": "synthetic differential test", "participants": a.synthetic, "seed": a.seed, **c.report()}
    else:
        c, seed, n = against_registry(a.participants, a.repo)
        res = {"mode": "registry against raw files", "participants": n, "seed": seed, **c.report()}
    print(json.dumps(res, indent=1))
    for x in c.examples:                 # participant values stay on screen, never in the file
        print("MISMATCH", x)
    with open(a.out or f"independent_hourly_crosscheck_{'synthetic' if a.synthetic else dt.date.today()}.json", "w") as fh:
        json.dump(res, fh, indent=1)
    sys.exit(1 if res["total"]["mismatch"] or res["total"]["only_ours"] or res["total"]["only_theirs"] else 0)
