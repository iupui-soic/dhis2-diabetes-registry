#!/usr/bin/env python3
"""Build the mapping dictionary: every stage field of the registry mapped to its AI-READI source.

Inputs: metadata/diabetes_registry_program.json (this repository) and the
AI-READI documentation repository (github.com/ai-readi/ai-readi-docs), whose
release 3.0.0 mapping table gives the REDCap code, wording and OMOP concept.
USAGE: python3 build_mapping_dictionary.py <repo> <ai-readi-docs> <out.xlsx> [heading] [subtitle]
The two optional arguments replace the first two lines of the first sheet.
"""
import collections, json, re, sys
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

repo, docs, out = sys.argv[1:4]
HEADING = sys.argv[4] if len(sys.argv) > 4 else "Mapping dictionary"
SUBTITLE = sys.argv[5] if len(sys.argv) > 5 else "Type 2 diabetes registry on DHIS2, loaded from AI-READI release 3.0.0"
V = docs + "/versioned_docs/version-3.0.0/"
P = json.load(open(repo + "/metadata/diabetes_registry_program.json"))
DE = {d["id"]: d for d in P["dataElements"]}
OS = {o["id"]: o for o in P["optionSets"]}; OP = {o["id"]: o for o in P["options"]}
maps = collections.defaultdict(list)
bycode = {}
for r in json.load(open(V + "static/json/mappings.json")):
    if r["temp_Question_or_Answer"] != "Answer" and r["SRC_CODE"].strip():
        maps[r["SRC_CODE"].strip().lower()].append(r)
        if r["TARGET_VOCABULARY_ID"] == "LOINC": bycode[r["SRC_CODE"].strip()] = r
moca = {}
for line in open(V + "dataset/clinical-data/cognition-MoCA/cognition-MoCA.mdx"):
    c = [x.strip() for x in line.split("|")]
    if len(c) == 5 and re.fullmatch(r"\d{5,}", c[3]): moca[c[2].lower()] = (c[1], c[3])
moca.update({"moca_total_score": ("Total score", "37174522"), "digitspan": ("Digit span performance", "4153980"),
             "clock_visuospatial_executive": ("Clock (3 points)", "21492218"),
             "years_of_education": ("Years of education reported", "42528764"),
             "moca_total_score_time": ("Time to complete survey", "1988422")})
LOINC = dict(nt_probnp="33762-6", troponin_t="67151-1", c_peptide="1986-9", insulin="20448-7", crp_hs="30522-7",
    total_cholesterol="2093-3", triglycerides="2571-8", hdl_cholesterol="2085-9", ldl_cholesterol="13457-7", glucose="2345-7",
    bun="3094-0", creatinine="2160-0", sodium="2951-2", potassium="2823-3", chloride="2075-0", carbon_dioxide_total="2028-9",
    calcium="17861-6", protein_total="2885-2", albumin="1751-7", globulin_total="2336-6", bilirubin_total="1975-2",
    alkaline_phosphatase="6768-6", ast_got="1920-8", alt_got="1742-6", hba1c="4548-4", urine_creatinine="2161-8", urine_albumin="1754-1")
NAMED = {"Systolic Blood Pressure": "bp1_sysbp_vsorres", "Diastolic Blood Pressure": "bp1_diabp_vsorres", "Heart Rate": "pulse_vsorres",
    "Height (cm)": "height_vsorres", "Weight (kg)": "weight_vsorres", "BMI": "bmi_vsorres", "Waist Circumference (cm)": "waist_vsorres",
    "Hip Circumference (cm)": "hip_vsorres", "Waist-to-Hip Ratio": "whr_vsorres", "High Blood Pressure History": "mhoccur_hbp",
    "High Cholesterol History": "mhoccur_clsh", "Obesity History": "mhoccur_obs", "Heart Attack History": "mhoccur_mi", "Stroke History": "mhoccur_strk",
    "Circulation Problems": "mhoccur_circ", "Diabetic Retinopathy": "mhoccur_pdr", "Typical Activity Level": "dmlact", "Ever Consumed Alcohol": "sualckncf",
    "Smoked 100+ Cigarettes Lifetime": "susmkncf", "Currently Smokes": "susmkcdur", **{f"Food Security Q{i}": f"pxfi{i}" for i in range(1, 6)}}
CGM_SUM = {"Average Glucose Level (mg/dL)": "average_glucose_level_mg_dl", "Glucose Reading Count": "glucose_level_record_count",
           "Sensor Wear Duration (days)": "glucose_sensor_sampling_duration_days"}
DEV = {"env_n_observations": ("environment/manifest.tsv", "number_of_observations"), "env_sensor_location": ("environment/manifest.tsv", "sensor_location"),
       "env_duration_days": ("environment/manifest.tsv", "sensor_sampling_extent_in_days"), "act_wrist_worn_on": ("wearable_activity_monitor/manifest.tsv", "wrist_worn_on"),
       "act_dominant_hand": ("wearable_activity_monitor/manifest.tsv", "dominant_hand"), "act_duration_days": ("wearable_activity_monitor/manifest.tsv", "sensor_sampling_duration_days")}
mtxt = open(V + "dataset/wearable-activity-monitor/wearable-activity-monitor.mdx").read()
FORM = {"px_racial_ethnic_discrimination_survey": "Racial and ethnic discrimination (PhenX)", "px_sdoh_combined_survey": "Social determinants of health (PhenX)",
    "health_survey": "General health", "px_neighborhood_environment_survey": "Neighborhood environment (PhenX)", "substance_use_survey": "Substance use",
    "cesd10_survey": "Depression (CES-D-10)", "diabetes_survey": "Diabetes self-care", "meds_assessment": "Medications, past 2 weeks", "dietary_survey": "Dietary survey",
    "ophthalmic_survey": "Vision and eye care", "px_food_insecurity_survey": "Food insecurity (PhenX)", "paid5_dm_survey": "Diabetes distress (PAID-5)",
    "screening_survey": "Screening questionnaire", "bcva": "Visual acuity", "physical_assessment": "Physical assessment", "driving_record": "Driving",
    "mesopic_mars": "Contrast sensitivity, mesopic (Mars)", "photopic_mars": "Contrast sensitivity, photopic (Mars)", "lab_results": "Complete blood count",
    "demographics_survey": "Demographics", "device_return": "Device return"}
WEAR = {"Heart Rate": ("heartrate_filepath", "body.heart_rate[].heart_rate.value", "beats/min", "value > 0 (0 is fill)"),
    "Respiratory Rate": ("respiratory_rate_filepath", "body.breathing[].respiratory_rate.value", "breaths/min", "value >= 0 (negatives are markers)"),
    "SpO2": ("oxygen_saturation_filepath", "body.breathing[].oxygen_saturation.value", "%", "finite, value >= 0"),
    "Stress": ("stress_level_filepath", "body.stress[].stress.value", "score 0-100", "value >= 0 (negatives are markers)"),
    "Activity": ("physical_activity_filepath", "body.activity[].base_movement_quantity.value", "steps", "finite"),
    "Calories": ("active_calories_filepath", "body.activity[].calories_value.value where activity_name = kcal_burned", "kcal", "finite"),
    "Sleep": ("sleep_filepath", "body.sleep[].sleep_stage_state, effective_time_frame", "", "exact repeats and reversed segments dropped")}
ENV = dict(PM1="pm1", **{"PM2.5": "pm2.5"}, PM4="pm4", PM10="pm10", Humidity="hum", Temperature="temp", VOC="voc", NOx="nox")
EUNIT = dict(hum="% relative humidity", temp="degrees C", voc="VOC index points", nox="NOx index points")


def stat(name, unit):
    n = name.lower()
    if "hour start" in n or n == "hour start": return "start of the UTC hour (sleep: of the segment)", "YYYY-MM-DD HH:MM UTC"
    if "hour end" in n: return "end of the UTC hour (sleep: of the segment)", "YYYY-MM-DD HH:MM UTC"
    if "timestamps" in n: return "UTC clock times of the flagged readings" + (", first 20 and a count of the rest" if "humidity" in n else ""), "HH:MM:SS list"
    if "status" in n: return "class of the hour from its flagged-reading counts", "option code"
    if "sufficiency" in n: return "0 readings: no valid data; 1-2: limited; 3 or more: sufficient", "option code"
    if "percent" in n: return "share of all readings, High and Low markers included, rounded to 0.1", "%"
    if "count" in n: return ("segments touching the hour" if "steps" in n else "number of readings" + (" " + name[name.find("("):] if "(" in name else "")), "count"
    if "standard deviation" in n: return "population standard deviation; empty below 2 readings", unit
    for k, w in (("mean", "arithmetic mean"), ("minimum", "minimum"), ("maximum", "maximum")):
        if k in n: return w, unit
    if "sum" in n: return ("sum, shared between hours by time overlap" if "steps" in n else "sum") + ", rounded to 0.1", unit
    return "copied", unit


def fields(stage, d):
    """source file, source variable, instrument, source wording, OMOP id, concept, vocabulary, rule, unit"""
    n, s = d["name"], stage.replace("\u2013", "-")
    low = n.lower()
    if s.startswith("ARCHIVED"): return ("none", "", "", "", "", "", "", "not used", "")
    if s.startswith("Wearable"):
        f, path, unit, keep = WEAR[s.split(" - ")[1]]
        if n == "Sleep Stage": r, unit = "copied: awake, light, deep or rem", ""
        elif "Duration" in n: r, unit = "end minus start, rounded to 0.1", "min"
        else: r, unit = stat(n, unit)
        return (f"wearable_activity_monitor, manifest column {f}", path, "Garmin Vivosmart 5", "", "", "", "", f"{r} [{keep}]", unit)
    if s.startswith("CGM - Glucose"):
        r, unit = stat(n, "mg/dL")
        if n.startswith("Device"): r = f"number of {'High' if 'High' in n else 'Low'} markers"
        elif "Timestamps" in n or "Range Count" in n: r += "; markers included"
        return ("wearable_blood_glucose, manifest column glucose_filepath", "body.cgm[].blood_glucose.value", "Dexcom G6", "", "", "", "", r, unit)
    if s.startswith("Environment"):
        c = ENV[s.split(" - ")[1]]; r, unit = stat(n, EUNIT.get(c, "ug/m3"))
        return ("environment, manifest column env_sensor_filepath", f"column {c}", "LeeLab Anura (Sensirion SEN55)", "", "", "", "", f"{r} [finite values only]", unit)
    if s.startswith("Cardiac"):
        key = {"ECG Heart Rate (bpm)": "# Rate", "ECG PR Interval (ms)": "# PR", "ECG QRS Duration (ms)": "# QRSD", "ECG QT Interval (ms)": "# QT", "ECG QTc Interval (ms)": "# QTc",
            "ECG P Axis (deg)": "# P", "ECG QRS Axis (deg)": "# QRS", "ECG T Axis (deg)": "# T", "ECG Participant Position": "# participant_position",
            "ECG Machine Interpretation Status": "# interpretation_comment_1", "ECG Machine Interpretation Summary": "# interpretation_comment_2", "ECG Device": "# device_model",
            "ECG Validation Date": "# validation_date", "ECG Number of Leads": "record line, field 2", "ECG Sampling Frequency (Hz)": "record line, field 3", "ECG Number of Samples": "record line, field 4",
            "ECG Recording Duration (sec)": "record line, fields 4 and 3", "ECG Raw Header File Path": "manifest wfdb_hea_filepath", "ECG Raw Data File Path": "manifest wfdb_dat_filepath",
            "ECG Study Visit Date": "participants.tsv study_visit_date", "ECG Heart Rate Status": "# Rate", "ECG PR Interval Status": "# PR", "ECG QRS Duration Status": "# QRSD"}
        m = re.match(r"ECG Finding (\d)( Detail)?", n)
        k = f"# comment_{m[1]}_{'val' if m[2] else 'key'}" if m else key[n]
        r = ("below 60, 60-100, above 100" if n == "ECG Heart Rate Status" else "below 120, 120-200, above 200" if n == "ECG PR Interval Status" else "widened at 120 or more" if "QRS Duration Status" in n
             else "samples divided by sampling frequency" if "Recording" in n else "date rewritten as YYYY-MM-DD" if "Date" in n else "copied; event match key" if "Header" in n else "copied")
        u = re.search(r"\((\w+)\)", n)
        return ("cardiac_ecg, WFDB .hea header", k, "12-lead ECG", "", "", "", "", r, u[1] if u else "option code" if "Status" in n and "Machine" not in n else "")
    if s.startswith("Diagnosis"):
        k, r = {"Diagnosis Condition Code": ("condition_source_value", "text before the first comma; event match key"), "Diagnosis Condition Label": ("condition_source_value", "text after the first comma"), "Diagnosis Date": ("condition_start_date", "copied")}[n]
        return ("clinical_data/condition_occurrence.csv", k, "OMOP condition", "", "", "condition_concept_id is in the source and is not stored", "", r, "")
    if s.startswith("Retinal"):
        photo = "Photography" in s; f = n.split(" - ", 1)[1]
        k = {"Manufacturer": "manufacturer", "Model": "manufacturers_model_name", "Laterality": "laterality", "Anatomic Region": "anatomic_region", "Image Height": "height", "Image Width": "width",
             "Color Channel Dimension": "color_channel_dimension", "SOP Instance UID": "sop_instance_uid", "Original DICOM File Path": "filepath", "Flow Cube Height": "flow_cube_height", "Flow Cube Width": "flow_cube_width",
             "Flow Cube Number of Frames": "flow_cube_number_of_frames", "Flow Cube SOP Instance UID": "flow_cube_sop_instance_uid", "Flow Cube DICOM File Path": "flow_cube_file_path",
             "Segmentation DICOM File Path": "associated_segmentation_file_path", "Segmentation SOP Instance UID": "associated_segmentation_sop_instance_uid", "Segmentation Type": "associated_segmentation_type",
             "En-face Type / Layer": "associated_enface_{1-4}_ophthalmic_image_type", "En-face SOP Instance UID": "associated_enface_{1-4}_sop_instance_uid"}.get(f, "imaging" if "Imaging Type" in f else "filepath" if photo else "associated_enface_{1-4}_file_path")
        r = "converted to an 800-pixel JPEG file resource" if "Preview" in f else "slot holding the superficial plexus" if "En-face" in f else "copied; event match key" if f in ("SOP Instance UID", "Flow Cube SOP Instance UID") else "copied"
        return (f"retinal_{'photography' if photo else 'octa'}/manifest.tsv", k, "Retinal photography" if photo else "Retinal OCTA", "", "", "", "", r, "pixels" if "Height" in f or "Width" in f else "")
    if s.startswith("CGM Summary"): return ("wearable_blood_glucose/manifest.tsv", CGM_SUM[n], "Dexcom G6", "", "", "", "", "copied", "")
    if s.startswith("Device"): return (*DEV[n], "Device use", "", "", "", "", "copied", "")
    # visit stages from the OMOP clinical tables
    code = NAMED.get(n, n); m = maps.get(code.lower())
    if code.startswith("import_"):
        lab = code[7:]
        r = bycode.get(LOINC.get(lab, ""))
        c = (r["TARGET_CONCEPT_ID"], r["TARGET_CONCEPT_NAME"], "LOINC " + LOINC[lab]) if r else {"buncreatinineratio": ("4112223", "BUN/Creatinine ratio", "SNOMED"), "a_g_ratio": ("4288601", "Albumin/Globulin ratio", "SNOMED")}[lab]
        note = "copied" + ("; AI-READI documentation lists this field as ALT (GPT)" if lab == "alt_got" else "")
        return ("clinical_data/measurement.csv", code, "Clinical laboratory", c[1], *c, note, "as in source")
    if code.lower() in moca:
        w, cid = moca[code.lower()]
        return ("clinical_data/measurement.csv or observation.csv", code, "Cognition (MoCA)", w, cid, w, "OMOP, AI-READI MoCA table", "copied", "s" if code.endswith("_time") else "")
    if m:
        r = m[0]; dom = r["TARGET_DOMAIN_ID"]
        f = "clinical_data/measurement.csv" if dom == "Measurement" else "clinical_data/observation.csv"
        rule = "copied; codes 555, 777 and 888 set to missing" if n in NAMED and "vsorres" not in code else "copied"
        if DE[d["id"]]["valueType"] == "BOOLEAN": rule += "; 1 stored as true, 0 as false"
        if code == "lbscat_a1c": rule += "; despite its name this is hemoglobin in g/dL. HbA1c is import_hba1c"
        return (f, code, FORM.get(r["FORM_NAME"], r["FORM_NAME"]), r["SRC_CD_DESCRIPTION"], r["TARGET_CONCEPT_ID"], r["TARGET_CONCEPT_NAME"], r["TARGET_VOCABULARY_ID"], rule, "")
    return ("clinical_data", code, "", "NOT RESOLVED", "", "", "", "", "")


ORDER = ["Vitals", "Health", "Clinical", "Medic", "Device", "CGM Sum", "Wearable - Heart", "Wearable - Resp", "Wearable - SpO2", "Wearable - Stress", "Wearable - Activity", "Wearable - Cal", "Wearable - Sleep",
         "CGM - G", "Environment - PM1", "Environment - PM2", "Environment - PM4", "Environment - PM10", "Environment - Hum", "Environment - Temp", "Environment - VOC", "Environment - NOx", "Cardiac", "Diagnosis", "Retinal P", "Retinal O", "ARCH"]
norm = lambda s: s["name"].replace("\u2013", "-")
def rank(s):
    n = norm(s); return max((len(o), i) for i, o in enumerate(ORDER) if n.startswith(o))[1]
uses = collections.Counter(x["dataElement"]["id"] for s in P["programStages"] for x in s["programStageDataElements"])
rows = []
for s in sorted(P["programStages"], key=rank):
    for x in sorted(s["programStageDataElements"], key=lambda x: x.get("sortOrder") or 0):
        d = DE[x["dataElement"]["id"]]; f = fields(norm(s), d)
        opts = "; ".join(OP[o["id"]]["code"] for o in OS[d["optionSet"]["id"]]["options"]) if d.get("optionSet") else ""
        rows.append([norm(s), d["name"], d["id"], d["valueType"], opts, uses[d["id"]], *f[:4], *[int(f[4]) if f[4] else None], *f[5:]])
if __name__ == "__main__":
    import datetime
    wb = Workbook(); A = "Arial"
    head = lambda ws, r, n: [setattr(ws.cell(r, c), "font", Font(name=A, size=10, bold=True, color="FFFFFF")) or setattr(ws.cell(r, c), "fill", PatternFill("solid", fgColor="1F3864")) or
                             setattr(ws.cell(r, c), "alignment", Alignment(wrap_text=True, vertical="center")) for c in range(1, n + 1)]
    def sheet(title, header, data, widths):
        ws = wb.create_sheet(title); ws.append(header)
        for r in data: ws.append(r)
        for row in ws.iter_rows(min_row=2):
            for c in row: c.font = Font(name=A, size=9); c.alignment = Alignment(wrap_text=True, vertical="top")
        head(ws, 1, len(header)); ws.freeze_panes = "C2" if title == "Dictionary" else "A2"; ws.auto_filter.ref = ws.dimensions; ws.row_dimensions[1].height = 30
        for i, w in enumerate(widths, 1): ws.column_dimensions[get_column_letter(i)].width = w
        return ws
    ws = wb.active; ws.title = "Read me"
    sheet("Dictionary", ["Program stage", "DHIS2 data element", "Data element UID", "Value type", "Option codes", "Stages using the element", "AI-READI source", "Source variable", "Instrument or device", "Source wording",
          "OMOP concept ID", "OMOP concept name", "Vocabulary", "Transformation", "Unit or format"], rows, [27, 32, 14, 11, 26, 10, 32, 32, 24, 42, 13, 36, 14, 42, 18])
    attr = {"AI-READI Person ID": ("participants.tsv", "person_id", "copied"), "Year of Birth": ("clinical_data/person.csv", "year_of_birth", "copied"), "Marital Status": ("clinical_data/observation.csv", "cl_maristat", "codes 555, 777 and 888 set to missing"),
        "Diabetes Severity Group": ("participants.tsv", "study_group", "copied"), "Type 2 Diabetes Status (self-reported)": ("clinical_data/observation.csv", "mhterm_dm2", "1 stored as true, 0 as false"), "Pre-Diabetes Status": ("clinical_data/observation.csv", "mhterm_predm", "1 stored as true, 0 as false"),
        "Family History - Parent T2D": ("clinical_data/observation.csv", "fh_dm2pt", "1 stored as true, 0 as false"), "Family History - Sibling T2D": ("clinical_data/observation.csv", "fh_dm2sb", "1 stored as true, 0 as false"),
        "Clinical Recruitment Site": ("participants.tsv", "clinical_site", "copied; also sets the organisation unit"), "Recommended ML Train/Val/Test Split": ("participants.tsv", "recommended_split", "copied")}
    sheet("Attributes", ["Tracked entity attribute", "UID", "Value type", "AI-READI source", "Source variable", "Transformation"],
          [[a["name"], a["id"], a["valueType"], *attr[a["name"]]] for a in P["trackedEntityAttributes"]], [40, 15, 12, 32, 24, 42])
    stages = list(dict.fromkeys(r[0] for r in rows))
    ws2 = sheet("Stage totals", ["Program stage", "Fields", "Fields with an OMOP concept"], [[s, f'=COUNTIF(Dictionary!$A$2:$A${len(rows)+1},A{i})', f'=SUMPRODUCT((Dictionary!$A$2:$A${len(rows)+1}=A{i})*(Dictionary!$K$2:$K${len(rows)+1}<>""))'] for i, s in enumerate(stages, 2)], [46, 12, 18])
    n = len(stages) + 2; ws2.append(["Total", f"=SUM(B2:B{n-1})", f"=SUM(C2:C{n-1})"])
    for c in ws2[n]: c.font = Font(name=A, size=10, bold=True)
    ws2.auto_filter.ref = None
    import crosswalk
    sheet("Standards crosswalk", ["Standard", "Item", "Coverage", "Where it is held", "Note"], crosswalk.ROWS, [30, 44, 12, 46, 62])
    for line in [(HEADING, 14), (SUBTITLE, 11), ("", 10),
        ("Dictionary: one row for each of the 520 stage fields. Read it left to right: the DHIS2 field, the AI-READI variable it comes from, the OMOP concept the AI-READI release assigns to that variable, and the rule applied.", 10),
        ("Attributes: the ten person-level values.   Stage totals: fields per stage, counted from the Dictionary sheet.   Standards crosswalk: ICHOM and WHO Global Diabetes Compact items against the registry.", 10),
        ("A data element used by several stages has one row per stage, with the same UID.", 10), ("OMOP concepts and question wording are those of the AI-READI 3.0.0 mapping table (github.com/ai-readi/ai-readi-docs). Concept IDs above 2,000,000,000 are AI-READI's own. Sensor, ECG and image files carry no OMOP concept in that table, so the cell is empty.", 10),
        ("Built by build_mapping_dictionary.py from metadata/diabetes_registry_program.json. No participant data are included.", 10)]:
        ws.append([line[0]]); ws.cell(ws.max_row, 1).font = Font(name=A, size=line[1], bold=line[1] > 10); ws.cell(ws.max_row, 1).alignment = Alignment(wrap_text=True, vertical="top")
    ws.column_dimensions["A"].width = 120; ws.sheet_view.showGridLines = False
    wb.save(out); print(len(rows), sum(r[10] is not None for r in rows), [r for r in rows if "NOT RESOLVED" in str(r)][:5])
