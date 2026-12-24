#!/usr/bin/env python3
"""Verify the six core clinical stages, the attributes and the enrollments in full.

WHY THIS EXISTS
---------------
The twenty sensor and per-record stages are compared with the AI-READI files
field by field. The six core stages (vitals, survey, laboratory, medications,
device metadata, CGM summary) were covered only by a constant carried over
from an earlier phase, which could not be re-run, looked at populated values
only and said nothing about attributes, enrollments, sites or event dates.
This script closes that gap. It reads the release, reads the registry, and
puts every field of every expected or existing event in exactly one class:

    matched                 registry value equals the source value
    empty, expected         both empty
    empty by rule           the source holds only a non-response code, which
                            the specification says is not stored, and the
                            registry is empty
    missing in registry     source has a value, registry does not
    unexpected in registry  registry has a value, source does not
    mismatched              both have a value and they differ
    ambiguous source        the source holds several distinct values

READ-ONLY. Every request is a GET; any other method is refused before it is
sent. The script stops unless DHIS2_AUDITOR_USER and DHIS2_AUDITOR_PASS are
set, because common.dhis2.get_session(read_only=True) would otherwise fall
back to the write account without saying so. --allow-write-account lifts that
stop for a run the operator has agreed to; the result file records it.

INDEPENDENT. Nothing here imports the core importer, common/registry_fields.py
or a notebook, and registry_master_v3.csv is never read. Expected values come
from the release files and from core_stage_specification.csv, which is written
once (--build-spec) from the mapping rules in metadata/build_mapping_dictionary.py
and then frozen, so the rules are fixed before any registry value is seen.

RULES
-----
  * The variable code is the text before the first comma of
    measurement_source_value or observation_source_value.
  * The value of a row is value_as_number, or value_as_string when the number
    is empty (observation only). Every distinct value per participant and
    variable is kept, not the first.
  * rule "sentinel": the codes 555, 777 and 888 are missing.
    rule "boolean":  the same, then 1 is "true" and 0 is "false".
    rule "copy":     the value as it is.
  * Non-response rule: a source value equal to one of the field's
    non-response codes is not stored. The specification lists the codes of
    each field: those of 99, 555, 777, 888 and 999 that the AI-READI codebook
    gives the item as an answer choice ("Don't know", "Prefer not to say",
    "Not sure", and "Other" for one item). A field the codebook gives no such
    choice keeps the number as a value. A slot emptied by this rule, or by
    rule "sentinel" or "boolean", is counted as "empty by rule".
  * A manifest or participants.tsv cell that is empty or holds the literal
    None or nan is missing.
  * INTEGER, BOOLEAN and TEXT must be identical after trimming. NUMBER must
    agree to within half a unit of the last decimal the registry stores; the
    largest difference of each field is reported.
  * A participant is expected to have an event in a stage when the source
    holds at least one value for it after these rules.
  * A field with a value map stores the label of the source code, for example
    the marital status item of the survey stage. The map is in the
    specification and comes from the answer rows of the AI-READI codebook.
  * Dates follow the specification's date rules. Laboratory and medications
    events carry the earliest date among the participant's own source rows of
    the stage; the other four stages and the enrollment carry the
    participant's study visit date.

OPEN DEFECTS, recorded in the result file and left as they are
---------------------------------------------------------------
  * Four check-all items of the survey stage hold one code although a
    participant may have selected several. The registry keeps the last source
    row, which is the largest code. Those slots stay in class "ambiguous".
  * A participant whose assessment is in the release twice, with different
    values, has slots with two source values. They stay "ambiguous" too.

USAGE (from the repository root)
--------------------------------
    python3 "7. verification data script/core_stage_verification.py"
    python3 "7. verification data script/core_stage_verification.py" --self-test
    python3 "7. verification data script/core_stage_verification.py" --build-spec <ai-readi-docs>

--self-test needs the dataset and no server. It builds a stand-in registry
from the source, checks that it compares clean, and then runs the planted
faults and the second route on it.

OUTPUT
------
    results/core_stage_verification_<date>.json   counts only (--label adds a suffix)
    results/core_stage_fields_<date>.csv          one row per field, counts only
    core_stage_mismatches.json                    participant-level detail, gitignored

Nothing that identifies a participant is printed or written to results/.
The exit status is 0 when nothing is wrong, 1 when anything is.
"""

import argparse
import ast
import collections
import copy
import csv
import datetime as dt
import hashlib
import importlib.util
import json
import os
import random
import re
import subprocess
import sys
from decimal import Decimal, InvalidOperation

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import pandas as pd  # noqa: E402

from common import aireadi, dhis2  # noqa: E402
from common import metadata_uids as M  # noqa: E402

RESULTS_DIR = os.path.join(HERE, "results")
SPEC_FILE = os.path.join(HERE, "core_stage_specification.csv")
DETAIL_FILE = os.path.join(HERE, "core_stage_mismatches.json")
COMMITTED_METADATA = os.path.join(REPO, "metadata", "diabetes_registry_program.json")
MAPPING_RULES = os.path.join(REPO, "metadata", "build_mapping_dictionary.py")

# uid, name, fields, events reported before this check existed
CORE_STAGES = [
    ("pPnmbpD0ezN", "Vitals & Measurements", 9, 2280),
    ("mSxyjQ312Wn", "Health & Lifestyle Survey", 201, 2280),
    ("A9VtcZJAQNt", "Clinical Laboratory & Assessment Measurements", 96, 2277),
    ("Ecq1N4NMOGE", "Medications \u2013 Current", 10, 2203),
    ("WInjYXeubkb", "Device & Sensor Metadata", 6, 2154),
    ("Z7Gdp0CXP9K", "CGM Summary", 3, 2245),
]
STAGE_NAME = {uid: name for uid, name, _, _ in CORE_STAGES}
SITE_ORG_UNITS = {"UAB": "jZmnwTrmXnR", "UCSD": "mPQv3n3GQDK", "UW": "dFnKYalCXGc"}
SITE_OF_ORG_UNIT = {v: k for k, v in SITE_ORG_UNITS.items()}
FALLBACK_DATE = "2023-06-01"
SENTINELS = (Decimal(555), Decimal(777), Decimal(888))
NULL_LITERALS = {"", "none", "nan", "null"}
PRIOR_REPORTED_VALUES = 82302
EXPECTED_RELEASE = "3.0.0"
SECOND_ROUTE_STAGES = ("pPnmbpD0ezN", "A9VtcZJAQNt")
CLASSES = ("matched", "empty_expected", "empty_by_rule", "missing", "unexpected", "mismatched", "ambiguous")
NUMERIC_TYPES = ("NUMBER", "UNIT_INTERVAL", "PERCENTAGE")
SPEC_COLUMNS = ["kind", "stage_uid", "stage", "name", "uid", "value_type", "source_file",
                "source_variable", "rule", "transformation", "value_map", "non_response_codes"]
# Codes that stand for "no answer" where the codebook lists them as a choice of the item.
NON_RESPONSE_CODES = ("99", "555", "777", "888", "999")
CHOICE_FIELD_TYPES = ("radio", "dropdown", "checkbox", "yesno", "truefalse")
# Check-all items stored in a single-code field. Source variables.
CHECK_ALL_ITEMS = ("fh_dm2ptsp", "fh_dm2sbsp", "pxhi2", "sumrjtrt")
DATE_RULES = ("study_visit_date", "earliest_source_row_date")
# Stages whose events are dated by their own source rows. Every other stage,
# and the enrollment, takes the participant's study visit date.
STAGES_DATED_BY_SOURCE_ROWS = ("A9VtcZJAQNt", "Ecq1N4NMOGE")
# Fields that store the label of a coded answer instead of the code.
LABELLED_FIELDS = (("mSxyjQ312Wn", "cl_maristat"),)
HISTORY_TERMS = ["import_hba1c", "lbscat_a1c", "cmtrt_insln", "env_n_observations",
                 "act_wrist_worn_on", "moca_total_score", "pxrd54", "viaoscyl"]


def say(text=""):
    print(text, flush=True)


# ---------------------------------------------------------------- specification

def build_specification(docs_path):
    """Write the frozen specification from the mapping rules.

    The rules live in metadata/build_mapping_dictionary.py. Its stage rows are
    taken as computed; its attribute table sits under the __main__ guard, so
    it is read as a literal.
    """
    saved = sys.argv
    sys.argv = [MAPPING_RULES, REPO, docs_path, os.devnull]
    try:
        module_spec = importlib.util.spec_from_file_location("mapping_rules", MAPPING_RULES)
        rules = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(rules)
    finally:
        sys.argv = saved

    attribute_table = None
    with open(MAPPING_RULES) as fh:
        for node in ast.walk(ast.parse(fh.read())):
            if isinstance(node, ast.Assign) and any(
                    getattr(target, "id", None) == "attr" for target in node.targets):
                attribute_table = ast.literal_eval(node.value)
    if attribute_table is None:
        sys.exit("ERROR: no attribute table found in build_mapping_dictionary.py")

    with open(COMMITTED_METADATA) as fh:
        program = json.load(fh)
    plain = lambda name: name.replace("\u2013", "-")  # noqa: E731
    uid_of_stage = {plain(s["name"]): s["id"] for s in program["programStages"]}
    core = {plain(name): uid for uid, name, _, _ in CORE_STAGES}

    def rule_of(value_type, transformation):
        if value_type == "BOOLEAN":
            return "boolean"
        return "sentinel" if "555" in transformation else "copy"

    # code -> label of every coded answer, from the codebook's answer rows
    codebook = os.path.join(docs_path, "versioned_docs", f"version-{EXPECTED_RELEASE}",
                            "static", "json", "mappings.json")
    labels = collections.defaultdict(dict)
    choices = collections.defaultdict(dict)   # item -> code -> label, from the item's own choice list
    with open(codebook) as fh:
        for entry in json.load(fh):
            if entry["temp_Question_or_Answer"] == "Answer":
                if entry.get("FIELD_ID"):
                    labels[entry["FIELD_ID"].strip()][entry["SRC_CODE"].strip()] = entry["TARGET_CONCEPT_NAME"].strip()
            elif entry.get("FIELD_TYPE") in CHOICE_FIELD_TYPES:
                for part in (entry.get("Choices_Calculations_OR_Slider_Labels") or "").split("|"):
                    if "," in part:
                        code, label = part.split(",", 1)
                        choices[entry["SRC_CODE"].strip()][code.strip()] = label.strip()

    def non_response_of(source_file, variable):
        """The item's own choices among the non-response codes, as code=label pairs."""
        if "measurement.csv" not in source_file and "observation.csv" not in source_file:
            return ""
        pairs = [(code, choices[variable][code]) for code in NON_RESPONSE_CODES if code in choices.get(variable, {})]
        if any(c in label for _, label in pairs for c in ";="):
            sys.exit(f"ERROR: a non-response label of {variable} holds ; or =")
        return ";".join(f"{code}={label}" for code, label in pairs)

    def value_map_of(stage_uid, name, variable):
        """Code=label pairs of a labelled field. A non-response code has no label to store."""
        if (stage_uid, name) not in LABELLED_FIELDS:
            return ""
        pairs = {code: label for code, label in labels[variable].items()
                 if not (code in NON_RESPONSE_CODES and code in choices.get(variable, {}))}
        if not pairs or any(c in code + label for code, label in pairs.items() for c in ";="):
            sys.exit(f"ERROR: no usable answer labels for {variable} in the codebook")
        return ";".join(f"{code}={label}" for code, label in pairs.items())

    out, stage_text = [], {}
    for row in rules.rows:
        stage, name, uid, value_type = row[0], row[1], row[2], row[3]
        if stage not in core:
            continue
        source_file, variable, transformation = row[6], row[7], row[13]
        stage_text[uid_of_stage[stage]] = stage
        value_map = value_map_of(uid_of_stage[stage], name, variable)
        out.append(["field", uid_of_stage[stage], stage, name, uid, value_type, source_file,
                    variable, rule_of(value_type, transformation),
                    "code replaced by its label" if value_map else transformation, value_map,
                    non_response_of(source_file, variable)])
    for attribute in program["trackedEntityAttributes"]:
        source_file, variable, transformation = attribute_table[attribute["name"]]
        out.append(["attribute", "", "", attribute["name"], attribute["id"],
                    attribute["valueType"], source_file, variable,
                    rule_of(attribute["valueType"], transformation), transformation, "", ""])
    for stage_uid, _, _, _ in CORE_STAGES:
        if stage_uid in STAGES_DATED_BY_SOURCE_ROWS:
            out.append(["event_date", stage_uid, stage_text[stage_uid], "event date", "", "DATE",
                        "the stage's own rows in clinical_data", "measurement_date or observation_date",
                        "earliest_source_row_date",
                        "earliest date among the participant's source rows of the stage", "", ""])
        else:
            out.append(["event_date", stage_uid, stage_text[stage_uid], "event date", "", "DATE",
                        "participants.tsv", "study_visit_date", "study_visit_date",
                        "the participant's study visit date", "", ""])
    out.append(["enrollment_date", "", "", "enrollment date and incident date", "", "DATE",
                "participants.tsv", "study_visit_date", "study_visit_date",
                "the participant's study visit date", "", ""])

    unresolved = [r for r in out if "NOT RESOLVED" in " ".join(r)]
    with open(SPEC_FILE, "w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(SPEC_COLUMNS)
        writer.writerows(out)
    kinds = collections.Counter(r[0] for r in out)
    say(f"Wrote {SPEC_FILE}")
    say(f"  fields: {kinds['field']}   attributes: {kinds['attribute']}   "
        f"date rules: {kinds['event_date'] + kinds['enrollment_date']}   "
        f"fields with a value map: {sum(1 for r in out if r[10])}   "
        f"fields with non-response codes: {sum(1 for r in out if r[11])}   NOT RESOLVED: {len(unresolved)}")
    for r in unresolved:
        say(f"    {r[2]} / {r[3]}")
    return 1 if unresolved or kinds["field"] != 325 or kinds["attribute"] != 10 or kinds["event_date"] != 6 else 0


def load_specification(path=SPEC_FILE):
    """Field rows, attribute rows and the date rules ({stage uid or "enrollment": rule}).

    A specification written before the date rules existed has none; every date
    is then held to the study visit date, as the first run of this check did.
    """
    if not os.path.exists(path):
        sys.exit(f"ERROR: {path} is missing. Build it once with --build-spec <ai-readi-docs>.")
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        pairs = [pair.split("=", 1) for pair in (row.get("value_map") or "").split(";") if pair]
        row["map"] = {code: label for code, label in pairs}
        row["codes"] = {Decimal(pair.split("=", 1)[0]) for pair in (row.get("non_response_codes") or "").split(";")
                        if pair}
    fields = [r for r in rows if r["kind"] == "field"]
    attributes = [r for r in rows if r["kind"] == "attribute"]
    date_rules = {r["stage_uid"]: r["rule"] for r in rows if r["kind"] == "event_date"}
    date_rules.update({"enrollment": r["rule"] for r in rows if r["kind"] == "enrollment_date"})
    if not date_rules:
        date_rules = {key: "study_visit_date" for key in list(STAGE_NAME) + ["enrollment"]}
    return fields, attributes, date_rules


def rule_problems(fields, attributes, date_rules):
    """Rules the specification must state for this check to test them."""
    problems = []
    for key in list(STAGE_NAME) + ["enrollment"]:
        if date_rules.get(key) not in DATE_RULES:
            problems.append(f"{STAGE_NAME.get(key, key)}: no known date rule in the specification")
    for row in fields + attributes:
        if row["map"] and row["value_type"] not in ("TEXT", "LONG_TEXT"):
            problems.append(f"{row['name']}: a value map on a field that is not text")
        if any(format(code, "f") not in NON_RESPONSE_CODES for code in row["codes"]):
            problems.append(f"{row['name']}: a non-response code that is not one of {', '.join(NON_RESPONSE_CODES)}")
        if any(to_decimal(code) in row["codes"] for code in row["map"]):
            problems.append(f"{row['name']}: a code is both in the value map and a non-response code")
    return problems


def rule_date(source, key, pid):
    """The date the specification gives one participant's event of a stage, or the enrollment.

    None when the rule is the earliest source row and the stage has no dated row for the participant.
    """
    if getattr(source, "date_rules", {}).get(key, "study_visit_date") == "earliest_source_row_date":
        dates = getattr(source, "row_dates", {}).get(key, {}).get(pid)
        return dates[0] if dates else None
    return source.participants[pid]["study_visit_date"]


# ---------------------------------------------------------------- source reader

def sha256_of(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def dataset_release():
    path = os.path.join(aireadi.root(), "metadata", "dataset_description.json")
    try:
        with open(path) as fh:
            return json.load(fh).get("version"), path
    except OSError:
        return None, path


def iso_date(text):
    """measurement.csv writes 2024-01-15 and observation.csv writes 1/15/24."""
    text = text.strip()
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2})", text)
    if match:
        return f"20{match[3]}-{int(match[1]):02d}-{int(match[2]):02d}"
    return text[:10]


def read_tsv(path):
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh, delimiter="\t"))


class Source:
    """Every value the release holds for the specified variables."""

    def __init__(self, fields, attributes):
        self.files = {}
        self.rows_without_value = collections.Counter()
        self.table_of = collections.defaultdict(set)

        path = aireadi.participants_file()
        self.files["participants.tsv"] = path
        self.participants = {r["person_id"].strip(): r for r in read_tsv(path)}
        self.participant_rows = len(read_tsv(path))

        path = aireadi.clinical_file("person.csv")
        self.files["clinical_data/person.csv"] = path
        with open(path, newline="") as fh:
            self.person = {r["person_id"].strip(): r for r in csv.DictReader(fh)}

        self.manifests = {}
        for row in fields + attributes:
            if row["source_file"].endswith("manifest.tsv"):
                modality = row["source_file"].split("/")[0]
                if modality not in self.manifests:
                    path = aireadi.manifest_path(modality)
                    self.files[row["source_file"]] = path
                    by_person = collections.defaultdict(list)
                    for r in read_tsv(path):
                        by_person[r["person_id"].strip()].append(r)
                    self.manifests[modality] = by_person

        wanted = {r["source_variable"] for r in fields + attributes
                  if "measurement.csv" in r["source_file"] or "observation.csv" in r["source_file"]}
        self.omop = collections.defaultdict(lambda: collections.defaultdict(list))
        order = 0
        for table in ("measurement", "observation"):
            path = aireadi.clinical_file(f"{table}.csv")
            self.files[f"clinical_data/{table}.csv"] = path
            code_column, date_column = f"{table}_source_value", f"{table}_date"
            columns = ["person_id", code_column, date_column, "value_as_number", "value_source_value"]
            if table == "observation":
                columns.append("value_as_string")
            for chunk in pd.read_csv(path, dtype=str, keep_default_na=False, usecols=columns,
                                     chunksize=100_000):
                code = chunk[code_column].str.split(",", n=1).str[0].str.strip()
                keep = code.isin(wanted)
                chunk, code = chunk[keep], code[keep]
                strings = chunk["value_as_string"] if table == "observation" else [""] * len(chunk)
                for pid, variable, date, number, string, source_value in zip(
                        chunk["person_id"], code, chunk[date_column], chunk["value_as_number"],
                        strings, chunk["value_source_value"]):
                    order += 1
                    self.table_of[variable].add(table)
                    value = number.strip() or string.strip()
                    if not value:
                        self.rows_without_value[variable] += 1
                        continue
                    self.omop[variable][pid.strip()].append(
                        (order, iso_date(date), value, {"value_as_string": string.strip(),
                                              "value_source_value": source_value.strip()}))

    def candidates(self, row, pid):
        """Source cells for one field of one participant: (order, date, text, alternatives)."""
        source_file, variable = row["source_file"], row["source_variable"]
        if "measurement.csv" in source_file or "observation.csv" in source_file:
            return self.omop[variable].get(pid, ()) if variable in self.omop else ()
        if source_file.endswith("person.csv"):
            record = self.person.get(pid)
            return [(0, "", record[variable], {})] if record else ()
        if source_file == "participants.tsv":
            record = self.participants.get(pid)
            return [(0, "", record[variable], {})] if record else ()
        records = self.manifests[source_file.split("/")[0]].get(pid, ())
        return [(i, "", r[variable], {}) for i, r in enumerate(records)]

    def stage_dates(self, fields):
        """{stage uid: {person_id: sorted dates of the source rows of that stage}}."""
        out = collections.defaultdict(lambda: collections.defaultdict(set))
        for row in fields:
            if not self.is_file_cell(row):
                for pid, cells in self.omop.get(row["source_variable"], {}).items():
                    out[row["stage_uid"]][pid].update(cell[1] for cell in cells if cell[1])
        return {stage: {pid: sorted(dates) for pid, dates in people.items()} for stage, people in out.items()}

    def is_file_cell(self, row):
        return "measurement.csv" not in row["source_file"] and "observation.csv" not in row["source_file"]


def to_decimal(text):
    try:
        value = Decimal(text.strip())
    except (InvalidOperation, AttributeError):
        return None
    return value if value.is_finite() else None


class Expected:
    """What the registry should hold for one slot."""
    __slots__ = ("values", "entries", "dropped", "codes", "raw", "alternatives")

    def __init__(self):
        self.values = []        # distinct values after the rule, in file order
        self.entries = []       # (value, order, date), one per source cell kept
        self.dropped = []       # source texts removed by the rule
        self.codes = []         # of those, the non-response codes
        self.raw = []           # source texts kept
        self.alternatives = []  # other columns of the same source rows


EMPTY = Expected()


def expected_of(row, cells, file_cell):
    """Apply the field's rule to its source cells."""
    if not cells:
        return EMPTY
    out = Expected()
    value_type, rule = row["value_type"], row["rule"]
    for order, date, text, alternatives in cells:
        text = text.strip()
        if file_cell and text.lower() in NULL_LITERALS:
            if text:
                out.dropped.append(text)
            continue
        number = to_decimal(text)
        if number is not None and (number in row.get("codes", ()) or (
                rule in ("sentinel", "boolean") and number in SENTINELS)):
            out.dropped.append(text)
            out.codes.append(text)
            continue
        if value_type == "BOOLEAN":
            value = "true" if number == 1 else "false" if number == 0 else ("not boolean", text)
        elif value_type in NUMERIC_TYPES or value_type.startswith("INTEGER"):
            value = number if number is not None else ("not numeric", text)
        elif row.get("map"):
            value = row["map"].get(text, ("no label for this code", text))
        else:
            value = text
        out.raw.append(text)
        out.alternatives.append(alternatives)
        out.entries.append((value, order, date))
        if value not in out.values:
            out.values.append(value)
    if not out.values and not out.dropped:
        return EMPTY
    return out


def build_expected(source, rows, participants):
    """{uid: {person_id: Expected}}, holding only the participants with a source cell."""
    index = {}
    for row in rows:
        file_cell = source.is_file_cell(row)
        per_person = {}
        for pid in participants:
            cells = source.candidates(row, pid)
            if cells:
                expected = expected_of(row, cells, file_cell)
                if expected is not EMPTY:
                    per_person[pid] = expected
        index[row["uid"]] = per_person
    return index


# ---------------------------------------------------------------- comparison rules

def same_value(registry_text, value, value_type):
    """(equal, numeric difference or None)."""
    text = registry_text.strip()
    if value_type in NUMERIC_TYPES:
        stored = to_decimal(text)
        if stored is None or not isinstance(value, Decimal):
            return False, None
        decimals = max(0, -stored.as_tuple().exponent)
        difference = abs(stored - value)
        return difference <= Decimal(5).scaleb(-(decimals + 1)), difference
    if value_type.startswith("INTEGER"):
        if not re.fullmatch(r"-?\d+", text) or not isinstance(value, Decimal):
            return False, None
        return Decimal(text) == value, abs(Decimal(text) - value)
    return text == value, None


def valid_type(text, value_type, options):
    """True, False, or None when the type is not one this script checks."""
    text = text.strip()
    if options is not None and text not in options:
        return False
    if value_type in NUMERIC_TYPES:
        return to_decimal(text) is not None
    if value_type == "INTEGER":
        return bool(re.fullmatch(r"-?\d+", text))
    if value_type == "INTEGER_POSITIVE":
        return bool(re.fullmatch(r"\d+", text)) and int(text) > 0
    if value_type == "INTEGER_ZERO_OR_POSITIVE":
        return bool(re.fullmatch(r"\d+", text))
    if value_type == "BOOLEAN":
        return text in ("true", "false")
    if value_type == "TRUE_ONLY":
        return text == "true"
    if value_type in ("TEXT", "LONG_TEXT"):
        return True
    return None


def classify(registry_text, expected, value_type):
    """(class, numeric difference or None) for one slot."""
    stored = registry_text is not None and registry_text.strip() != ""
    count = len(expected.values)
    if not stored:
        if count:
            return "missing", None
        return ("empty_by_rule" if expected.codes else "empty_expected"), None
    if count == 0:
        return "unexpected", None
    if count > 1:
        return "ambiguous", None
    equal, difference = same_value(registry_text, expected.values[0], value_type)
    return ("matched" if equal else "mismatched"), difference


def explanations(registry_text, expected, value_type, slot_class):
    """Why a slot might differ. For the detail file and the aggregate diagnostics."""
    notes = []
    text = registry_text.strip() if registry_text else ""
    number = to_decimal(text) if text else None
    if slot_class == "unexpected":
        for dropped in expected.dropped:
            dropped_number = to_decimal(dropped)
            if dropped in expected.codes:
                if number is not None and number == dropped_number:
                    notes.append("source non-response code stored as a value")
                elif text == "false":
                    notes.append("source non-response code stored as false")
                else:
                    notes.append("source holds only a non-response code")
            elif dropped.lower() in NULL_LITERALS:
                notes.append("source null literal stored as text" if text.lower() == dropped.lower()
                             else "source holds only a null literal")
        if not expected.dropped:
            notes.append("no source cell at all")
    if slot_class == "missing":
        numbers = [to_decimal(text) for text in expected.raw]
        if any(v is None for v in numbers):
            notes.append("other source value")
        elif all(v in SENTINELS for v in numbers):
            notes.append("source value is 555, 777 or 888")
        elif all(v == 999 for v in numbers):
            notes.append("source value is 999")
        elif all(v == 99 for v in numbers):
            notes.append("source value is 99")
        elif all(v < 0 for v in numbers):
            notes.append("source value is negative")
        else:
            notes.append("other source value")
    if slot_class == "mismatched":
        for alternatives in expected.alternatives:
            for column, other in alternatives.items():
                if other and (other == text or (number is not None and to_decimal(other) == number)):
                    notes.append(f"equals {column}")
        value = expected.values[0]
        if isinstance(value, Decimal) and number is not None:
            if value_type in NUMERIC_TYPES:
                decimals = max(0, -number.as_tuple().exponent)
                if abs(number - value) < Decimal(1).scaleb(-decimals):
                    notes.append("within one unit of the last stored decimal")
            if number == value:
                notes.append("same number in another format")
            elif float(number) == float(value):
                notes.append("same IEEE double, the text differs beyond its precision")
            elif abs(number - value) < Decimal("1e-9"):
                notes.append("difference below 0.000000001")
        elif isinstance(value, str) and number is not None and to_decimal(value) == number:
            notes.append("same number in another format")
        if not notes:
            notes.append("different value")
    return sorted(set(notes))


def rule_hits(registry_text, expected, value_type):
    """Which selection rules reproduce the stored value of an ambiguous slot."""
    entries = expected.entries
    picks = {
        "first in file": min(entries, key=lambda e: e[1])[0],
        "last in file": max(entries, key=lambda e: e[1])[0],
        "earliest date": min(entries, key=lambda e: (e[2], e[1]))[0],
        "latest date": max(entries, key=lambda e: (e[2], -e[1]))[0],
    }
    numbers = [e[0] for e in entries if isinstance(e[0], Decimal)]
    if len(numbers) == len(entries):
        picks["smallest value"], picks["largest value"] = min(numbers), max(numbers)
    hits = [name for name, value in picks.items() if same_value(registry_text, value, value_type)[0]]
    if any(same_value(registry_text, value, value_type)[0] for value in expected.values):
        hits.append("any source value")
    return hits


def printable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, tuple):
        return f"{value[1]} ({value[0]})"
    return value


# ---------------------------------------------------------------- registry snapshot

def guard_get_only(session, log):
    """Refuse anything but GET, and count what is sent."""
    send = session.request

    def request(method, url, *args, **kwargs):
        if str(method).upper() != "GET":
            raise dhis2.Dhis2Error(f"refusing {method}: this script is read-only")
        log[str(method).upper()] += 1
        return send(method, url, *args, **kwargs)

    session.request = request
    return session


def fetch_collection(session, path, params, keys):
    """All pages, across every organisation unit when the account may ask for that."""
    try:
        return dhis2.fetch_all_pages(session, path, dict(params, orgUnitMode="ALL"), keys), "ALL"
    except dhis2.Dhis2Error:
        return dhis2.fetch_all_pages(session, path, params, keys), "account default"


def fetch_snapshot(session):
    entities, mode = fetch_collection(session, "tracker/trackedEntities", {
        "program": M.PROGRAM_UID,
        "fields": "trackedEntity,orgUnit,attributes[attribute,value],"
                  "enrollments[enrollment,program,orgUnit,status,enrolledAt,occurredAt]",
    }, ("trackedEntities", "instances"))
    snapshot = {"tracked_entities": [], "events": [], "org_unit_mode": mode}
    for item in entities:
        snapshot["tracked_entities"].append({
            "trackedEntity": item["trackedEntity"],
            "orgUnit": item.get("orgUnit"),
            "attributes": {a["attribute"]: a.get("value") for a in item.get("attributes", [])},
            "enrollments": [e for e in item.get("enrollments", [])
                            if e.get("program", M.PROGRAM_UID) == M.PROGRAM_UID],
        })
    for uid, name, _, _ in CORE_STAGES:
        events, _ = fetch_collection(session, "tracker/events", {
            "program": M.PROGRAM_UID, "programStage": uid,
            "fields": "event,programStage,orgUnit,status,occurredAt,trackedEntity,enrollment,"
                      "dataValues[dataElement,value]",
        }, ("events", "instances"))
        for item in events:
            snapshot["events"].append({
                "event": item["event"], "programStage": item["programStage"],
                "orgUnit": item.get("orgUnit"), "status": item.get("status"),
                "occurredAt": item.get("occurredAt") or "",
                "trackedEntity": item.get("trackedEntity"), "enrollment": item.get("enrollment"),
                "dataValues": {d["dataElement"]: d.get("value") for d in item.get("dataValues", [])},
            })
        say(f"  fetched {len(events):>6,} events  {name}")
    return snapshot


def stand_in_snapshot(source, fields, attributes, expected):
    """A registry that holds exactly what the source says, for --self-test."""
    snapshot = {"tracked_entities": [], "events": [], "org_unit_mode": "stand-in"}
    by_stage = collections.defaultdict(list)
    for row in fields:
        by_stage[row["stage_uid"]].append(row)

    def first(row, pid):
        item = expected[row["uid"]].get(pid, EMPTY)
        if not item.values:
            return None
        index = min(range(len(item.entries)), key=lambda i: item.entries[i][1])
        value = item.entries[index][0]
        return value if isinstance(value, str) else item.raw[index]

    for pid, record in source.participants.items():
        entity = dhis2.generate_uid("stand-in-entity", pid)
        enrollment = dhis2.generate_uid("stand-in-enrollment", pid)
        org_unit = SITE_ORG_UNITS[record["clinical_site"]]
        date = rule_date(source, "enrollment", pid) + "T00:00:00.000"
        values = {row["uid"]: first(row, pid) for row in attributes}
        snapshot["tracked_entities"].append({
            "trackedEntity": entity, "orgUnit": org_unit,
            "attributes": {k: v for k, v in values.items() if v is not None},
            "enrollments": [{"enrollment": enrollment, "program": M.PROGRAM_UID, "orgUnit": org_unit,
                             "status": "COMPLETED", "enrolledAt": date, "occurredAt": date}],
        })
        for stage_uid, rows in by_stage.items():
            values = {row["uid"]: first(row, pid) for row in rows}
            values = {k: v for k, v in values.items() if v is not None}
            if values:
                snapshot["events"].append({
                    "event": dhis2.generate_uid("stand-in-event", pid, stage_uid),
                    "programStage": stage_uid, "orgUnit": org_unit, "status": "COMPLETED",
                    "occurredAt": (rule_date(source, stage_uid, pid) or record["study_visit_date"]) + "T00:00:00.000",
                    "trackedEntity": entity, "enrollment": enrollment,
                    "dataValues": values,
                })
    return snapshot


# ---------------------------------------------------------------- comparison

def compare(snapshot, source, fields, attributes, expected, options):
    """Classify everything. Returns (aggregate counts, participant-level findings)."""
    findings = []

    def note(kind, pid="", field="", event="", **detail):
        findings.append({"kind": kind, "person_id": pid, "field": field, "event": event, **detail})

    out = {}
    source_ids = set(source.participants)

    # ---- participants, enrollments, sites
    person_of, entities_of = {}, collections.defaultdict(list)
    for entity in snapshot["tracked_entities"]:
        pid = (entity["attributes"].get(M.PERSON_ID_ATTR_UID) or "").strip()
        person_of[entity["trackedEntity"]] = pid
        entities_of[pid].append(entity)
    registry_ids = set(entities_of) - {""}
    people = collections.Counter()
    people["tracked entities in the registry"] = len(snapshot["tracked_entities"])
    people["participants in participants.tsv"] = len(source_ids)
    people["rows in participants.tsv"] = source.participant_rows
    people["participants in person.csv"] = len(source.person)
    people["identifiers in both"] = len(registry_ids & source_ids)
    for entity in entities_of.get("", []):
        people["tracked entities without an identifier"] += 1
        note("participant:no identifier", event=entity["trackedEntity"])
    for pid in sorted(registry_ids - source_ids):
        people["tracked entities not in the dataset"] += len(entities_of[pid])
        note("participant:not in the dataset", pid)
    for pid in sorted(source_ids - registry_ids):
        people["participants missing from the registry"] += 1
        note("participant:missing from the registry", pid)
    for pid in sorted(registry_ids):
        if len(entities_of[pid]) > 1:
            people["identifiers held by more than one tracked entity"] += 1
            note("participant:duplicate identifier", pid, count=len(entities_of[pid]))
    if set(source.person) != source_ids:
        people["identifiers differing between person.csv and participants.tsv"] = len(
            set(source.person) ^ source_ids)

    enrollment_count, enrollment_status = collections.Counter(), collections.Counter()
    sites = collections.Counter()
    enrollments_of = collections.defaultdict(set)
    for pid in sorted(registry_ids & source_ids):
        record = source.participants[pid]
        site_unit = SITE_ORG_UNITS.get(record["clinical_site"])
        for entity in entities_of[pid]:
            enrollment_count[len(entity["enrollments"])] += 1
            if len(entity["enrollments"]) != 1:
                note("participant:enrollment count", pid, count=len(entity["enrollments"]))
            if entity["orgUnit"] == site_unit:
                sites["tracked entity at its site"] += 1
            else:
                sites["tracked entity at another organisation unit"] += 1
                note("participant:organisation unit", pid, registry=entity["orgUnit"], source=site_unit)
            for enrollment in entity["enrollments"]:
                enrollments_of[pid].add(enrollment["enrollment"])
                enrollment_status[enrollment.get("status")] += 1
                if enrollment.get("orgUnit") == site_unit:
                    sites["enrollment at its site"] += 1
                else:
                    sites["enrollment at another organisation unit"] += 1
                    note("enrollment:organisation unit", pid, event=enrollment["enrollment"],
                         registry=enrollment.get("orgUnit"), source=site_unit)
                wanted = rule_date(source, "enrollment", pid)
                for key in ("enrolledAt", "occurredAt"):
                    stored = (enrollment.get(key) or "")[:10]
                    if stored == wanted:
                        sites[f"enrollment {key} follows the date rule"] += 1
                    else:
                        sites[f"enrollment {key} differs from the date rule"] += 1
                        if stored == FALLBACK_DATE:
                            sites[f"enrollment {key} is {FALLBACK_DATE}"] += 1
                        note("enrollment:date", pid, field=key, event=enrollment["enrollment"],
                             registry=stored, source=wanted)
    out["participants"] = dict(people)
    out["enrollments"] = {"per tracked entity": {str(k): v for k, v in sorted(enrollment_count.items())},
                          "status": dict(enrollment_status),
                          "date rule": getattr(source, "date_rules", {}).get("enrollment", "study_visit_date"),
                          **dict(sites)}

    # ---- slots, shared by attributes and stage fields
    per_field = {}
    types = collections.Counter()
    ambiguous_rules = collections.Counter()
    by_rule = collections.Counter()      # (stage, code) -> slots empty by rule
    doubled, doubled_people = collections.Counter(), set()

    def slot(row, pid, registry_text, event_uid, kind, event_present=True):
        uid, value_type = row["uid"], row["value_type"]
        item = expected[uid].get(pid, EMPTY)
        slot_class, difference = classify(registry_text, item, value_type)
        stats = per_field.setdefault(uid, {"classes": collections.Counter(), "largest": None,
                                           "notes": collections.Counter(),
                                           "rules": collections.Counter(), "detail": collections.Counter()})
        stats["classes"][slot_class] += 1
        if item.dropped and slot_class == "empty_expected":
            stats["detail"]["empty, source holds a null literal"] += 1
        if slot_class == "empty_by_rule":
            by_rule[(row["stage"] or "(attributes)", "+".join(sorted(
                {format(to_decimal(code).normalize(), "f") for code in item.codes})))] += 1
        if slot_class == "ambiguous" and row["source_variable"] not in CHECK_ALL_ITEMS:
            doubled["slots"] += 1
            doubled_people.add(pid)
        if registry_text is not None and registry_text.strip() != "":
            check = valid_type(registry_text, value_type, options.get(uid))
            types["valid" if check else "not checked" if check is None else "invalid"] += 1
            if check is False:
                note("type:invalid", pid, uid, event_uid, name=row["name"], value_type=value_type,
                     registry=registry_text)
        if slot_class == "matched":
            if difference is not None and (stats["largest"] is None or difference > stats["largest"]):
                stats["largest"] = difference
            return slot_class
        if slot_class in ("empty_expected", "empty_by_rule"):
            return slot_class
        detail = {"name": row["name"], "stage": row["stage"], "registry": registry_text,
                  "source": [printable(v) for v in item.values], "source_removed_by_rule": item.dropped}
        if slot_class == "missing":
            stats["detail"]["missing, event present" if event_present else "missing, no event"] += 1
            detail["event_present"] = event_present
            reasons = ["no event"] if not event_present else explanations(
                registry_text, item, value_type, slot_class)
            for reason in reasons:
                stats["notes"][f"missing: {reason}"] += 1
            detail["notes"] = reasons
        elif slot_class == "ambiguous":
            hits = rule_hits(registry_text, item, value_type)
            for hit in hits:
                stats["rules"][hit] += 1
                ambiguous_rules[hit] += 1
            ambiguous_rules["slots"] += 1
            detail["reproduced_by"] = hits
            if "any source value" not in hits:
                stats["detail"]["ambiguous, equal to no source value"] += 1
                slot_class_key = "ambiguous, equal to no source value"
                note(f"{kind}:{slot_class_key}", pid, uid, event_uid, **detail)
                return slot_class
        else:
            reasons = explanations(registry_text, item, value_type, slot_class)
            for reason in reasons:
                stats["notes"][f"{slot_class}: {reason}"] += 1
            detail["notes"] = reasons
            if difference is not None:
                detail["difference"] = str(difference)
        note(f"{kind}:{slot_class}", pid, uid, event_uid, **detail)
        return slot_class

    # ---- attributes: ten per dataset participant
    attribute_classes = collections.Counter()
    for pid in sorted(source_ids):
        for entity in entities_of.get(pid) or [None]:
            for row in attributes:
                stored = entity["attributes"].get(row["uid"]) if entity else None
                attribute_classes[slot(row, pid, stored, entity["trackedEntity"] if entity else "",
                                       "attribute", entity is not None)] += 1
    outside = 0
    for pid in sorted(registry_ids - source_ids) + ([""] if "" in entities_of else []):
        for entity in entities_of[pid]:
            outside += sum(1 for v in entity["attributes"].values() if v not in (None, ""))
    out["attributes"] = {"slots": sum(attribute_classes.values()),
                         "classes": {c: attribute_classes.get(c, 0) for c in CLASSES},
                         "values on tracked entities not in the dataset": outside}

    # ---- events and stage fields
    fields_of = collections.defaultdict(list)
    for row in fields:
        fields_of[row["stage_uid"]].append(row)
    events_of = collections.defaultdict(lambda: collections.defaultdict(list))
    unknown_entity = 0
    for event in snapshot["events"]:
        pid = person_of.get(event["trackedEntity"])
        if pid is None:
            unknown_entity += 1
            note("event:unknown tracked entity", event=event["event"])
            pid = ""
        events_of[event["programStage"]][pid].append(event)

    stages, pairs_out = {}, {}
    stray = 0
    for stage_uid, stage_name, field_count, reported in CORE_STAGES:
        rows = fields_of[stage_uid]
        field_uids = {row["uid"] for row in rows}
        existing = events_of[stage_uid]
        expecting = {pid for pid in source_ids
                     if any(expected[row["uid"]].get(pid, EMPTY).values for row in rows)}
        info = collections.Counter()
        status, units = collections.Counter(), collections.Counter()
        row_dates = getattr(source, "row_dates", {}).get(stage_uid, {})
        info["events in the registry"] = sum(len(v) for v in existing.values())
        info["events reported before this check"] = reported
        info["participants expected to have an event"] = len(expecting)
        info["expected events present"] = len(expecting & set(existing))
        for pid in sorted(expecting - set(existing)):
            info["expected events missing"] += 1
            note("event:missing", pid, stage=stage_name)
        classes = collections.Counter()
        for pid in sorted(set(existing) | expecting):
            stage_events = existing.get(pid, [])
            if len(stage_events) > 1:
                info["participants with more than one event"] += 1
                info["events beyond the first"] += len(stage_events) - 1
                for event in stage_events:
                    note("event:duplicate", pid, event=event["event"], stage=stage_name,
                         count=len(stage_events))
            for event in stage_events:
                status[event["status"]] += 1
                units[SITE_OF_ORG_UNIT.get(event["orgUnit"], "other")] += 1
                if pid not in expecting:
                    info["events with no source value at all"] += 1
                    note("event:no source value", pid, event=event["event"], stage=stage_name)
                record = source.participants.get(pid)
                if record:
                    date = event["occurredAt"][:10]
                    wanted = rule_date(source, stage_uid, pid)
                    if date == wanted:
                        info["event date follows the date rule"] += 1
                    else:
                        info["event date differs from the date rule"] += 1
                        if wanted is None:
                            info["of those, the stage has no dated source row to take a date from"] += 1
                        note("event:date", pid, event=event["event"], stage=stage_name,
                             registry=date, source=wanted)
                    if date == record["study_visit_date"]:
                        info["event date equals study_visit_date"] += 1
                    if row_dates.get(pid):
                        if date == row_dates[pid][0]:
                            info["event date equals the earliest date of its source rows"] += 1
                        elif date in row_dates[pid]:
                            info["event date equals a later date of its source rows"] += 1
                        else:
                            info["event date equals no date of its source rows"] += 1
                        if record["study_visit_date"] != row_dates[pid][0]:
                            info["participants whose earliest source row date differs from study_visit_date"] += 1
                    if date == FALLBACK_DATE:
                        info[f"events dated {FALLBACK_DATE}"] += 1
                    if event["orgUnit"] == SITE_ORG_UNITS.get(record["clinical_site"]):
                        info["event at the participant's site"] += 1
                    else:
                        info["event at another organisation unit"] += 1
                        note("event:organisation unit", pid, event=event["event"], stage=stage_name,
                             registry=event["orgUnit"], source=SITE_ORG_UNITS.get(record["clinical_site"]))
                    if event["enrollment"] not in enrollments_of[pid]:
                        info["event outside the participant's enrollment"] += 1
                        note("event:enrollment", pid, event=event["event"], stage=stage_name)
                for uid, value in event["dataValues"].items():
                    if uid not in field_uids and value not in (None, ""):
                        stray += 1
                        note("stray:value", pid, uid, event["event"], stage=stage_name)
            for event in stage_events or [None]:
                for row in rows:
                    stored = event["dataValues"].get(row["uid"]) if event else None
                    classes[slot(row, pid, stored, event["event"] if event else "", "slot",
                                 event is not None)] += 1
        event_rows = sum(max(1, len(existing.get(pid, []))) for pid in set(existing) | expecting)
        stages[stage_uid] = {
            "name": stage_name, "fields": len(rows), "fields in the plan": field_count,
            "date rule": getattr(source, "date_rules", {}).get(stage_uid, "study_visit_date"),
            "event rows (existing events, plus one for each expected event that is missing)": event_rows,
            "slots": len(rows) * event_rows,
            "classes": {c: classes.get(c, 0) for c in CLASSES},
            "events": dict(info), "status": dict(status), "organisation unit": dict(units),
        }

        # items stored under a curated name and a raw name
        by_variable = collections.defaultdict(list)
        for row in rows:
            by_variable[(row["source_file"], row["source_variable"])].append(row)
        for (_, variable), pair in sorted(by_variable.items()):
            if len(pair) != 2:
                continue
            raw = next((r for r in pair if r["name"] == variable), None)
            curated = next((r for r in pair if r is not raw), None)
            if raw is None or curated is None:
                continue
            tally = collections.Counter()
            for pid, stage_events in existing.items():
                for event in stage_events:
                    one, two = event["dataValues"].get(curated["uid"]), event["dataValues"].get(raw["uid"])
                    has_one, has_two = one not in (None, ""), two not in (None, "")
                    implied = expected_of(curated, [(0, "", two, {})], False) if has_two else EMPTY
                    if not has_one and not implied.values:
                        tally["both empty" if not has_two else "agree, raw code is a sentinel"] += 1
                    elif has_one and len(implied.values) == 1 and same_value(
                            one, implied.values[0], curated["value_type"])[0]:
                        tally["agree"] += 1
                    else:
                        tally["disagree"] += 1
                        note("pair:disagree", pid, curated["uid"], event["event"], name=curated["name"],
                             raw_name=raw["name"], curated=one, raw=two)
            pairs_out[variable] = {"curated": curated["name"], "raw": raw["name"], **dict(tally)}

    # ---- slots emptied by the non-response rule, by code
    codes, per_stage = collections.Counter(), collections.defaultdict(collections.Counter)
    for (stage_name, code), count in sorted(by_rule.items()):
        codes[code] += count
        per_stage[stage_name][code] += count
    out["empty by rule"] = {"slots": sum(by_rule.values()), "by code": dict(codes),
                            "by stage": {name: dict(tally) for name, tally in per_stage.items()}}

    # ---- open defects: known, counted here, left as they are
    check_all = {}
    for row in fields:
        if row["source_variable"] not in CHECK_ALL_ITEMS:
            continue
        tally = collections.Counter()
        for pid, stage_events in events_of[row["stage_uid"]].items():
            item = expected[row["uid"]].get(pid, EMPTY)
            if pid not in source_ids or not item.values:
                continue
            tally["participants who answered"] += 1
            if len(item.values) < 2:
                continue
            for event in stage_events:
                text = event["dataValues"].get(row["uid"])
                if text in (None, ""):
                    tally["items with several selections and nothing stored"] += 1
                    continue
                tally["items with several selections"] += 1
                held = [v for v in item.values if same_value(text, v, row["value_type"])[0]]
                tally["selections not stored"] += len(item.values) - len(held)
                last = max(item.entries, key=lambda entry: entry[1])[0]
                numbers = [v for v in item.values if isinstance(v, Decimal)]
                is_last = same_value(text, last, row["value_type"])[0]
                is_largest = (len(numbers) == len(item.values)
                              and same_value(text, max(numbers), row["value_type"])[0])
                tally["stored code is the last source row"] += is_last
                tally["stored code is the largest selected"] += is_largest
                tally["stored code is both"] += is_last and is_largest
        check_all[row["name"]] = dict(tally)
    out["open_defects"] = [
        {"defect": "check-all items stored in a single-code field",
         "rule the registry follows": "of the codes a participant selected, the last source row is kept, "
                                      "which is the largest code; the other selections are not stored",
         "status": "open, left as is",
         "items with several selections": sum(t.get("items with several selections", 0) for t in check_all.values()),
         "selections not stored": sum(t.get("selections not stored", 0) for t in check_all.values()),
         "slots where the rule holds": sum(t.get("stored code is both", 0) for t in check_all.values()),
         "by field": check_all},
        {"defect": "an assessment that is in the release twice with different values",
         "rule the registry follows": "none; each stored value equals one of the two source values",
         "status": "open, nothing written",
         "slots": doubled["slots"], "participants": len(doubled_people - {""})},
    ]

    out["stages"] = stages
    out["events with an unknown tracked entity"] = unknown_entity
    out["values in data elements that are not fields of the stage"] = stray
    out["duplicated items"] = pairs_out
    out["types"] = {k: types.get(k, 0) for k in ("valid", "invalid", "not checked")}
    out["ambiguous"] = dict(ambiguous_rules)
    total = collections.Counter()
    for stage in stages.values():
        total.update(stage["classes"])
        total["slots"] += stage["slots"]
        total["events"] += stage["events"]["events in the registry"]
    out["overall"] = {"slots": total["slots"], "events in the registry": total["events"],
                      "classes": {c: total.get(c, 0) for c in CLASSES}}
    out["per_field"] = per_field
    return out, findings


def finding_key(item):
    return (item["kind"], item["person_id"], item["field"], item["event"])


DISCREPANCY_KINDS_IGNORED = ("slot:ambiguous", "attribute:ambiguous")


def discrepancies(findings):
    """Findings that mean something is wrong. An ambiguous slot that equals one
    of its source values is listed in the detail file but is not an error."""
    return [f for f in findings if f["kind"] not in DISCREPANCY_KINDS_IGNORED]


# ---------------------------------------------------------------- planted faults

def planted_faults(snapshot, source, fields, attributes, expected, options, baseline):
    """Inject one fault at a time into a copy of the snapshot and look for it."""
    base_keys = {finding_key(f) for f in baseline}
    rng = random.Random(20261224)
    person_of = {e["trackedEntity"]: (e["attributes"].get(M.PERSON_ID_ATTR_UID) or "").strip()
                 for e in snapshot["tracked_entities"]}
    row_of = {row["uid"]: row for row in fields}
    counts = collections.Counter(e["programStage"] + "\x1f" + person_of.get(e["trackedEntity"], "")
                                 for e in snapshot["events"])
    order = list(range(len(snapshot["events"])))
    rng.shuffle(order)

    def clean_events():
        """Events of dataset participants that are alone in their stage."""
        for index in order:
            event = snapshot["events"][index]
            pid = person_of.get(event["trackedEntity"], "")
            if pid in source.participants and counts[event["programStage"] + "\x1f" + pid] == 1:
                yield index, event, pid

    def slots(wanted_class, accept=lambda row, pid, text: True):
        for index, event, pid in clean_events():
            for row in fields:
                if row["stage_uid"] != event["programStage"]:
                    continue
                text = event["dataValues"].get(row["uid"])
                item = expected[row["uid"]].get(pid, EMPTY)
                if classify(text, item, row["value_type"])[0] == wanted_class and accept(row, pid, text):
                    yield index, event, pid, row, text

    def run(name, mutate):
        trial = copy.deepcopy(snapshot)
        wanted = mutate(trial)
        if wanted is None:
            return {"fault": name, "planted": False, "detected": False}
        _, found = compare(trial, source, fields, attributes, expected, options)
        new = {finding_key(f) for f in found} - base_keys
        return {"fault": name, "planted": True, "detected": all(key in new for key in wanted),
                "new findings": len(new)}

    def swap(trial):
        seen = {}
        for index, event, pid, row, text in slots("matched"):
            if row["value_type"] not in NUMERIC_TYPES:
                continue
            for other_index, other_event, other_pid, other_text in seen.get(row["uid"], []):
                mine, theirs = expected[row["uid"]][pid], expected[row["uid"]][other_pid]
                if (not same_value(other_text, mine.values[0], row["value_type"])[0]
                        and not same_value(text, theirs.values[0], row["value_type"])[0]):
                    trial["events"][index]["dataValues"][row["uid"]] = other_text
                    trial["events"][other_index]["dataValues"][row["uid"]] = text
                    return [("slot:mismatched", pid, row["uid"], event["event"]),
                            ("slot:mismatched", other_pid, row["uid"], other_event["event"])]
            seen.setdefault(row["uid"], []).append((index, event, pid, text))
            if len(seen[row["uid"]]) > 50:
                seen[row["uid"]].pop(0)

    def shift_decimal(trial):
        for index, event, pid, row, text in slots(
                "matched", lambda row, pid, text: row["value_type"] in NUMERIC_TYPES
                and to_decimal(text) not in (None, Decimal(0))):
            trial["events"][index]["dataValues"][row["uid"]] = str(to_decimal(text) * 10)
            return [("slot:mismatched", pid, row["uid"], event["event"])]

    def flip_boolean(trial):
        for index, event, pid, row, text in slots(
                "matched", lambda row, pid, text: row["value_type"] == "BOOLEAN"):
            trial["events"][index]["dataValues"][row["uid"]] = "false" if text == "true" else "true"
            return [("slot:mismatched", pid, row["uid"], event["event"])]

    def delete_value(trial):
        for index, event, pid, row, text in slots("matched"):
            del trial["events"][index]["dataValues"][row["uid"]]
            return [("slot:missing", pid, row["uid"], event["event"])]

    def leave_sentinel(trial):
        for index, event, pid, row, text in slots(
                "empty_by_rule", lambda row, pid, text: row["rule"] in ("sentinel", "boolean")
                and "777" in expected[row["uid"]].get(pid, EMPTY).dropped):
            trial["events"][index]["dataValues"][row["uid"]] = "777"
            return [("slot:unexpected", pid, row["uid"], event["event"])]

    def leave_code(code):
        """A non-response code of the field's own list stored as if it were an answer."""
        def mutate(trial):
            for index, event, pid, row, text in slots(
                    "empty_by_rule", lambda row, pid, text: row["rule"] == "copy"
                    and Decimal(code) in row["codes"]
                    and any(to_decimal(c) == Decimal(code) for c in expected[row["uid"]].get(pid, EMPTY).codes)):
                trial["events"][index]["dataValues"][row["uid"]] = code
                return [("slot:unexpected", pid, row["uid"], event["event"])]
        return mutate

    def code_where_it_is_a_value(trial):
        """A number that is a code elsewhere, deleted from a field that keeps it as a value."""
        for index, event, pid, row, text in slots(
                "matched", lambda row, pid, text: not row["codes"] and row["rule"] == "copy"
                and to_decimal(text) in (Decimal(99), Decimal(555), Decimal(777), Decimal(888), Decimal(999))):
            del trial["events"][index]["dataValues"][row["uid"]]
            return [("slot:missing", pid, row["uid"], event["event"])]

    def fallback_date(trial):
        for index, event, pid in clean_events():
            if event["occurredAt"][:10] == rule_date(source, event["programStage"], pid):
                trial["events"][index]["occurredAt"] = FALLBACK_DATE + "T00:00:00.000"
                return [("event:date", pid, "", event["event"])]

    def visit_date_for_row_date(trial):
        """A stage dated by its own rows gets the study visit date instead."""
        for index, event, pid in clean_events():
            visit = source.participants[pid]["study_visit_date"]
            if (getattr(source, "date_rules", {}).get(event["programStage"]) == "earliest_source_row_date"
                    and event["occurredAt"][:10] == rule_date(source, event["programStage"], pid) != visit):
                trial["events"][index]["occurredAt"] = visit + "T00:00:00.000"
                return [("event:date", pid, "", event["event"])]

    def code_for_label(trial):
        """A field that stores labels gets the source code instead."""
        for index, event, pid, row, text in slots("matched", lambda row, pid, text: bool(row.get("map"))):
            trial["events"][index]["dataValues"][row["uid"]] = expected[row["uid"]][pid].raw[0]
            return [("slot:mismatched", pid, row["uid"], event["event"])]

    def other_label(trial):
        """A field that stores labels gets the label of another code."""
        for index, event, pid, row, text in slots("matched", lambda row, pid, text: bool(row.get("map"))):
            trial["events"][index]["dataValues"][row["uid"]] = next(
                label for label in row["map"].values() if label != text)
            return [("slot:mismatched", pid, row["uid"], event["event"])]

    def move_site(trial):
        for index, event, pid in clean_events():
            site = SITE_ORG_UNITS.get(source.participants[pid]["clinical_site"])
            if event["orgUnit"] == site:
                trial["events"][index]["orgUnit"] = next(u for u in SITE_ORG_UNITS.values() if u != site)
                return [("event:organisation unit", pid, "", event["event"])]

    def duplicate_event(trial):
        for index, event, pid in clean_events():
            twin = copy.deepcopy(event)
            twin["event"] = dhis2.generate_uid("planted-duplicate", event["event"])
            trial["events"].append(twin)
            return [("event:duplicate", pid, "", event["event"]),
                    ("event:duplicate", pid, "", twin["event"])]

    def wrong_field(trial):
        for index, event, pid, row, text in slots("matched"):
            for other in fields:
                if (other["stage_uid"] == row["stage_uid"] and other["uid"] != row["uid"]
                        and other["value_type"] == row["value_type"]
                        and event["dataValues"].get(other["uid"]) in (None, "")
                        and not expected[other["uid"]].get(pid, EMPTY).values):
                    values = trial["events"][index]["dataValues"]
                    values[other["uid"]] = values.pop(row["uid"])
                    return [("slot:missing", pid, row["uid"], event["event"]),
                            ("slot:unexpected", pid, other["uid"], event["event"])]

    def change_attribute(trial):
        positions = list(range(len(snapshot["tracked_entities"])))
        rng.shuffle(positions)
        for position in positions:
            entity = snapshot["tracked_entities"][position]
            pid = person_of[entity["trackedEntity"]]
            if pid not in source.participants:
                continue
            for row in attributes:
                text = entity["attributes"].get(row["uid"])
                item = expected[row["uid"]].get(pid, EMPTY)
                if row["value_type"] in NUMERIC_TYPES and classify(text, item, row["value_type"])[0] == "matched":
                    trial["tracked_entities"][position]["attributes"][row["uid"]] = str(to_decimal(text) + 1)
                    return [("attribute:mismatched", pid, row["uid"], entity["trackedEntity"])]

    assert row_of  # the specification is not empty
    return [
        run("two participants' values swapped", swap),
        run("a decimal shifted", shift_decimal),
        run("a boolean flipped", flip_boolean),
        run("a value deleted", delete_value),
        run("a sentinel 777 left in", leave_sentinel),
        run("an event dated with the fallback date", fallback_date),
        run("an event moved to another site", move_site),
        run("a duplicated event", duplicate_event),
        run("a value in the wrong field", wrong_field),
        run("an attribute changed", change_attribute),
        run("a labelled field holding the code", code_for_label),
        run("a labelled field holding another label", other_label),
        run("a stage dated by its source rows given the study visit date", visit_date_for_row_date),
        run("a non-response code 999 left in", leave_code("999")),
        run("a non-response code 99 left in", leave_code("99")),
        run("a value equal to a code deleted where the field has no such code", code_where_it_is_a_value),
    ]


# ---------------------------------------------------------------- second route

def second_route(snapshot, fields, per_field):
    """Recompute the vitals and laboratory stages in SQL and compare class counts.

    DuckDB parses measurement.csv itself and the grouping, the tolerance and
    the classification are written again in SQL, so this shares no code with
    the reader and the comparison above. Only the snapshot and the list of
    field names are common to both.
    """
    try:
        import duckdb
    except ImportError:
        return {"run": False, "reason": "duckdb is not installed (pip install duckdb)"}
    rows = [r for r in fields if r["stage_uid"] in SECOND_ROUTE_STAGES]
    if any(r["rule"] != "copy" or r["value_type"] != "NUMBER" or r["codes"] for r in rows):
        return {"run": False, "reason": "a vitals or laboratory field is not a plain number"}
    person_of = {e["trackedEntity"]: (e["attributes"].get(M.PERSON_ID_ATTR_UID) or "").strip()
                 for e in snapshot["tracked_entities"]}
    wanted = {r["uid"] for r in rows}
    events, values = [], []
    for event in snapshot["events"]:
        if event["programStage"] in SECOND_ROUTE_STAGES:
            events.append((event["programStage"], person_of.get(event["trackedEntity"], ""), event["event"]))
            values += [(event["event"], uid, value.strip()) for uid, value in event["dataValues"].items()
                       if uid in wanted and value is not None and value.strip() != ""]
    con = duckdb.connect()
    con.execute("CREATE TABLE f (uid VARCHAR, stage VARCHAR, code VARCHAR)")
    con.executemany("INSERT INTO f VALUES (?, ?, ?)",
                    [(r["uid"], r["stage_uid"], r["source_variable"]) for r in rows])
    con.register("ev_frame", pd.DataFrame(events, columns=["stage", "pid", "event"]))
    con.register("rv_frame", pd.DataFrame(values, columns=["event", "uid", "value"]))
    con.execute("CREATE TABLE ev AS SELECT * FROM ev_frame")
    con.execute("CREATE TABLE rv AS SELECT * FROM rv_frame")
    con.execute("CREATE TABLE tol (decimals INTEGER, t DECIMAL(28,14))")
    con.executemany("INSERT INTO tol VALUES (?, ?)",
                    [(d, "0." + "0" * d + "5") for d in range(0, 14)])
    con.execute("""
        CREATE TABLE src AS
        SELECT DISTINCT f.uid, trim(m.person_id) AS pid, CAST(trim(m.value_as_number) AS DECIMAL(28,14)) AS val
        FROM read_csv(?, all_varchar = true, header = true) m
        JOIN f ON f.code = trim(split_part(m.measurement_source_value, ',', 1))
        WHERE trim(m.value_as_number) <> ''""", [aireadi.clinical_file("measurement.csv")])
    con.execute("CREATE TABLE one AS SELECT uid, pid, count(*) AS n, min(val) AS val FROM src GROUP BY uid, pid")
    con.execute("""
        CREATE TABLE event_rows AS
        SELECT stage, pid, event FROM ev
        UNION ALL
        SELECT x.stage, x.pid, NULL FROM (SELECT DISTINCT f.stage, one.pid FROM one JOIN f USING (uid)) x
        WHERE NOT EXISTS (SELECT 1 FROM ev WHERE ev.stage = x.stage AND ev.pid = x.pid)""")
    exponent = con.execute("SELECT count(*) FROM rv WHERE regexp_matches(value, '[eE]')").fetchone()[0]
    result = con.execute("""
        WITH slots AS (
            SELECT f.uid, r.value, s.n, s.val,
                   TRY_CAST(r.value AS DECIMAL(28,14)) AS stored,
                   CASE WHEN strpos(r.value, '.') > 0 THEN length(r.value) - strpos(r.value, '.') ELSE 0 END AS decimals
            FROM event_rows e JOIN f ON f.stage = e.stage
            LEFT JOIN rv r ON r.event = e.event AND r.uid = f.uid
            LEFT JOIN one s ON s.uid = f.uid AND s.pid = e.pid)
        SELECT uid, CASE
                 WHEN value IS NULL AND n IS NULL THEN 'empty_expected'
                 WHEN value IS NULL THEN 'missing'
                 WHEN n IS NULL THEN 'unexpected'
                 WHEN n > 1 THEN 'ambiguous'
                 WHEN stored IS NOT NULL AND abs(stored - val) <= coalesce(tol.t, 0) THEN 'matched'
                 ELSE 'mismatched' END AS class, count(*)
        FROM slots LEFT JOIN tol USING (decimals) GROUP BY ALL""").fetchall()
    sql = collections.defaultdict(collections.Counter)
    for uid, slot_class, count in result:
        sql[uid][slot_class] = count
    differing = [uid for uid in wanted
                 if {c: sql[uid].get(c, 0) for c in CLASSES}
                 != {c: per_field.get(uid, {"classes": {}})["classes"].get(c, 0) for c in CLASSES}]
    totals = collections.Counter()
    for uid in wanted:
        totals.update(sql[uid])
    return {"run": True, "engine": f"DuckDB {duckdb.__version__}", "fields": len(wanted),
            "slots": sum(totals.values()), "classes": {c: totals.get(c, 0) for c in CLASSES},
            "stored values written with an exponent": exponent,
            "fields with different class counts": len(differing), "identical": not differing}


# ---------------------------------------------------------------- metadata checks

def live_metadata(session):
    return dhis2.get_json(session, f"programs/{M.PROGRAM_UID}", {
        "fields": "id,name,organisationUnits[id,name],"
                  "programTrackedEntityAttributes[trackedEntityAttribute[id,name,valueType,"
                  "optionSet[id,options[code]]]],"
                  "programStages[id,name,repeatable,programStageDataElements[dataElement[id,name,"
                  "valueType,optionSet[id,options[code]]]]]"})


def metadata_differences(live):
    """Every difference between the live program and the committed export."""
    with open(COMMITTED_METADATA) as fh:
        committed = json.load(fh)
    elements = {d["id"]: d for d in committed["dataElements"]}
    differences = []
    live_stages = {s["id"]: s for s in live["programStages"]}
    kept_stages = {s["id"]: s for s in committed["programStages"]}
    for uid in sorted(set(live_stages) ^ set(kept_stages)):
        differences.append(f"stage {uid} is in only one of the two")
    for uid in sorted(set(live_stages) & set(kept_stages)):
        a, b = live_stages[uid], kept_stages[uid]
        if a["name"] != b["name"]:
            differences.append(f"stage {uid}: name differs")
        if bool(a.get("repeatable")) != bool(b.get("repeatable")):
            differences.append(f"stage {a['name']}: repeatable differs")
        live_fields = {x["dataElement"]["id"]: x["dataElement"] for x in a["programStageDataElements"]}
        kept_fields = {x["dataElement"]["id"] for x in b["programStageDataElements"]}
        for field in sorted(set(live_fields) ^ kept_fields):
            differences.append(f"stage {a['name']}: field {field} is in only one of the two")
        for field, element in live_fields.items():
            kept = elements.get(field)
            if kept and (element["name"], element["valueType"], (element.get("optionSet") or {}).get("id")) != (
                    kept["name"], kept["valueType"], (kept.get("optionSet") or {}).get("id")):
                differences.append(f"data element {field}: name, value type or option set differs")
    live_attributes = {x["trackedEntityAttribute"]["id"]: x["trackedEntityAttribute"]
                       for x in live["programTrackedEntityAttributes"]}
    kept_attributes = {a["id"]: a for a in committed["trackedEntityAttributes"]}
    for uid in sorted(set(live_attributes) ^ set(kept_attributes)):
        differences.append(f"attribute {uid} is in only one of the two")
    for uid in sorted(set(live_attributes) & set(kept_attributes)):
        if (live_attributes[uid]["name"], live_attributes[uid]["valueType"]) != (
                kept_attributes[uid]["name"], kept_attributes[uid]["valueType"]):
            differences.append(f"attribute {uid}: name or value type differs")
    live_units = {u["id"]: u.get("name") for u in live.get("organisationUnits", [])}
    kept_units = {u["id"] for u in committed["programs"][0].get("organisationUnits", [])}
    for uid in sorted(set(live_units) - kept_units):
        differences.append(f"organisation unit {uid} ({live_units[uid]}) is assigned to the live program only")
    for uid in sorted(kept_units - set(live_units)):
        differences.append(f"organisation unit {uid} is assigned in the committed export only")
    return differences


def check_specification(fields, attributes, live, source):
    """The frozen specification must describe the live program and the release."""
    problems = []
    live_fields = {}
    options = {}
    for stage in live["programStages"]:
        if stage["id"] in STAGE_NAME:
            for item in stage["programStageDataElements"]:
                element = item["dataElement"]
                live_fields[(stage["id"], element["id"])] = element
                if element.get("optionSet"):
                    options[element["id"]] = {o["code"] for o in element["optionSet"].get("options", [])}
    spec_fields = {(r["stage_uid"], r["uid"]): r for r in fields}
    for key in sorted(set(live_fields) ^ set(spec_fields)):
        problems.append(f"field {key[1]} of stage {key[0]} is in only one of live program and specification")
    for key in set(live_fields) & set(spec_fields):
        if live_fields[key]["valueType"] != spec_fields[key]["value_type"]:
            problems.append(f"field {key[1]}: value type differs from the specification")
    live_attributes = {x["trackedEntityAttribute"]["id"]: x["trackedEntityAttribute"]
                       for x in live["programTrackedEntityAttributes"]}
    for attribute in live_attributes.values():
        if attribute.get("optionSet"):
            options[attribute["id"]] = {o["code"] for o in attribute["optionSet"].get("options", [])}
    spec_attributes = {r["uid"]: r for r in attributes}
    for uid in sorted(set(live_attributes) ^ set(spec_attributes)):
        problems.append(f"attribute {uid} is in only one of live program and specification")
    for uid in set(live_attributes) & set(spec_attributes):
        if live_attributes[uid]["valueType"] != spec_attributes[uid]["value_type"]:
            problems.append(f"attribute {uid}: value type differs from the specification")
    for stage_uid, name, count, _ in CORE_STAGES:
        found = sum(1 for key in live_fields if key[0] == stage_uid)
        if found != count:
            problems.append(f"stage {name}: {found} fields live, {count} expected")
    for row in fields + attributes:
        if "NOT RESOLVED" in " ".join(row[column] or "" for column in SPEC_COLUMNS if column in row):
            problems.append(f"{row['name']}: NOT RESOLVED in the specification")
        source_file = row["source_file"]
        if "measurement.csv" in source_file or "observation.csv" in source_file:
            tables = source.table_of.get(row["source_variable"], set())
            if not tables:
                problems.append(f"{row['name']}: variable {row['source_variable']} is not in the release")
            elif not any(f"{t}.csv" in source_file for t in tables):
                problems.append(f"{row['name']}: variable found in another table than the specification names")
            if len(tables) > 1:
                problems.append(f"{row['name']}: variable occurs in both clinical tables")
    return problems, options


def history_search():
    """Which commits ever touched the names of fields that have no loader here."""
    found = {}
    for term in HISTORY_TERMS:
        result = subprocess.run(["git", "-C", REPO, "log", "--all", "--format=", "--name-only", f"-S{term}"],
                                capture_output=True, text=True, timeout=900)
        found[term] = sorted({line for line in result.stdout.splitlines() if line.strip()})
    commits = subprocess.run(["git", "-C", REPO, "rev-list", "--all", "--count"],
                             capture_output=True, text=True).stdout.strip()
    files = sorted({name for names in found.values() for name in names})
    return {"terms": HISTORY_TERMS, "commits searched": int(commits or 0), "files that mention a term": files,
            "loader found": any(name.endswith((".py", ".ipynb")) and not name.startswith("metadata/")
                                and "verification" not in name and "build_uid_lookup" not in name
                                for name in files)}


# ---------------------------------------------------------------- report

def reconcile(counts, fields, snapshot, source):
    """Populated registry values, grouped so the earlier figure can be explained."""
    per_field = counts["per_field"]
    stored = lambda uid: sum(per_field.get(uid, {"classes": {}})["classes"].get(c, 0)  # noqa: E731
                             for c in ("matched", "unexpected", "mismatched", "ambiguous"))
    curated = [r for r in fields if r["stage_uid"] in ("pPnmbpD0ezN", "Z7Gdp0CXP9K")
               or (r["stage_uid"] == "mSxyjQ312Wn" and r["name"] != r["source_variable"])]
    in_dataset = {e["trackedEntity"] for e in snapshot["tracked_entities"]
                  if (e["attributes"].get(M.PERSON_ID_ATTR_UID) or "").strip() in source.participants}
    attribute_values = collections.Counter()
    for entity in snapshot["tracked_entities"]:
        if entity["trackedEntity"] in in_dataset:
            for uid, value in entity["attributes"].items():
                if value not in (None, ""):
                    attribute_values[uid] += 1
    all_fields = sum(stored(r["uid"]) for r in fields)
    curated_fields = sum(stored(r["uid"]) for r in curated)
    attributes_all = sum(attribute_values.values())
    attributes_without_id = attributes_all - attribute_values.get(M.PERSON_ID_ATTR_UID, 0)
    sums = {
        "populated values in the six stages (325 fields)": all_fields,
        f"populated values in the {len(curated)} fields with a curated name (vitals, CGM summary, survey)": curated_fields,
        "populated attribute values (10 attributes)": attributes_all,
        "populated attribute values without the person identifier": attributes_without_id,
        "curated fields plus all attributes": curated_fields + attributes_all,
        "curated fields plus nine attribute cells for every participant, empty cells included":
            curated_fields + 9 * len(source.participants),
        "curated fields plus attributes without the person identifier": curated_fields + attributes_without_id,
        "all stage fields plus all attributes": all_fields + attributes_all,
    }
    return {"earlier figure": PRIOR_REPORTED_VALUES, "sums": sums,
            "sums equal to the earlier figure": [k for k, v in sums.items() if v == PRIOR_REPORTED_VALUES]}


def field_rows(counts, fields, attributes):
    rows = []
    for row in attributes + fields:
        stats = counts["per_field"].get(row["uid"])
        classes = stats["classes"] if stats else {}
        detail = stats["detail"] if stats else {}
        largest = stats["largest"] if stats else None
        rows.append({
            "stage": row["stage"] or "(attribute)", "field": row["name"], "uid": row["uid"],
            "value_type": row["value_type"], "source_variable": row["source_variable"], "rule": row["rule"],
            "slots": sum(classes.get(c, 0) for c in CLASSES),
            **{c: classes.get(c, 0) for c in CLASSES},
            "missing_no_event": detail.get("missing, no event", 0),
            "ambiguous_equal_to_no_source_value": detail.get("ambiguous, equal to no source value", 0),
            "largest_numeric_difference": "" if largest is None else format(largest.normalize(), "f"),
        })
    return rows


def summarise(counts, findings):
    say("\nPARTICIPANTS")
    for key, value in counts["participants"].items():
        say(f"  {key:<62} {value:>9,}")
    say("\nENROLLMENTS")
    for key, value in counts["enrollments"].items():
        say(f"  {key:<62} {format(value, ',') if isinstance(value, int) else value}")
    a = counts["attributes"]
    say(f"\nATTRIBUTES  denominator: 10 attributes x {a['slots'] // 10:,} participants = {a['slots']:,} slots")
    say("  " + "   ".join(f"{c} {a['classes'][c]:,}" for c in CLASSES))
    say("\nSTAGE FIELDS  denominator per stage: fields x event rows (existing events, "
        "plus one row for each expected event that is missing)")
    head = f"  {'stage':<46}{'slots':>9}" + "".join(f"{c[:10]:>11}" for c in CLASSES)
    say(head)
    for stage in counts["stages"].values():
        say(f"  {stage['name'][:45]:<46}{stage['slots']:>9,}"
            + "".join(f"{stage['classes'][c]:>11,}" for c in CLASSES))
    o = counts["overall"]
    say(f"  {'all six stages':<46}{o['slots']:>9,}" + "".join(f"{o['classes'][c]:>11,}" for c in CLASSES))
    say("\nEVENTS")
    for stage in counts["stages"].values():
        say(f"  {stage['name']}   date rule: {stage['date rule']}")
        for key, value in stage["events"].items():
            say(f"    {key:<60} {value:>9,}")
        say(f"    status {stage['status']}   organisation unit {stage['organisation unit']}")
    say(f"\nEMPTY BY RULE  {counts['empty by rule']}")
    say("OPEN DEFECTS")
    for defect in counts["open_defects"]:
        say("  " + "   ".join(f"{k}: {v}" for k, v in defect.items() if k != "by field"))
        for name, tally in defect.get("by field", {}).items():
            say(f"    {name:<12} {tally}")
    say(f"\nTYPES  {counts['types']}")
    say(f"AMBIGUOUS SLOTS, rules that reproduce the stored value  {counts['ambiguous']}")
    say("DUPLICATED ITEMS")
    for variable, tally in counts["duplicated items"].items():
        say(f"  {variable:<12} {tally}")
    kinds = collections.Counter(f["kind"] for f in findings)
    say("\nFINDINGS BY KIND (participant-level detail is in the gitignored detail file)")
    for kind, count in sorted(kinds.items()):
        say(f"  {kind:<52} {count:>9,}")
    if not kinds:
        say("  none")


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--build-spec", metavar="AI_READI_DOCS",
                        help="write core_stage_specification.csv from the mapping rules and stop")
    parser.add_argument("--self-test", action="store_true",
                        help="no server: compare a stand-in registry built from the source, then plant faults")
    parser.add_argument("--allow-write-account", action="store_true",
                        help="run although no auditor account is configured (still GET only)")
    parser.add_argument("--history", action="store_true",
                        help="search the git history for a loader of the fields (slow)")
    parser.add_argument("--skip-planted-faults", action="store_true")
    parser.add_argument("--skip-second-route", action="store_true")
    parser.add_argument("--date", default=dt.date.today().isoformat(), help="date used in the result file names")
    parser.add_argument("--label", default="", help="suffix for the result file names, to keep an earlier run")
    parser.add_argument("--spec", default=SPEC_FILE, help="specification file (default: the frozen one)")
    args = parser.parse_args()

    if args.build_spec:
        return build_specification(args.build_spec)

    fields, attributes, date_rules = load_specification(args.spec)
    release, release_file = dataset_release()
    say(f"Dataset release: {release}")
    if release != EXPECTED_RELEASE:
        sys.exit(f"STOP: the dataset under AIREADI_ROOT is release {release}, not {EXPECTED_RELEASE}.")

    say("Reading the source files ...")
    source = Source(fields, attributes)
    source.row_dates = source.stage_dates(fields)
    source.date_rules = date_rules
    hashes = {name: sha256_of(path) for name, path in sorted(source.files.items())}
    hashes["metadata/dataset_description.json"] = sha256_of(release_file)
    expected = build_expected(source, fields + attributes, list(source.participants))

    log = collections.Counter()
    account, version, differences, history = {}, None, [], None
    if args.self_test:
        say("SELF-TEST: no request is made. The registry is a stand-in built from the source.")
        snapshot = stand_in_snapshot(source, fields, attributes, expected)
        options = {}
        problems = [f"{r['name']}: variable {r['source_variable']} is not in the release"
                    for r in fields + attributes
                    if ("measurement.csv" in r["source_file"] or "observation.csv" in r["source_file"])
                    and not source.table_of.get(r["source_variable"])]
        problems += rule_problems(fields, attributes, date_rules)
    else:
        dhis2.base_url()  # loads .env
        auditor = bool(os.environ.get("DHIS2_AUDITOR_USER") and os.environ.get("DHIS2_AUDITOR_PASS"))
        if not auditor and not args.allow_write_account:
            sys.exit("STOP: DHIS2_AUDITOR_USER and DHIS2_AUDITOR_PASS are not set, so the read-only "
                     "session would use the write account.\n  Set them in .env, or pass "
                     "--allow-write-account to run with the write account (GET only).")
        session = guard_get_only(dhis2.get_session(read_only=True), log)
        me = dhis2.get_json(session, "me", {"fields": "authorities"})
        info = dhis2.get_json(session, "system/info")
        version = {"version": info.get("version"), "revision": info.get("revision")}
        account = {"auditor account": auditor,
                   "authorities": len(me.get("authorities", [])),
                   "holds the ALL authority": "ALL" in me.get("authorities", []),
                   "note": "write authority is reported, not tested; every request of this run is a GET"}
        say(f"DHIS2 {version['version']}   auditor account: {auditor}   "
            f"ALL authority: {account['holds the ALL authority']}")
        live = live_metadata(session)
        differences = metadata_differences(live)
        problems, options = check_specification(fields, attributes, live, source)
        problems += rule_problems(fields, attributes, date_rules)
        say(f"Live metadata against the committed export: {len(differences)} difference(s)")
        for line in differences:
            say(f"  {line}")
        if args.history:
            say("Searching the git history ...")
            history = history_search()
        say("Reading the registry ...")
        snapshot = fetch_snapshot(session)
        say(f"  fetched {len(snapshot['tracked_entities']):>6,} tracked entities "
            f"(organisation unit mode: {snapshot['org_unit_mode']})")

    say(f"Specification: {len(fields)} fields, {len(attributes)} attributes, {len(problems)} problem(s)")
    for line in problems:
        say(f"  {line}")
    if problems:
        sys.exit("STOP: the specification does not describe the live program and the release.")

    counts, findings = compare(snapshot, source, fields, attributes, expected, options)
    summarise(counts, findings)

    faults = None
    if not args.skip_planted_faults:
        say("\nPLANTED FAULTS, each on a copy of the snapshot in memory")
        faults = planted_faults(snapshot, source, fields, attributes, expected, options, findings)
        for fault in faults:
            state = "DETECTED" if fault["detected"] else "MISSED" if fault["planted"] else "NOT PLANTED"
            say(f"  {state:<12} {fault['fault']}")
    route = None
    if not args.skip_second_route:
        route = second_route(snapshot, fields, counts["per_field"])
        say(f"\nSECOND ROUTE  {route}")

    wrong = discrepancies(findings)
    reconciliation = reconcile(counts, fields, snapshot, source)
    say("\nRECONCILIATION WITH THE EARLIER FIGURE")
    for key, value in reconciliation["sums"].items():
        say(f"  {key:<78} {value:>9,}")
    say(f"  earlier figure {PRIOR_REPORTED_VALUES:,}; equal sums: {reconciliation['sums equal to the earlier figure']}")

    slots_reconcile = all(sum(s["classes"].values()) == s["slots"] for s in counts["stages"].values()) and (
        sum(counts["attributes"]["classes"].values()) == counts["attributes"]["slots"])
    acceptance = {
        "every slot classified and totals reconcile": slots_reconcile,
        "planted faults all detected": None if faults is None else all(f["detected"] for f in faults),
        "second route identical": None if route is None else bool(route.get("identical")),
        "requests by method": dict(log),
        "only GET requests": set(log) <= {"GET"},
        "discrepancies": len(wrong),
    }
    say(f"\nACCEPTANCE  {acceptance}")

    if args.self_test:
        ok = (not wrong and slots_reconcile and (faults is None or all(f["detected"] for f in faults))
              and (route is None or route.get("identical")))
        say("SELF-TEST " + ("PASSED" if ok else "FAILED"))
        return 0 if ok else 1

    per_field = counts.pop("per_field")
    by_stage = collections.defaultdict(collections.Counter)
    for row in attributes + fields:
        stats = per_field.get(row["uid"])
        if stats:
            by_stage[row["stage"] or "(attributes)"].update(stats["notes"])
            by_stage[row["stage"] or "(attributes)"].update(
                {f"ambiguous: reproduced by {k}": v for k, v in stats["rules"].items()})
    say("\nCAUSES, by stage")
    for stage, notes in by_stage.items():
        for reason, count in sorted(notes.items()):
            say(f"  {stage[:34]:<35} {reason:<62} {count:>7,}")
    diagnostics = {}
    for row in attributes + fields:
        stats = per_field.get(row["uid"])
        if stats and (stats["notes"] or stats["rules"] or stats["detail"]):
            diagnostics[f"{row['stage'] or '(attribute)'} / {row['name']}"] = {
                **dict(stats["detail"]), **dict(stats["notes"]),
                **{f"ambiguous, reproduced by {k}": v for k, v in stats["rules"].items()}}
    counts["per_field"] = per_field
    rows = field_rows(counts, fields, attributes)
    del counts["per_field"]

    os.makedirs(RESULTS_DIR, exist_ok=True)
    result = {
        "run_date": args.date,
        "written_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "script": os.path.basename(__file__),
        "instance": dhis2.base_url(), "program": M.PROGRAM_UID, "dhis2": version, "account": account,
        "dataset": {"release": release, "sha256": hashes},
        "specification": {"file": os.path.basename(args.spec), "sha256": sha256_of(args.spec),
                          "fields": len(fields), "attributes": len(attributes), "not resolved": 0,
                          "rules": dict(collections.Counter(r["rule"] for r in fields + attributes)),
                          "date rules": {STAGE_NAME.get(k, k): v for k, v in date_rules.items()},
                          "fields with a value map": {r["name"]: len(r["map"]) for r in fields + attributes
                                                      if r["map"]},
                          "non-response rule": {
                              "codes": list(NON_RESPONSE_CODES),
                              "fields with at least one code": sum(1 for r in fields + attributes if r["codes"]),
                              "fields by code": {code: sum(1 for r in fields + attributes
                                                           if Decimal(code) in r["codes"])
                                                 for code in NON_RESPONSE_CODES}}},
        "metadata_differences_from_committed_export": differences,
        "history_search": history,
        "source_rows_without_a_value": sum(source.rows_without_value.values()),
        "organisation_unit_mode": snapshot["org_unit_mode"],
        **counts,
        "causes_by_stage": {stage: dict(sorted(notes.items())) for stage, notes in by_stage.items()},
        "field_diagnostics": diagnostics,
        "findings_by_kind": dict(sorted(collections.Counter(f["kind"] for f in findings).items())),
        "planted_faults": faults, "second_route": route,
        "reconciliation": reconciliation, "acceptance": acceptance,
    }
    suffix = args.date + (f"_{args.label}" if args.label else "")
    path = os.path.join(RESULTS_DIR, f"core_stage_verification_{suffix}.json")
    with open(path, "w") as fh:
        json.dump(result, fh, indent=1)
    say(f"\nWrote {path}")
    path = os.path.join(RESULTS_DIR, f"core_stage_fields_{suffix}.csv")
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    say(f"Wrote {path}")
    with open(DETAIL_FILE, "w") as fh:
        json.dump({"run_date": args.date, "findings": findings}, fh, indent=0)
    say(f"Wrote {DETAIL_FILE} (gitignored, participant-level)")
    return 1 if wrong or not slots_reconcile else 0


if __name__ == "__main__":
    sys.exit(main())
