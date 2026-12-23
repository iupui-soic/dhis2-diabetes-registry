#!/usr/bin/env python3
"""Give retinal photography and OCTA events the date of the study visit.

WHY THIS EXISTS
---------------
The first retinal import set occurredAt to the day the script ran, so all
118,480 photography and OCTA events were dated August 2026 instead of the
participant's visit in 2023 to 2025 (audit finding M-05). The loader was
corrected to use study_visit_date from participants.tsv, but the events that
were already stored kept the import date, and every later backfill carried
it forward, because an update has to send the event's existing occurredAt.

Field-level verification did not see this. For per-record stages it compared
the stored data elements and paired events by SOP Instance UID; the event
date itself was not among the values compared. The verification script now
compares it (see stratified_sample_verification.py), and this script repairs
what is on the server.

WHAT IT DOES
------------
For each participant and each of the two stages it fetches the events,
and for every event whose date is not the visit date it sends an UPDATE that
changes occurredAt only. The update carries every existing data value,
including the reference to the preview image, so the result is the same
whether the server merges or replaces values on update.

SAFETY
------
* Only the two retinal stages are touched, and only occurredAt changes.
* The old date of every event is saved before the write, so the change can
  be undone (retinal_event_date_repair_checkpoint_backup.json, not committed).
* Each batch is verified from the server's per-type counts.
* After the write the participant's events are read back. The participant is
  marked done only if every event has the visit date, the same events exist
  as before and every data value is unchanged. Anything else is recorded as
  failed and retried on the next run.
* Events that already carry the visit date are skipped, so a re-run writes
  nothing.

USAGE
-----
    python3 "6. retinal imaging and OCTA/retinal_event_date_repair.py" --dry-run
    python3 "6. retinal imaging and OCTA/retinal_event_date_repair.py" --person-id 1001
    nohup python3 "6. retinal imaging and OCTA/retinal_event_date_repair.py" > retinal_event_date_repair.log 2>&1 &
"""

import argparse
import datetime
import json
import os
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import pandas as pd  # noqa: E402

from common import aireadi, dhis2  # noqa: E402
from common import metadata_uids as M  # noqa: E402
from common.checkpoint import Checkpoint  # noqa: E402

STAGES = ("Retinal Photography", "Retinal OCTA")
CHECKPOINT_FILE = os.path.join(HERE, "retinal_event_date_repair_checkpoint.json")
BACKUP_FILE = os.path.join(HERE, "retinal_event_date_repair_checkpoint_backup.json")
SUMMARY_FILE = os.path.join(HERE, "..", "7. verification data script", "results",
                            f"retinal_event_date_repair_{datetime.date.today()}.json")
BATCH = 200


def values_of(event):
    return {dv["dataElement"]: dv.get("value") for dv in event.get("dataValues", [])}


def date_of(event):
    return str(event.get("occurredAt") or "")[:10]


def save_json(path, data):
    """Write atomically, so an interrupted run cannot truncate the file."""
    folder = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="count, do not write")
    parser.add_argument("--person-id", help="one participant")
    args, _ = parser.parse_known_args()

    session = dhis2.get_session(read_only=args.dry_run)
    registry = M.load(session)
    stage_uids = {name: registry.stage(name) for name in STAGES}

    participants = pd.read_csv(aireadi.participants_file(), sep="\t", dtype=str)
    visit_dates = {
        pid: str(date)[:10]
        for pid, date in zip(participants["person_id"], participants["study_visit_date"])
        if isinstance(date, str) and len(date) >= 10
    }

    entities = dhis2.fetch_all_pages(
        session, "tracker/trackedEntities",
        {"program": M.PROGRAM_UID, "fields": "trackedEntity,attributes[attribute,value]"},
        ("trackedEntities", "instances"),
    )
    tei_of = {}
    for item in entities:
        for attr in item.get("attributes", []):
            if attr.get("attribute") == M.PERSON_ID_ATTR_UID and attr.get("value"):
                tei_of[attr["value"]] = item["trackedEntity"]

    ids = [args.person_id] if args.person_id else sorted(tei_of)
    backup = {}
    if not args.dry_run and os.path.exists(BACKUP_FILE):
        with open(BACKUP_FILE) as fh:
            backup = json.load(fh)

    totals = {name: {"events": 0, "already_correct": 0, "to_update": 0, "updated": 0}
              for name in STAGES}
    totals["participants"] = 0
    totals["participants_without_visit_date"] = 0
    write_seconds, written, batches = 0.0, 0, 0
    failures = {}
    start = time.time()

    checkpoint_file = (CHECKPOINT_FILE if not args.dry_run
                       else os.path.join(tempfile.mkdtemp(), "dry_run_checkpoint.json"))
    with Checkpoint(checkpoint_file, flush_every=20) as checkpoint:
        remaining = ids if (args.dry_run or args.person_id) else checkpoint.pending(ids)
        for index, pid in enumerate(remaining, start=1):
            tei = tei_of.get(pid)
            visit = visit_dates.get(pid)
            if not tei:
                continue
            if not visit:
                totals["participants_without_visit_date"] += 1
                if not args.dry_run:
                    checkpoint.mark_skipped(pid, "no study_visit_date")
                continue
            totals["participants"] += 1
            try:
                problem = None
                for name in STAGES:
                    stage_uid = stage_uids[name]
                    before = dhis2.fetch_events(session, M.PROGRAM_UID, stage_uid, tei)
                    wrong = [e for e in before if date_of(e) != visit]
                    t = totals[name]
                    t["events"] += len(before)
                    t["already_correct"] += len(before) - len(wrong)
                    t["to_update"] += len(wrong)
                    if args.dry_run or not wrong:
                        continue

                    for event in wrong:
                        backup.setdefault(event["event"], event.get("occurredAt"))
                    save_json(BACKUP_FILE, backup)

                    payloads = []
                    for event in wrong:
                        payload = dhis2.event_update_payload(
                            event, stage_uid, M.PROGRAM_UID,
                            dhis2.merge_data_values(event, {}))
                        payload["occurredAt"] = visit
                        payloads.append(payload)

                    t0 = time.time()
                    dhis2.send_events(session, payloads, "UPDATE", batch_size=BATCH)
                    write_seconds += time.time() - t0
                    written += len(payloads)
                    batches += -(-len(payloads) // BATCH)

                    after = {e["event"]: e for e in
                             dhis2.fetch_events(session, M.PROGRAM_UID, stage_uid, tei)}
                    if set(after) != {e["event"] for e in before}:
                        problem = f"{name}: the set of events changed"
                        break
                    bad_date = sum(date_of(e) != visit for e in after.values())
                    bad_values = sum(values_of(after[e["event"]]) != values_of(e) for e in before)
                    if bad_date or bad_values:
                        problem = (f"{name}: after the update {bad_date} event(s) lack the "
                                   f"visit date and {bad_values} differ in a data value")
                        break
                    t["updated"] += len(wrong)

                if not args.dry_run:
                    if problem:
                        failures[pid] = problem
                        checkpoint.mark_failed(pid, problem)
                        print(f"[{index}/{len(remaining)}] {pid}: FAILED, {problem}", flush=True)
                    else:
                        checkpoint.mark_done(pid)
            except Exception as exc:  # noqa: BLE001  keep going, record, retry next run
                failures[pid] = str(exc)[:300]
                if not args.dry_run:
                    checkpoint.mark_failed(pid, exc)
                print(f"[{index}/{len(remaining)}] {pid}: FAILED, {str(exc)[:300]}", flush=True)

            if index % 50 == 0:
                done = sum(totals[n]["updated"] for n in STAGES)
                todo = sum(totals[n]["to_update"] for n in STAGES)
                print(f"[{index}/{len(remaining)}] events seen "
                      f"{sum(totals[n]['events'] for n in STAGES)}, to update {todo}, "
                      f"updated {done}, {time.time() - start:.0f}s", flush=True)

    summary = {
        "run_date": str(datetime.date.today()),
        "script": "6. retinal imaging and OCTA/retinal_event_date_repair.py",
        "mode": "dry run" if args.dry_run else "repair",
        "scope": args.person_id and "one participant" or "all participants",
        "totals": totals,
        "participants_failed": len(failures),
        "write": {"events": written, "batches": batches, "batch_size": BATCH,
                  "seconds": round(write_seconds, 1),
                  "events_per_second": round(written / write_seconds, 1) if write_seconds else None},
        "elapsed_seconds": round(time.time() - start),
    }
    print(json.dumps(summary, indent=1))
    if not args.dry_run and not args.person_id:
        save_json(SUMMARY_FILE, summary)
    if failures:
        print(f"{len(failures)} participant(s) failed and will be retried on the next run.")
        sys.exit(1)


if __name__ == "__main__":
    main()
