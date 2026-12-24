#!/usr/bin/env python3
"""Load the six core clinical stages from the AI-READI release, idempotently.

WHY THIS EXISTS
---------------
Only 28 of the 325 fields of the six core stages (vitals, survey, laboratory,
medications, device metadata, CGM summary) had a loader in this repository;
the code that loaded the other 297 was never committed. This script is that
loader for all six stages. It builds what every participant's events should
hold from the release files and from the frozen specification
(7. verification data script/core_stage_specification.csv), compares that
with the registry, and writes only the differences it is asked to write.

It shares no code with core_stage_verification.py. Both read the same
specification, so the default run here, the dry run, doubles as a cross-check:
its class counts for every field must equal the verifier's.

WHAT A RUN DOES
---------------
    (default)      Dry run. GET requests only. Classifies every field slot,
                   compares the counts with a verifier result file when one
                   is given, and reports what the scope would write.
    --backup       Dry run, and also save the enrollments and the six stages'
                   events, complete, to the backup folder.
    --pilot        WRITES a few participants' changes after a backup, reads
                   them back and checks them. "auto" picks three: the one
                   whose plan covers the most kinds of change, one with a
                   device event to re-date and one with a medications event
                   to re-date. A comma-separated list of person ids names
                   them instead.
    --after-pilot  Dry run that also checks the plan against a pilot record:
                   what is left must be the plan before the pilot minus the
                   pilot participants, item for item.
    --apply        WRITES every change in scope after a backup, then reads
                   the registry back and checks it.

A write needs --audit-fields from a verifier run on the registry as it is, and
identical class counts for every field. It then takes a backup, asks the
server to validate every batch without storing anything, checks that nothing
was stored, and only then sends the batches.

A second run finds nothing left to do: an existing event is found by
participant and stage and updated in place, and a new event gets a UID derived
from the participant and the stage, so it can never be created twice.
An update sends the event's full context and every data value it holds.

SCOPE
-----
--scope names what may be written, comma separated:
    dates            enrollment dates and event dates, by the specification's
                     date rules
    events           events the source expects and the registry lacks
    field:<name>     values of one field that are missing in an existing event
Everything else that differs is counted under "left as is" and not touched.
A slot whose source holds several distinct values is never written: the
specification has no rule for choosing one. A source value that is one of
the field's non-response codes is never written: the specification says it
is not stored.

A participant without a tracked entity is reported and not created; step 0 of
the run order creates entities.

WHERE PARTICIPANT-LEVEL FILES GO
--------------------------------
Backups, pilot records and the per-slot detail of a run hold participant
data. They are written, readable by their owner only, to a folder outside the
repository tree: --backup-dir, or CORE_STAGE_BACKUP_DIR, or
~/dhis2-registry-backups. A folder inside the repository is refused.
Nothing that identifies a participant is printed or written to results/.

USAGE (from the repository root)
--------------------------------
    python3 "1. core registry/load_core_stages.py" --audit-fields "<core_stage_fields_....csv>"
    python3 "1. core registry/load_core_stages.py" --backup
    python3 "1. core registry/load_core_stages.py" --pilot auto
    python3 "1. core registry/load_core_stages.py" --after-pilot "<core_stage_pilot_....json>"
    python3 "1. core registry/load_core_stages.py" --apply
"""

import argparse
import collections
import csv
import datetime as dt
import hashlib
import json
import os
import re
import stat
import sys
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import pandas as pd  # noqa: E402

from common import aireadi, dhis2  # noqa: E402
from common import metadata_uids as M  # noqa: E402

VERIFICATION_DIR = os.path.join(REPO, "7. verification data script")
DEFAULT_SPEC = os.path.join(VERIFICATION_DIR, "core_stage_specification.csv")
RESULTS_DIR = os.path.join(VERIFICATION_DIR, "results")
DEFAULT_BACKUP_DIR = os.path.join("~", "dhis2-registry-backups")
SITE_UNIT = {"UAB": "jZmnwTrmXnR", "UCSD": "mPQv3n3GQDK", "UW": "dFnKYalCXGc"}
KINDS = ("matched", "empty_expected", "empty_by_rule", "missing", "unexpected", "mismatched", "ambiguous")
NUMBER_TYPES = ("NUMBER", "UNIT_INTERVAL", "PERCENTAGE")
NOT_A_VALUE = {"", "none", "nan", "null"}
SENTINELS = {Decimal(555), Decimal(777), Decimal(888)}
PLACEHOLDER_DATE = "2023-06-01"
LABORATORY, MEDICATIONS, DEVICE = "A9VtcZJAQNt", "Ecq1N4NMOGE", "WInjYXeubkb"
DEFAULT_SCOPE = "dates,events,field:dietscore,field:lbscat_rbc,field:viaodsph,field:viaoscyl"
GROUPS = ("enrollment_updates", "event_updates", "event_creates")
ENROLLMENT_FIELDS = ("enrollment,trackedEntity,program,orgUnit,status,enrolledAt,occurredAt,createdAt,"
                     "updatedAt,completedAt,completedBy,storedBy,followUp,deleted,geometry")
EVENT_FIELDS = ("event,program,programStage,enrollment,trackedEntity,orgUnit,status,occurredAt,scheduledAt,"
                "createdAt,updatedAt,completedAt,completedBy,storedBy,attributeOptionCombo,deleted,geometry,"
                "assignedUser,dataValues[dataElement,value,providedElsewhere,storedBy,createdAt,updatedAt]")
# What an update must leave as it found it. The date fields and updatedAt are the only ones meant to move.
ENROLLMENT_CONTEXT = ("trackedEntity", "program", "orgUnit", "status", "completedAt", "completedBy", "followUp",
                      "createdAt", "deleted", "geometry")
EVENT_CONTEXT = ("program", "programStage", "enrollment", "trackedEntity", "orgUnit", "status", "scheduledAt",
                 "completedAt", "completedBy", "attributeOptionCombo", "createdAt", "deleted", "geometry",
                 "assignedUser")
CODE = object()   # marks a source cell removed as a non-response code


def out(text=""):
    print(text, flush=True)


def number(text):
    try:
        value = Decimal(str(text).strip())
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


# ------------------------------------------------------------------ specification

def read_specification(path):
    """Field rows, attribute rows and date rules ({stage uid or "enrollment": rule}).

    Rule "sentinel" and rule "boolean" remove the codes 555, 777 and 888. The
    non-response column lists further codes that a field does not store. A
    value map turns a source code into the label the field stores. A file
    without date rules dates everything by the study visit.
    """
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    fields, attributes, dates = [], [], {}
    for row in rows:
        if row["kind"] in ("event_date", "enrollment_date"):
            dates[row["stage_uid"] or "enrollment"] = row["rule"]
            continue
        row["codes"] = {Decimal(pair.split("=", 1)[0])
                        for pair in (row.get("non_response_codes") or "").split(";") if pair}
        if row["rule"] in ("sentinel", "boolean"):
            row["codes"] |= SENTINELS
        row["map"] = dict(pair.split("=", 1) for pair in (row.get("value_map") or "").split(";") if pair)
        (fields if row["kind"] == "field" else attributes).append(row)
    return fields, attributes, dates


# ------------------------------------------------------------------ source

class Release:
    """The release files, reduced to the cells the specification names."""

    def __init__(self, fields, attributes):
        rows = fields + attributes
        self.paths = {}
        clinical = {r["source_variable"] for r in rows if "clinical_data/measurement" in r["source_file"]
                    or "observation.csv" in r["source_file"]}
        self.cells = collections.defaultdict(dict)  # variable -> person -> [(text, date)]
        for table in ("measurement", "observation"):
            path = aireadi.clinical_file(f"{table}.csv")
            self.paths[f"clinical_data/{table}.csv"] = path
            columns = ["person_id", f"{table}_source_value", f"{table}_date", "value_as_number"]
            if table == "observation":
                columns.append("value_as_string")
            frame = pd.read_csv(path, dtype=str, keep_default_na=False, usecols=columns)
            frame["variable"] = frame[f"{table}_source_value"].str.partition(",")[0].str.strip()
            frame = frame[frame["variable"].isin(clinical)]
            text = frame["value_as_number"].str.strip()
            if table == "observation":
                text = text.where(text != "", frame["value_as_string"].str.strip())
                date = pd.to_datetime(frame["observation_date"].str.strip(), format="%m/%d/%y").dt.strftime("%Y-%m-%d")
            else:
                date = frame["measurement_date"].str.strip().str[:10]
            for variable, person, value, day in zip(frame["variable"], frame["person_id"].str.strip(), text, date):
                if value != "":
                    self.cells[variable].setdefault(person, []).append((value, day))

        path = aireadi.participants_file()
        self.paths["participants.tsv"] = path
        table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
        self.participants = {r["person_id"].strip(): r for r in table.to_dict("records")}
        path = aireadi.clinical_file("person.csv")
        self.paths["clinical_data/person.csv"] = path
        table = pd.read_csv(path, dtype=str, keep_default_na=False)
        self.person = {r["person_id"].strip(): r for r in table.to_dict("records")}
        self.manifests = {}
        for row in rows:
            if row["source_file"].endswith("manifest.tsv"):
                modality = row["source_file"].split("/")[0]
                if modality not in self.manifests:
                    path = aireadi.manifest_path(modality)
                    self.paths[row["source_file"]] = path
                    table = pd.read_csv(path, sep="\t", dtype=str, keep_default_na=False)
                    by_person = collections.defaultdict(list)
                    for r in table.to_dict("records"):
                        by_person[r["person_id"].strip()].append(r)
                    self.manifests[modality] = by_person

    def raw(self, row, person):
        """(texts, from_a_file_cell) for one field of one participant."""
        source, variable = row["source_file"], row["source_variable"]
        if "clinical_data/measurement" in source or "observation.csv" in source:
            return [text for text, _ in self.cells.get(variable, {}).get(person, [])], False
        if source.endswith("person.csv"):
            return ([self.person[person][variable]] if person in self.person else []), True
        if source == "participants.tsv":
            return ([self.participants[person][variable]] if person in self.participants else []), True
        return [r[variable] for r in self.manifests[source.split("/")[0]].get(person, [])], True

    def first_dates(self, fields):
        """{stage uid: {person: earliest date among the stage's clinical rows}}."""
        earliest = collections.defaultdict(dict)
        for row in fields:
            for person, cells in self.cells.get(row["source_variable"], {}).items():
                day = min(date for _, date in cells)
                known = earliest[row["stage_uid"]].get(person)
                if known is None or day < known:
                    earliest[row["stage_uid"]][person] = day
        return earliest


def to_store(text, row, file_cell):
    """The value the registry should hold for one source cell.

    None for a cell that holds nothing, CODE for a non-response code.
    """
    text = text.strip()
    if file_cell and text.lower() in NOT_A_VALUE:
        return None
    as_number = number(text)
    if as_number is not None and as_number in row["codes"]:
        return CODE
    value_type = row["value_type"]
    if value_type == "BOOLEAN":
        return {Decimal(1): "true", Decimal(0): "false"}.get(as_number, ("cannot be stored", text))
    if value_type in NUMBER_TYPES or value_type.startswith("INTEGER"):
        return as_number if as_number is not None else ("cannot be stored", text)
    if row["map"]:
        return row["map"].get(text, ("cannot be stored", text))
    return text


NOTHING = ([], [], False)


def build_target(release, rows):
    """{uid: {person: (distinct values to store, source texts kept, a non-response code was removed)}}."""
    target = {}
    for row in rows:
        per_person = {}
        for person in release.participants:
            texts, file_cell = release.raw(row, person)
            values, kept, coded = [], [], False
            for text in texts:
                value = to_store(text, row, file_cell)
                if value is None:
                    continue
                if value is CODE:
                    coded = True
                    continue
                kept.append(text.strip())
                if value not in values:
                    values.append(value)
            if values or coded:
                per_person[person] = (values, kept, coded)
        target[row["uid"]] = per_person
    return target


def as_text(value, kept):
    """How a single value is written: the label or boolean itself, else the source text."""
    return value if isinstance(value, str) else kept[0]


# ------------------------------------------------------------------ registry

def only_get(session, counter):
    send = session.request

    def request(method, url, *args, **kwargs):
        if str(method).upper() != "GET":
            raise dhis2.Dhis2Error(f"refusing {method} in a dry run")
        counter["GET"] += 1
        return send(method, url, *args, **kwargs)

    session.request = request
    return session


def tracker_writes_only(session, counter):
    send = session.request

    def request(method, url, *args, **kwargs):
        verb = str(method).upper()
        if verb != "GET" and not (verb == "POST" and url.rstrip("/").endswith("/api/tracker")):
            raise dhis2.Dhis2Error(f"refusing {verb} {url}: only GET and POST /api/tracker are used")
        counter[verb] += 1
        return send(method, url, *args, **kwargs)

    session.request = request
    return session


def read_registry(session, stage_uids):
    """Tracked entities, their enrollments, and the events of the six stages, complete."""
    scope = {"program": M.PROGRAM_UID, "orgUnitMode": "ALL"}
    entities = dhis2.fetch_all_pages(session, "tracker/trackedEntities",
                                     dict(scope, fields="trackedEntity,orgUnit,attributes[attribute,value]"),
                                     ("trackedEntities", "instances"))
    enrollments = dhis2.fetch_all_pages(session, "tracker/enrollments", dict(scope, fields=ENROLLMENT_FIELDS),
                                        ("enrollments", "instances"))
    events = []
    for uid in stage_uids:
        events += dhis2.fetch_all_pages(session, "tracker/events", dict(scope, programStage=uid, fields=EVENT_FIELDS),
                                        ("events", "instances"))
    return entities, enrollments, events


def private_folder(path):
    """An existing or new folder outside the repository tree that only its owner can read."""
    path = os.path.realpath(os.path.expanduser(path))
    repo = os.path.realpath(REPO)
    if os.path.commonpath([path, repo]) == repo:
        sys.exit("STOP: the folder for backups and participant-level files must be outside the repository tree.")
    if not os.path.isdir(path):
        os.makedirs(path, mode=0o700)
    if stat.S_IMODE(os.stat(path).st_mode) & 0o077:
        sys.exit(f"STOP: {path} can be read by other users. Use a folder with mode 700.")
    return path


def private_file(path):
    """Open a file for writing that only its owner can read."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w")


def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def utc_stamp():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def write_backup(folder, enrollments, events, planned_new_events):
    """Everything a restore needs, in one file outside the repository."""
    stamp = utc_stamp()
    path = os.path.join(folder, f"core_stage_backup_{stamp}.json")
    with private_file(path) as fh:
        json.dump({
            "taken_at": stamp, "instance": dhis2.base_url(), "program": M.PROGRAM_UID,
            "how_to_restore": "POST enrollments and events to /api/tracker with importStrategy=UPDATE; "
                              "delete the events listed under events_this_run_would_create",
            "enrollments": enrollments, "events": events,
            "events_this_run_would_create": planned_new_events,
        }, fh)
    return {"file": os.path.basename(path), "kept": "outside the repository tree, owner-only",
            "enrollments": len(enrollments), "events": len(events),
            "data values": sum(len(e.get("dataValues", [])) for e in events),
            "bytes": os.path.getsize(path), "sha256": sha256_of(path)}


# ------------------------------------------------------------------ difference

def agree(stored, value, value_type):
    """Does the stored text hold the value? Numbers to half a unit of the last stored decimal."""
    stored = str(stored).strip()
    if value_type in NUMBER_TYPES:
        held = number(stored)
        if held is None or not isinstance(value, Decimal):
            return False
        places = max(0, -held.as_tuple().exponent)
        return abs(held - value) * 2 <= Decimal(1).scaleb(-places)
    if value_type.startswith("INTEGER"):
        text = stored[1:] if stored.startswith("-") else stored
        return text.isdigit() and text.isascii() and isinstance(value, Decimal) and Decimal(stored) == value
    return stored == value


def kind_of(stored, values, value_type, coded):
    filled = stored is not None and str(stored).strip() != ""
    if not filled:
        if values:
            return "missing"
        return "empty_by_rule" if coded else "empty_expected"
    if not values:
        return "unexpected"
    if len(values) > 1:
        return "ambiguous"
    return "matched" if agree(stored, values[0], value_type) else "mismatched"


def canonical(payload):
    """A payload with its data values in a fixed order, so two fetches of the same event give one digest."""
    if "dataValues" in payload:
        payload = dict(payload, dataValues=sorted(payload["dataValues"], key=lambda d: d["dataElement"]))
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


class Difference:
    """Loader output against the registry, and the plan that follows from it."""

    def __init__(self, release, fields, attributes, dates, target, entities, enrollments, events, scope):
        self.release, self.fields, self.dates, self.target = release, fields, dates, target
        self.scope = scope
        self.counts = collections.defaultdict(collections.Counter)   # uid -> kind -> slots
        self.left = collections.Counter()                            # what stays untouched, by cause
        self.detail = []                                             # participant-level
        self.plan = []            # {"group", "person", "payload", "redate", "added", "stage"}
        self.changes = collections.defaultdict(list)                 # person -> what the plan does, readable
        self.summary = collections.Counter()
        self.kinds_of_change = collections.defaultdict(set)          # person -> kinds of change planned
        self.old_event_date = {}                                     # (person, stage uid) -> date being replaced
        self.stage_name = {row["stage_uid"]: row["stage"] for row in fields}

        id_attribute = M.PERSON_ID_ATTR_UID
        self.person_of, self.entity_of = {}, collections.defaultdict(list)
        for entity in entities:
            values = {a["attribute"]: a.get("value") for a in entity.get("attributes", [])}
            person = (values.get(id_attribute) or "").strip()
            self.person_of[entity["trackedEntity"]] = person
            self.entity_of[person].append((entity, values))
        people = set(release.participants)
        self.summary["participants in the release"] = len(people)
        self.summary["tracked entities"] = len(entities)
        self.summary["participants without a tracked entity"] = len(people - set(self.entity_of))
        self.summary["tracked entities outside the release"] = sum(
            len(v) for p, v in self.entity_of.items() if p not in people)

        # attributes, ten per participant
        for person in sorted(people):
            for entity, values in self.entity_of.get(person) or [(None, {})]:
                for row in attributes:
                    wanted, _, coded = target[row["uid"]].get(person, NOTHING)
                    kind = kind_of(values.get(row["uid"]), wanted, row["value_type"], coded)
                    self.counts[row["uid"]][kind] += 1
                    if kind not in ("matched", "empty_expected", "empty_by_rule"):
                        self.left[f"attribute {kind}"] += 1

        # enrollments
        self.enrollment_of = collections.defaultdict(list)
        for enrollment in enrollments:
            self.enrollment_of[self.person_of.get(enrollment["trackedEntity"], "")].append(enrollment)
        rule = dates.get("enrollment", "study_visit_date")
        for person in sorted(people):
            day = release.participants[person][rule]
            for enrollment in self.enrollment_of.get(person, []):
                self.summary["enrollments"] += 1
                held = [(enrollment.get(key) or "")[:10] for key in ("enrolledAt", "occurredAt")]
                if held != [day, day]:
                    if "dates" in scope:
                        self.summary["enrollments to re-date"] += 1
                        self.kinds_of_change[person].add("enrollment date")
                        payload = {"enrollment": enrollment["enrollment"], "trackedEntity": enrollment["trackedEntity"],
                                   "program": M.PROGRAM_UID, "orgUnit": enrollment["orgUnit"],
                                   "status": enrollment["status"], "enrolledAt": day, "occurredAt": day,
                                   "followUp": bool(enrollment.get("followUp"))}
                        for key in ("completedAt", "geometry"):
                            if enrollment.get(key):
                                payload[key] = enrollment[key]
                        self.plan.append({"group": "enrollment_updates", "person": person, "payload": payload,
                                          "redate": True, "added": 0, "stage": None})
                        self.changes[person].append({"what": "enrollment date and incident date",
                                                     "enrollment": enrollment["enrollment"], "from": held, "to": day})
                    else:
                        self.left["enrollment date differs, dates not in scope"] += 1

        # events and their fields
        earliest = release.first_dates(fields)
        fields_of = collections.defaultdict(list)
        for row in fields:
            fields_of[row["stage_uid"]].append(row)
        events_of = collections.defaultdict(lambda: collections.defaultdict(list))
        for event in events:
            events_of[event["programStage"]][self.person_of.get(event["trackedEntity"], "")].append(event)
        self.stage_summary = {}
        scoped_fields = {item.split(":", 1)[1] for item in scope if item.startswith("field:")}

        for stage_uid, rows in fields_of.items():
            info = collections.Counter()
            stage = rows[0]["stage"]
            date_rule = dates.get(stage_uid, "study_visit_date")
            existing = events_of[stage_uid]
            expecting = {p for p in people if any(target[row["uid"]].get(p, NOTHING)[0] for row in rows)}
            info["events in the registry"] = sum(len(v) for v in existing.values())
            info["participants the source expects an event for"] = len(expecting)

            def event_day(person):
                if date_rule == "earliest_source_row_date":
                    return earliest[stage_uid].get(person)
                return release.participants[person][date_rule]

            for person in sorted(set(existing) | expecting):
                held = existing.get(person, [])
                if not held:
                    # the source expects an event and there is none
                    info["events missing"] += 1
                    values, named, skipped, coded_slots = [], {}, 0, 0
                    for row in rows:
                        wanted, kept, coded = target[row["uid"]].get(person, NOTHING)
                        kind = kind_of(None, wanted, row["value_type"], coded)
                        self.counts[row["uid"]][kind] += 1
                        coded_slots += kind == "empty_by_rule"
                        if len(wanted) == 1 and not isinstance(wanted[0], tuple):
                            values.append({"dataElement": row["uid"], "value": as_text(wanted[0], kept)})
                            named[row["name"]] = as_text(wanted[0], kept)
                        elif wanted:
                            skipped += 1
                    entity = (self.entity_of.get(person) or [(None, None)])[0][0]
                    enrollment = (self.enrollment_of.get(person) or [None])[0]
                    if ("events" in scope and values and entity and enrollment
                            and len(self.enrollment_of[person]) == 1 and event_day(person)):
                        info["events to create"] += 1
                        info["values in events to create"] += len(values)
                        info["slots of events to create that stay empty, non-response code"] += coded_slots
                        info["values not written, several source values or not storable"] += skipped
                        self.kinds_of_change[person].add(f"new event, {stage}")
                        payload = {"event": dhis2.generate_uid("core-event", person, stage_uid),
                                   "program": M.PROGRAM_UID, "programStage": stage_uid,
                                   "orgUnit": SITE_UNIT[release.participants[person]["clinical_site"]],
                                   "enrollment": enrollment["enrollment"], "trackedEntity": entity["trackedEntity"],
                                   "occurredAt": event_day(person), "status": "COMPLETED", "dataValues": values}
                        self.plan.append({"group": "event_creates", "person": person, "payload": payload,
                                          "redate": False, "added": len(values), "stage": stage})
                        self.changes[person].append({"what": "event created", "stage": stage, "event": payload["event"],
                                                     "date": payload["occurredAt"], "values": named})
                    else:
                        self.left[f"{stage}: missing event not created"] += 1
                    continue
                for event in held:
                    stored = {d["dataElement"]: d for d in event.get("dataValues", [])}
                    additions, named = {}, {}
                    for row in rows:
                        wanted, kept, coded = target[row["uid"]].get(person, NOTHING)
                        text = stored.get(row["uid"], {}).get("value")
                        kind = kind_of(text, wanted, row["value_type"], coded)
                        self.counts[row["uid"]][kind] += 1
                        if kind in ("matched", "empty_expected", "empty_by_rule"):
                            continue
                        writable = (kind == "missing" and row["name"] in scoped_fields and len(wanted) == 1
                                    and not isinstance(wanted[0], tuple) and len(held) == 1)
                        if writable:
                            additions[row["uid"]] = named[row["name"]] = as_text(wanted[0], kept)
                            info[f"values to add, {row['name']}"] += 1
                        else:
                            self.left[f"{stage}: {kind}, {row['name']}"] += 1
                        self.detail.append({"person_id": person, "stage": stage, "field": row["name"],
                                            "event": event["event"], "class": kind, "registry": text,
                                            "source": [str(v) for v in wanted], "will_write": writable})
                    day = event_day(person) if person in people else None
                    was = (event.get("occurredAt") or "")[:10]
                    redate = bool(day) and was != day
                    if redate:
                        info["event date differs from the rule"] += 1
                        if was == PLACEHOLDER_DATE:
                            info[f"of those, dated {PLACEHOLDER_DATE}"] += 1
                    if redate and "dates" not in scope:
                        self.left[f"{stage}: event date differs, dates not in scope"] += 1
                        redate = False
                    if redate and len(held) > 1:
                        self.left[f"{stage}: participant has several events, not touched"] += 1
                        redate = False
                    if redate or additions:
                        if redate:
                            info["events to re-date"] += 1
                            self.kinds_of_change[person].add(f"event date, {stage}")
                            self.old_event_date[(person, stage_uid)] = was
                            self.changes[person].append({"what": "event date", "stage": stage, "event": event["event"],
                                                         "from": was, "to": day})
                        if additions:
                            info["events that gain a value"] += 1
                            self.kinds_of_change[person].add(f"value added, {stage}")
                            self.changes[person].append({"what": "values added", "stage": stage,
                                                         "event": event["event"], "values": named})
                        values = [{"dataElement": uid, "value": d.get("value"),
                                   "providedElsewhere": bool(d.get("providedElsewhere"))}
                                  for uid, d in stored.items() if d.get("value") not in (None, "")]
                        values += [{"dataElement": uid, "value": text} for uid, text in additions.items()]
                        context = dict(event, occurredAt=day if redate else event["occurredAt"])
                        payload = dhis2.event_update_payload(context, stage_uid, M.PROGRAM_UID, values)
                        for key in ("scheduledAt", "completedAt", "attributeOptionCombo", "geometry", "assignedUser",
                                    "storedBy"):
                            if event.get(key):
                                payload[key] = event[key]
                        self.plan.append({"group": "event_updates", "person": person, "payload": payload,
                                          "redate": redate, "added": len(additions), "stage": stage})
            self.stage_summary[stage] = dict(info)

    def class_counts(self, rows):
        return {row["uid"]: {k: self.counts[row["uid"]].get(k, 0) for k in KINDS} for row in rows}

    def items(self, group, persons=None):
        return [item for item in self.plan if item["group"] == group and (persons is None or item["person"] in persons)]

    def digests(self):
        """{group: {uid: {"person", "sha256"}}} of every planned write."""
        key = {"enrollment_updates": "enrollment", "event_updates": "event", "event_creates": "event"}
        return {group: {item["payload"][key[group]]: {
                    "person": item["person"],
                    "sha256": hashlib.sha256(canonical(item["payload"]).encode()).hexdigest()}
                for item in self.items(group)} for group in GROUPS}

    def expected_effect(self, persons=None):
        updates, creates = self.items("event_updates", persons), self.items("event_creates", persons)
        return {"enrollments re-dated": len(self.items("enrollment_updates", persons)),
                "events re-dated": sum(1 for item in updates if item["redate"]),
                "events created": len(creates),
                "values added": sum(item["added"] for item in updates + creates)}


def against_audit(path, mine, rows):
    """Field by field, do the loader's class counts equal the verifier's?"""
    with open(path, newline="") as fh:
        audit = {r["uid"]: r for r in csv.DictReader(fh)}
    kinds = list(KINDS)
    folded = any("empty_by_rule" not in r for r in audit.values())
    if folded:
        # a result file written before "empty by rule" was a class of its own
        kinds.remove("empty_by_rule")

    def of(uid):
        counts = dict(mine[uid])
        if folded:
            counts["empty_expected"] += counts.pop("empty_by_rule")
        return counts

    differing = []
    totals_mine, totals_audit = collections.Counter(), collections.Counter()
    for row in rows:
        theirs, ours = audit.get(row["uid"]), of(row["uid"])
        if theirs is None or any(int(theirs[k]) != ours[k] for k in kinds):
            differing.append(f"{row['stage'] or '(attribute)'} / {row['name']}")
        totals_mine.update(ours)
        if theirs is not None:
            totals_audit.update({k: int(theirs[k]) for k in kinds})
    return {"audit file": os.path.basename(path), "rows compared": len(rows),
            "empty by rule counted with empty, expected": folded,
            "loader": {k: totals_mine.get(k, 0) for k in kinds},
            "audit": {k: totals_audit.get(k, 0) for k in kinds},
            "fields with different counts": differing, "identical": not differing}


# ------------------------------------------------------------------ pilot

def pick_pilots(difference):
    """Three participants: [(person, why chosen, kinds of change)].

    A participant who gains a laboratory value is not eligible: those values
    belong to the full write. Ties go to the lowest identifier.
    """
    name = difference.stage_name
    full_write_only = f"value added, {name.get(LABORATORY)}"
    eligible = {p: kinds for p, kinds in difference.kinds_of_change.items() if full_write_only not in kinds}
    chosen = []

    def take(why, kind=None, prefer=None):
        pool = [(p, kinds) for p, kinds in eligible.items()
                if p not in {c[0] for c in chosen} and (kind is None or kind in kinds)]
        if prefer:
            pool = [x for x in pool if prefer(x[0])] or pool
        if pool:
            person, kinds = min(pool, key=lambda x: (-len(x[1]), int(x[0]) if x[0].isdigit() else 0, x[0]))
            chosen.append((person, why, sorted(kinds)))

    take("covers the most kinds of change")
    take("has a device event to re-date", f"event date, {name.get(DEVICE)}")
    take("has a medications event to re-date, from a later date of its own source rows where there is one",
         f"event date, {name.get(MEDICATIONS)}",
         prefer=lambda p: difference.old_event_date.get((p, MEDICATIONS)) != PLACEHOLDER_DATE)
    return chosen


def capture_link(entity, enrollment, unit):
    return (f"{dhis2.base_url().rstrip('/')}/dhis-web-capture/index.html#/enrollment?enrollmentId={enrollment}"
            f"&orgUnitId={unit}&programId={M.PROGRAM_UID}&teiId={entity}")


def pilot_participants(difference, chosen):
    """Participant-level: who was chosen and what the plan does to each."""
    listed = []
    for person, why, kinds in chosen:
        entity = difference.entity_of[person][0][0]
        enrollment = difference.enrollment_of[person][0]
        listed.append({"person_id": person, "chosen_because": why, "covers": kinds,
                       "trackedEntity": entity["trackedEntity"], "enrollment": enrollment["enrollment"],
                       "orgUnit": enrollment["orgUnit"],
                       "capture": capture_link(entity["trackedEntity"], enrollment["enrollment"], enrollment["orgUnit"]),
                       "changes": difference.changes.get(person, [])})
    return listed


def remaining_against(record, difference, spec_sha, scope):
    """Is the plan now the plan before the pilot minus the pilot participants, item for item?"""
    before = record["plan_before_the_pilot"]
    pilots = {p["person_id"] for p in record["participants"]}
    now = difference.digests()
    result = {"same specification": record.get("specification_sha256") == spec_sha,
              "same scope": record.get("scope") == scope, "pilot participants": len(pilots)}
    for group in GROUPS:
        expected = {uid: item["sha256"] for uid, item in before[group].items() if item["person"] not in pilots}
        found = {uid: item["sha256"] for uid, item in now[group].items()}
        result[group] = {
            "in the plan before the pilot": len(before[group]),
            "of the pilot participants": len(before[group]) - len(expected),
            "expected to remain": len(expected), "remaining now": len(found),
            "expected and absent": len(set(expected) - set(found)),
            "present and not expected": len(set(found) - set(expected)),
            "present with a different payload": sum(1 for uid in set(expected) & set(found)
                                                    if expected[uid] != found[uid])}
    result["still planned for a pilot participant"] = sum(
        1 for group in GROUPS for item in now[group].values() if item["person"] in pilots)
    result["identical"] = (result["same specification"] and result["same scope"]
                           and result["still planned for a pilot participant"] == 0
                           and all(result[g]["expected and absent"] == 0 and result[g]["present and not expected"] == 0
                                   and result[g]["present with a different payload"] == 0 for g in GROUPS))
    return result


# ------------------------------------------------------------------ writing

# group, payload key, import strategy, batch size. Sent in this order.
BATCHES = (("enrollment_updates", "enrollments", "UPDATE", 200),
           ("event_creates", "events", "CREATE", 100),
           ("event_updates", "events", "UPDATE", 100))


def validate(session, difference, persons=None):
    """Have the server validate every batch without storing anything.

    Returns (aggregate report, server messages). The messages can name
    records, so the caller keeps them out of the console.
    """
    checked, codes, warnings, messages = collections.Counter(), collections.Counter(), collections.Counter(), []
    for group, key, strategy, size in BATCHES:
        payloads = [item["payload"] for item in difference.items(group, persons)]
        for start in range(0, len(payloads), size):
            batch = payloads[start:start + size]
            checked[group] += len(batch)
            try:
                response = dhis2.request(session, "POST", f"{dhis2.api_url()}/tracker", json={key: batch},
                                         params={"importStrategy": strategy, "importMode": "VALIDATE",
                                                 "async": "false", "reportMode": "FULL"})
                result = response.json()
            except dhis2.Dhis2Error as error:
                found = re.findall(r"\bE\d{4}\b", str(error)) or ["request refused"]
                codes.update(found)
                messages.append(str(error))
                continue
            report = result.get("validationReport") or {}
            for item in report.get("errorReports") or []:
                codes[item.get("errorCode", "unknown")] += 1
                messages.append(f"{item.get('errorCode')} {item.get('message')}")
            for item in report.get("warningReports") or []:
                warnings[item.get("warningCode", "unknown")] += 1
            if result.get("status") not in ("OK", "SUCCESS") and not report.get("errorReports"):
                codes[f"status {result.get('status')}"] += 1
    return {"objects validated": dict(checked), "errors by code": dict(codes),
            "warnings by code": dict(warnings), "ok": not codes}, messages


def stored_events(session, uids):
    """How many of these event UIDs the server holds, deleted events included."""
    found = 0
    for start in range(0, len(uids), 50):
        found += len(dhis2.fetch_all_pages(session, "tracker/events", {
            "program": M.PROGRAM_UID, "orgUnitMode": "ALL", "includeDeleted": "true", "fields": "event",
            "events": ",".join(uids[start:start + 50])}, ("events", "instances")))
    return found


def send(session, difference, persons=None):
    """Write the plan, or the part of it that belongs to some participants. Returns what the server reported."""
    report = {}
    names = {"enrollment_updates": "enrollments updated", "event_creates": "events created",
             "event_updates": "events updated"}
    for group, key, strategy, size in BATCHES:
        payloads = [item["payload"] for item in difference.items(group, persons)]
        if not payloads:
            continue
        if key == "enrollments":
            done = 0
            for start in range(0, len(payloads), size):
                batch = payloads[start:start + size]
                done += dhis2.import_tracker(session, {key: batch}, strategy, expect="updated",
                                             expect_count=len(batch), tracker_type="ENROLLMENT")["updated"]
        else:
            done = dhis2.send_events(session, payloads, strategy, batch_size=size)[
                "created" if strategy == "CREATE" else "updated"]
        report[names[group]] = done
    return report


def read_back(session, args, release, fields, attributes, dates, target, before, planned, persons=None):
    """Read the registry again and check the write.

    Nothing that was written may still be pending, every item must be stored
    as it was sent, the counts must equal the plan's, every value stored
    before must be stored unchanged, no event may be gone, and apart from the
    dates nothing about an enrollment or an event may have moved.
    """
    old_enrollments, old_events = before
    stage_uids = list(dict.fromkeys(row["stage_uid"] for row in fields))
    entities, enrollments, events = read_registry(session, stage_uids)
    after = Difference(release, fields, attributes, dates, target, entities, enrollments, events, args.scope)
    pending = sum(len(after.items(group, persons)) for group in GROUPS)
    left_for_later = len(after.plan) - pending

    values = lambda items: {e["event"]: {d["dataElement"]: d.get("value") for d in e.get("dataValues", [])}  # noqa: E731
                            for e in items}
    old, new = values(old_events), values(events)
    changed = sum(1 for uid, held in old.items() for k, v in held.items() if new.get(uid, {}).get(k) != v)
    added = sum(1 for uid, held in new.items() for k, v in held.items()
                if v not in (None, "") and old.get(uid, {}).get(k) in (None, ""))
    gone = len(set(old) - set(new))
    was = {e["event"]: e for e in old_events}
    moved = collections.Counter(k for e in events if e["event"] in was
                                for k in EVENT_CONTEXT if e.get(k) != was[e["event"]].get(k))
    redated = sum(1 for e in events if e["event"] in was
                  and (e.get("occurredAt") or "")[:10] != (was[e["event"]].get("occurredAt") or "")[:10])
    was = {e["enrollment"]: e for e in old_enrollments}
    enrollment_moved = collections.Counter(k for e in enrollments if e["enrollment"] in was
                                           for k in ENROLLMENT_CONTEXT if e.get(k) != was[e["enrollment"]].get(k))
    enrollment_redated = sum(1 for e in enrollments if e["enrollment"] in was and any(
        (e.get(k) or "")[:10] != (was[e["enrollment"]].get(k) or "")[:10] for k in ("enrolledAt", "occurredAt")))

    # every item that was sent, as stored now
    now_events = {e["event"]: e for e in events}
    now_enrollments = {e["enrollment"]: e for e in enrollments}
    as_sent = collections.Counter()
    for item in planned:
        sent = item["payload"]
        if item["group"] == "enrollment_updates":
            held = now_enrollments.get(sent["enrollment"], {})
            same = all((held.get(k) or "")[:10] == sent[k] for k in ("enrolledAt", "occurredAt"))
        else:
            held = now_events.get(sent["event"], {})
            same = ((held.get("occurredAt") or "")[:10] == sent["occurredAt"][:10]
                    and all(held.get(k) == sent[k] for k in ("programStage", "enrollment", "trackedEntity",
                                                              "orgUnit", "status"))
                    and {d["dataElement"]: d.get("value") for d in held.get("dataValues", [])
                         if d.get("value") not in (None, "")}
                    == {d["dataElement"]: d["value"] for d in sent["dataValues"]})
        as_sent["stored as sent" if same else "not stored as sent"] += 1

    effect = {"enrollments re-dated": enrollment_redated, "events re-dated": redated,
              "events created": len(set(new) - set(old)), "values added": added}
    ok = (pending == 0 and changed == 0 and gone == 0 and not moved and not enrollment_moved
          and len(enrollments) == len(old_enrollments) and as_sent["not stored as sent"] == 0)
    return {"changes still pending for what was written": pending,
            "changes left for a later run": left_for_later,
            "items stored as sent": as_sent["stored as sent"], "items not stored as sent": as_sent["not stored as sent"],
            "effect found": effect,
            "values stored before the write that are different or gone": changed,
            "events gone": gone,
            "events whose other fields changed, by field": dict(moved),
            "enrollments whose other fields changed, by field": dict(enrollment_moved),
            "enrollments before and after": [len(old_enrollments), len(enrollments)],
            "ok": ok}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--spec", default=DEFAULT_SPEC, help="specification file")
    parser.add_argument("--audit-fields", help="a core_stage_fields_<date>.csv to compare class counts with")
    parser.add_argument("--scope", default=DEFAULT_SCOPE, help=f"what may be written (default {DEFAULT_SCOPE})")
    parser.add_argument("--backup-dir", default=os.environ.get("CORE_STAGE_BACKUP_DIR", DEFAULT_BACKUP_DIR),
                        help="folder outside the repository for backups and participant-level files")
    parser.add_argument("--backup", action="store_true", help="save enrollments and events to the backup folder")
    parser.add_argument("--pilot", metavar="auto|PERSON_ID[,PERSON_ID...]",
                        help="WRITE a few participants ('auto' picks three), read back")
    parser.add_argument("--after-pilot", metavar="PILOT_RECORD",
                        help="check that the plan is the pilot record's plan minus its participants")
    parser.add_argument("--apply", action="store_true", help="WRITE every change in scope, read back")
    parser.add_argument("--label", default="", help="suffix for the report file name")
    args = parser.parse_args()
    args.scope = [item.strip() for item in args.scope.split(",") if item.strip()]
    writing = bool(args.pilot or args.apply)
    if args.pilot and args.apply:
        sys.exit("STOP: --pilot and --apply are separate runs.")
    folder = private_folder(args.backup_dir)

    fields, attributes, dates = read_specification(args.spec)
    spec_sha = sha256_of(args.spec)
    out(f"Specification: {len(fields)} fields, {len(attributes)} attributes, {len(dates)} date rules, "
        f"{sum(1 for r in fields + attributes if r.get('non_response_codes'))} fields with non-response codes")
    out("Reading the release ...")
    release = Release(fields, attributes)
    target = build_target(release, fields + attributes)

    requests_made = collections.Counter()
    if writing:
        session = tracker_writes_only(dhis2.get_session(), requests_made)
    else:
        session = only_get(dhis2.get_session(read_only=True), requests_made)
    stage_uids = list(dict.fromkeys(row["stage_uid"] for row in fields))
    out("Reading the registry ...")
    entities, enrollments, events = read_registry(session, stage_uids)
    difference = Difference(release, fields, attributes, dates, target, entities, enrollments, events, args.scope)

    mode = "pilot" if args.pilot else "apply" if args.apply else "dry_run"
    out(f"\nMODE: {'PILOT' if args.pilot else 'APPLY' if args.apply else 'dry run, nothing is written'}"
        f"   scope: {', '.join(args.scope)}")
    for key, value in difference.summary.items():
        out(f"  {key:<58} {value:>8,}")
    mine = difference.class_counts(fields + attributes)
    totals = collections.Counter()
    for row in fields:
        totals.update(mine[row["uid"]])
    out("\nCLASS COUNTS, six stages   " + "   ".join(f"{k} {totals.get(k, 0):,}" for k in KINDS))
    comparison = None
    if args.audit_fields:
        comparison = against_audit(args.audit_fields, mine, attributes + fields)
        out(f"AGAINST THE VERIFIER ({comparison['audit file']}): "
            f"{'identical for every field' if comparison['identical'] else 'DIFFERENT'}; "
            f"{len(comparison['fields with different counts'])} of {comparison['rows compared']} rows differ")
        for name in comparison["fields with different counts"][:20]:
            out(f"    {name}")

    if writing and not (comparison and comparison["identical"]):
        sys.exit("STOP: a write needs --audit-fields from a verifier run on the registry as it is now, "
                 "with identical class counts for every field.")

    out("\nWHAT THIS SCOPE WOULD WRITE")
    out(f"  {'enrollments to re-date':<58} {len(difference.items('enrollment_updates')):>8,}")
    out(f"  {'events to update (date, added values, or both)':<58} {len(difference.items('event_updates')):>8,}")
    out(f"  {'events to create':<58} {len(difference.items('event_creates')):>8,}")
    out(f"  expected effect: {difference.expected_effect()}")
    for stage, info in difference.stage_summary.items():
        out(f"  {stage}")
        for key, value in info.items():
            out(f"    {key:<64} {value:>8,}")
    grouped = collections.Counter()
    for key, value in difference.left.items():
        grouped[key.split(", ")[0]] += value
    out("\nLEFT AS IS (not in scope), slots by stage and class")
    for key, value in sorted(grouped.items()):
        out(f"  {key:<58} {value:>8,}")
    several = sum(info.get("values not written, several source values or not storable", 0)
                  for info in difference.stage_summary.values())

    remaining = None
    if args.after_pilot:
        with open(args.after_pilot) as fh:
            remaining = remaining_against(json.load(fh), difference, spec_sha, args.scope)
        out("\nAGAINST THE PILOT RECORD: the plan now " + (
            "IS" if remaining["identical"] else "IS NOT") + " the plan before the pilot minus the pilot participants")
        for key, value in remaining.items():
            out(f"  {key}: {value}")

    backup = None
    if args.backup or writing:
        backup = write_backup(folder, enrollments, events,
                              [item["payload"]["event"] for item in difference.items("event_creates")])
        out(f"\nBACKUP  {backup}")

    written, checked, pilot, record_path, failure, validation = None, None, None, None, None, None
    if writing:
        persons, planned = None, difference.plan
        if args.pilot:
            if args.pilot == "auto":
                chosen = pick_pilots(difference)
            else:
                chosen = [(p, "named on the command line", sorted(difference.kinds_of_change.get(p, set())))
                          for p in dict.fromkeys(x.strip() for x in args.pilot.split(",") if x.strip())]
            if not chosen or any(not kinds for _, _, kinds in chosen):
                sys.exit("STOP: a pilot participant has no change in scope.")
            persons = {person for person, _, _ in chosen}
            planned = [item for item in difference.plan if item["person"] in persons]
            pilot = {"participants": len(chosen),
                     "chosen": [{"because": why, "covers": kinds} for _, why, kinds in chosen],
                     "kinds of change covered": sorted({k for _, _, kinds in chosen for k in kinds}),
                     "kinds of change in the plan": sorted({k for kinds in difference.kinds_of_change.values()
                                                            for k in kinds}),
                     "expected effect": difference.expected_effect(persons)}
            record_path = os.path.join(folder, f"core_stage_pilot_{utc_stamp()}.json")
            record = {"written_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                      "instance": dhis2.base_url(), "program": M.PROGRAM_UID, "scope": args.scope,
                      "specification_sha256": spec_sha, "backup": backup,
                      "participants": pilot_participants(difference, chosen),
                      "plan_before_the_pilot": difference.digests(),
                      "validation": None, "server_report": None, "read_back": None, "error": None}
            with private_file(record_path) as fh:
                json.dump(record, fh, indent=1)
            out(f"\nPILOT  {pilot['participants']} participants")
            for entry in pilot["chosen"]:
                out(f"  {entry['because']}: {entry['covers']}")
            out(f"  expected effect: {pilot['expected effect']}")
        expected = difference.expected_effect(persons)

        def keep_private(name, content):
            """Server messages can name records: they go to the private folder, never to the console."""
            if record_path:
                record[name] = content
                with private_file(record_path) as fh:
                    json.dump(record, fh, indent=1)
                return record_path
            private_path = os.path.join(folder, f"core_stage_apply_{name}_{utc_stamp()}.json")
            with private_file(private_path) as fh:
                json.dump({name: content}, fh, indent=1)
            return private_path

        validation, messages = validate(session, difference, persons)
        new_uids = [item["payload"]["event"] for item in planned if item["group"] == "event_creates"]
        validation["events stored by the validation"] = stored_events(session, new_uids) if new_uids else 0
        out(f"VALIDATION, nothing stored  {validation}")
        if not validation["ok"] or validation["events stored by the validation"]:
            where = keep_private("validation_messages", messages)
            out(f"STOP: the server did not accept the plan as valid. Nothing was sent. Its messages are in {where}")
            failure = "validation failed, nothing was sent"
        if record_path:
            keep_private("validation", validation)
        try:
            if not failure:
                written = send(session, difference, persons)
                out(f"WRITTEN  {written}")
        except dhis2.Dhis2Error as error:
            # the server's message can name records, so it goes to the private folder, not the console
            failure = "the server refused a write; the read-back below shows what is stored"
            out(f"WRITE REFUSED. The server's message is in {keep_private('error', str(error))}")
        checked = read_back(session, args, release, fields, attributes, dates, target, (enrollments, events),
                            planned, persons)
        checked["effect expected"] = expected
        checked["effect as expected"] = checked["effect found"] == expected
        checked["ok"] = bool(checked["ok"] and checked["effect as expected"] and not failure)
        out("READ BACK")
        for key, value in checked.items():
            out(f"  {key}: {value}")
        if record_path:
            record["server_report"], record["read_back"] = written, checked
            with private_file(record_path) as fh:
                json.dump(record, fh, indent=1)
            out(f"Pilot record (participant-level, owner-only): {record_path}")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    suffix = f"{mode}_{dt.date.today().isoformat()}{('_' + args.label) if args.label else ''}"
    report = {
        "written_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "script": os.path.basename(__file__), "mode": mode, "scope": args.scope,
        "specification": {"file": os.path.basename(args.spec), "sha256": spec_sha},
        "release_files_sha256": {k: sha256_of(v) for k, v in sorted(release.paths.items())},
        "summary": dict(difference.summary),
        "class_counts_six_stages": {k: totals.get(k, 0) for k in KINDS},
        "against_the_verifier": comparison,
        "plan": {"enrollments to re-date": len(difference.items("enrollment_updates")),
                 "events to update": len(difference.items("event_updates")),
                 "events to create": len(difference.items("event_creates")),
                 "expected effect": difference.expected_effect(),
                 "values in a new event not written, several source values": several,
                 "by stage": difference.stage_summary},
        "left_as_is": dict(sorted(difference.left.items())),
        "against_the_pilot_record": remaining,
        "backup": backup, "pilot": pilot, "validation_before_the_write": validation,
        "written": written, "write_refused": failure, "read_back": checked,
        "participant_level_files": "outside the repository tree, owner-only",
        "requests_by_method": dict(requests_made),
    }
    path = os.path.join(RESULTS_DIR, f"core_stage_loader_{suffix}.json")
    with open(path, "w") as fh:
        json.dump(report, fh, indent=1)
    out(f"\nWrote {path}")
    detail_path = os.path.join(folder, f"core_stage_loader_detail_{suffix}.json")
    with private_file(detail_path) as fh:
        json.dump({"slots": difference.detail, "changes": difference.changes,
                   "plan": difference.digests()}, fh)
    out(f"Wrote {detail_path} (participant-level, owner-only)")
    out(f"Requests: {dict(requests_made)}")
    if comparison and not comparison["identical"]:
        return 1
    if remaining and not remaining["identical"]:
        return 1
    if checked and not checked["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
