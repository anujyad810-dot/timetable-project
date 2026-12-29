import io
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
import pandas as pd
from django.db import transaction
from openpyxl.styles import Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from .models import (
    Branch,
    BranchSemesterAssignment,
    PolicyVersion,
    Program,
    Room,
    ScheduleSettings,
    ScheduleSlot,
    SchedulingRule,
    Subject,
    Teacher,
    TimetableEntry,
)
from .rule_engine import (
    SHORT_DAY_MAP,
    ensure_default_policy_version,
    parse_days_input,
    parse_time_range_to_slot_indices,
)
from .sync import sync_branch_semester_to_sections

RED_FILL = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")
RED_FONT = Font(color="9C0006", bold=True)
GREEN_FILL = PatternFill(start_color="E8F5E9", end_color="E8F5E9", fill_type="solid")
HEADER_FILL = PatternFill(start_color="0F4C75", end_color="0F4C75", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)

VALID_RULE_TYPES = {c[0] for c in SchedulingRule.RULE_TYPE_CHOICES}


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, float) and pd.isna(val):
        return ""
    txt = str(val).strip()
    if txt.lower() in ("nan", "none", "null"):
        return ""
    return txt


def _clean_bool(val: Any, default: bool = False) -> bool:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    if isinstance(val, bool):
        return val
    txt = str(val).strip().upper()
    if txt in ("TRUE", "1", "YES", "Y"):
        return True
    if txt in ("FALSE", "0", "NO", "N"):
        return False
    return default


def _clean_int(val: Any, default: Optional[int] = None) -> Optional[int]:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return default
    txt = str(val).strip()
    if not txt or txt.upper() in ("NONE", "NULL", "NAN"):
        return default
    return int(float(txt))


def _normalize_room_type(raw_type: str, can_th: Optional[bool], can_lab: Optional[bool]) -> Tuple[str, bool, bool]:
    up = raw_type.upper()
    if up in ("BOTH", "DUAL"):
        return "BOTH", True, True
    if up in ("LAB", "LABORATORY"):
        th = can_th if can_th is not None else False
        lb = can_lab if can_lab is not None else True
        return ("BOTH" if th and lb else "LAB"), th, lb
    if up in ("THEORY", "LECTURE", "CLASSROOM", "HALL"):
        th = can_th if can_th is not None else True
        lb = can_lab if can_lab is not None else False
        return ("BOTH" if th and lb else "THEORY"), th, lb
    raise ValueError(f"Invalid room_type '{raw_type}'. Use LECTURE, CLASSROOM, THEORY, LAB, or BOTH.")


def _df_records(df: pd.DataFrame) -> List[Dict[str, Any]]:
    df = df.copy()
    df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
    df = df.dropna(how="all")
    clean_rows = []
    for rec in df.to_dict(orient="records"):
        clean_rows.append(
            {
                k: ("" if (v is None or (isinstance(v, float) and pd.isna(v))) else v)
                for k, v in rec.items()
            }
        )
    return clean_rows


def _detect_csv_sheet_name(columns: List[str]) -> str:
    cols = {c.strip().lower().replace(" ", "_") for c in columns}
    if "room_code" in cols or "room_name" in cols:
        return "rooms"
    if "rule_type" in cols or "allowed_days" in cols:
        return "constraints"
    if "subject_code" in cols or "weekly_slots" in cols or "weekly_lectures" in cols:
        return "allocations"
    if "teacher_id" in cols or "max_per_day" in cols or "blocked_time_range" in cols:
        return "teachers"
    return "allocations"


def dry_run_import(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """
    Parses an uploaded .xlsx (multi-sheet) or .csv file in memory, performs
    comprehensive dry-run validation without modifying the database, and returns
    a structured preview + parsed payload + error count.
    """
    raw_sheets: Dict[str, List[Dict[str, Any]]] = {}
    fname = (filename or "").lower()

    if fname.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(file_bytes))
        sheet_key = _detect_csv_sheet_name(list(df.columns))
        raw_sheets[sheet_key] = _df_records(df)
    else:
        xl = pd.read_excel(io.BytesIO(file_bytes), sheet_name=None, engine="openpyxl")
        for sname, df in xl.items():
            raw_sheets[sname.strip().lower()] = _df_records(df)

    # Pre-load existing master DB state for cross-reference checks
    db_rooms = {r.room_name.upper(): r for r in Room.objects.all()}
    db_teachers_by_code = {
        t.teacher_code.upper(): t for t in Teacher.objects.all() if t.teacher_code
    }
    db_teachers_by_name = {t.name.upper(): t for t in Teacher.objects.all()}

    # First pass: parse rooms & teachers so allocations/constraints can reference newly uploaded ones
    staged_rooms: Dict[str, Dict[str, Any]] = {}
    staged_teachers: Dict[str, Dict[str, Any]] = {}

    preview_sheets: Dict[str, List[Dict[str, Any]]] = {}
    total_errors = 0
    total_warnings = 0

    # --- 1. ROOMS ---
    rooms_rows = raw_sheets.get("rooms", [])
    rooms_preview = []
    for idx, row in enumerate(rooms_rows, start=2):
        errs = []
        code = _clean_str(row.get("room_code") or row.get("room_name"))
        raw_type = _clean_str(row.get("room_type") or "CLASSROOM")
        can_th_raw = row.get("can_host_theory")
        can_lab_raw = row.get("can_host_lab")
        can_th = _clean_bool(can_th_raw) if _clean_str(can_th_raw) else None
        can_lab = _clean_bool(can_lab_raw) if _clean_str(can_lab_raw) else None
        active = _clean_bool(row.get("active"), default=True)

        try:
            cap = _clean_int(row.get("capacity"), default=60)
            if cap is None or cap <= 0:
                errs.append("Capacity must be a positive integer.")
        except ValueError:
            cap = 60
            errs.append(f"Invalid capacity '{row.get('capacity')}'.")

        if not code:
            errs.append("Missing room_code.")
        try:
            norm_type, eff_th, eff_lab = _normalize_room_type(raw_type, can_th, can_lab)
        except ValueError as exc:
            norm_type, eff_th, eff_lab = "THEORY", True, False
            errs.append(str(exc))

        if not errs:
            staged_rooms[code.upper()] = {
                "room_name": code,
                "room_type": norm_type,
                "can_host_theory": eff_th,
                "can_host_lab": eff_lab,
                "capacity": cap,
                "is_active": active,
            }

        status = "ERROR" if errs else "OK"
        total_errors += 1 if errs else 0
        rooms_preview.append({
            "row_num": idx,
            "raw": row,
            "status": status,
            "message": "; ".join(errs) if errs else "Valid",
        })
    if rooms_rows:
        preview_sheets["rooms"] = rooms_preview

    def _lookup_room(code_str: str) -> Optional[Dict[str, Any]]:
        key = code_str.upper()
        if key in staged_rooms:
            return staged_rooms[key]
        if key in db_rooms:
            r = db_rooms[key]
            return {
                "room_name": r.room_name,
                "room_type": r.room_type,
                "can_host_theory": r.can_host_theory,
                "can_host_lab": r.can_host_lab,
            }
        return None

    # --- 2. TEACHERS (supports master rows & unavailability rows) ---
    teachers_rows = raw_sheets.get("teachers", [])
    teachers_preview = []
    teacher_unavail_rules: List[Dict[str, Any]] = []

    for idx, row in enumerate(teachers_rows, start=2):
        errs = []
        t_code = _clean_str(row.get("teacher_id"))
        t_name = _clean_str(row.get("name") or row.get("teacher_name"))
        dept = _clean_str(row.get("department"))
        blocked_range = _clean_str(row.get("blocked_time_range"))
        unavail_raw = _clean_str(row.get("unavailable_slots"))

        if not t_code and not t_name:
            errs.append("Missing teacher_id and name.")

        try:
            max_day = _clean_int(row.get("max_per_day") or row.get("max_hours_per_day"), default=6)
            if max_day is None or max_day < 1 or max_day > 7:
                errs.append("max_per_day must be between 1 and 7.")
        except ValueError:
            max_day = 6
            errs.append(f"Invalid max_per_day '{row.get('max_per_day')}'.")

        # Support inline blocked_time_range + day (e.g. teacher unavailability sheet/rows)
        if blocked_range:
            session = _clean_str(row.get("session") or "2026-ODD")
            day_str = _clean_str(row.get("day"))
            strength = (_clean_str(row.get("strength")) or "HARD").upper()
            reason = _clean_str(row.get("reason") or "Teacher unavailability")
            try:
                days_parsed = parse_days_input(day_str)
                slots_parsed, _ = parse_time_range_to_slot_indices(blocked_range)
                if not days_parsed or not slots_parsed:
                    errs.append("Teacher unavailability row requires valid day and blocked_time_range.")
                elif strength not in ("HARD", "SOFT"):
                    errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")
                else:
                    teacher_unavail_rules.append({
                        "session": session,
                        "teacher_code": t_code,
                        "teacher_name": t_name,
                        "allowed_days": days_parsed,
                        "time_range": blocked_range,
                        "strength": strength,
                        "notes": reason,
                    })
            except ValueError as exc:
                errs.append(str(exc))

        if not errs:
            key = (t_code or t_name).upper()
            existing = staged_teachers.get(key) or {}
            staged_teachers[key] = {
                "teacher_code": t_code or existing.get("teacher_code", ""),
                "name": t_name or existing.get("name") or t_code,
                "department": dept or existing.get("department", ""),
                "max_hours_per_day": max_day,
                "unavailable_slots_raw": unavail_raw,
            }

        status = "ERROR" if errs else "OK"
        total_errors += 1 if errs else 0
        teachers_preview.append({
            "row_num": idx,
            "raw": row,
            "status": status,
            "message": "; ".join(errs) if errs else "Valid",
        })
    if teachers_rows:
        preview_sheets["teachers"] = teachers_preview

    def _teacher_exists(t_code: str, t_name: str) -> bool:
        if t_code and (t_code.upper() in staged_teachers or t_code.upper() in db_teachers_by_code):
            return True
        if t_name and (t_name.upper() in staged_teachers or t_name.upper() in db_teachers_by_name):
            return True
        return False

    # --- 3. ALLOCATIONS ---
    alloc_rows = raw_sheets.get("allocations", [])
    alloc_preview = []
    parsed_allocations: List[Dict[str, Any]] = []
    seen_alloc_keys = set()

    for idx, row in enumerate(alloc_rows, start=2):
        errs = []
        session = _clean_str(row.get("session") or "2026-ODD")
        branch = _clean_str(row.get("branch")).upper()
        raw_section = _clean_str(row.get("section")).upper()
        subj_code = _clean_str(row.get("subject_code"))
        subj_name = _clean_str(row.get("subject_name"))
        t_code = _clean_str(row.get("teacher_id"))
        t_name = _clean_str(row.get("teacher_name"))
        pref_room = _clean_str(row.get("preferred_room"))
        is_lab = _clean_bool(row.get("is_lab"), default=False)
        paired_sync = _clean_bool(row.get("paired_section_sync"), default=(raw_section == "ALL"))

        try:
            semester = _clean_int(row.get("semester"))
            if semester is None or semester < 1 or semester > 8:
                errs.append("Semester must be between 1 and 8.")
        except ValueError:
            semester = None
            errs.append(f"Invalid semester '{row.get('semester')}'.")

        try:
            weekly_slots = _clean_int(
                row.get("weekly_slots") if row.get("weekly_slots") is not None else row.get("weekly_lectures"),
                default=2 if is_lab else 3,
            )
            if weekly_slots is None or weekly_slots < 1:
                errs.append("weekly_slots must be >= 1.")
        except ValueError:
            weekly_slots = 3
            errs.append(f"Invalid weekly_slots '{row.get('weekly_slots')}'.")

        try:
            dur_slots = _clean_int(
                row.get("duration_slots") if row.get("duration_slots") is not None else row.get("lab_duration_slots"),
                default=2 if is_lab else 1,
            )
            if dur_slots not in (1, 2):
                errs.append("duration_slots must be 1 or 2.")
        except ValueError:
            dur_slots = 2 if is_lab else 1
            errs.append(f"Invalid duration_slots '{row.get('duration_slots')}'.")

        if not branch:
            errs.append("Missing branch.")
        if raw_section not in ("A", "B", "ALL"):
            errs.append(
                f"Section format mismatch '{row.get('section')}' (expected exact 'A', 'B', or 'ALL')."
            )
        if not subj_code or not subj_name:
            errs.append("Missing subject_code or subject_name.")

        is_nec = "NEC" in subj_code.upper() or "NEC" in subj_name.upper()
        if not is_nec:
            if not t_code and not t_name:
                errs.append("Missing teacher_id / teacher_name for non-NEC allocation.")
            elif not _teacher_exists(t_code, t_name):
                errs.append(f"Unknown teacher '{t_code or t_name}' (not in 'teachers' sheet or DB).")

        if dur_slots == 2 and weekly_slots and weekly_slots % 2 != 0:
            errs.append("2-hour Lab/Project blocks require an even number of weekly_slots.")

        if pref_room:
            rm_info = _lookup_room(pref_room)
            if not rm_info:
                errs.append(f"Unknown room code '{pref_room}'.")
            else:
                if is_lab and not rm_info["can_host_lab"]:
                    errs.append(
                        f"Room type mismatch: Lab '{subj_code}' cannot use non-lab room '{pref_room}'."
                    )
                elif not is_lab and dur_slots == 1 and not rm_info["can_host_theory"]:
                    errs.append(
                        f"Room type mismatch: Lecture '{subj_code}' cannot use lab-only room '{pref_room}'."
                    )

        alloc_key = (session, branch, semester, raw_section, subj_code.upper())
        if alloc_key in seen_alloc_keys:
            errs.append(f"Duplicate allocation key {alloc_key}.")
        else:
            seen_alloc_keys.add(alloc_key)

        if not errs:
            parsed_allocations.append({
                "session": session,
                "branch": branch,
                "semester": semester,
                "section": raw_section,
                "subject_code": subj_code,
                "subject_name": subj_name,
                "teacher_code": t_code,
                "teacher_name": t_name,
                "weekly_slots": weekly_slots,
                "is_lab": is_lab,
                "duration_slots": dur_slots,
                "preferred_room": pref_room,
                "paired_section_sync": paired_sync,
                "is_nec": is_nec,
            })

        status = "ERROR" if errs else "OK"
        total_errors += 1 if errs else 0
        alloc_preview.append({
            "row_num": idx,
            "raw": row,
            "status": status,
            "message": "; ".join(errs) if errs else "Valid",
        })
    if alloc_rows:
        preview_sheets["allocations"] = alloc_preview

    # --- 4. CONSTRAINTS ---
    const_rows = raw_sheets.get("constraints", [])
    const_preview = []
    parsed_rules: List[Dict[str, Any]] = []

    for idx, row in enumerate(const_rows, start=2):
        errs = []
        rule_id = _clean_str(row.get("rule_id") or f"R{idx-1}")
        session = _clean_str(row.get("session") or "2026-ODD")
        branch = (_clean_str(row.get("branch")) or "ALL").upper()
        sem_raw = _clean_str(row.get("semester"))
        sem = None
        if sem_raw and sem_raw.upper() != "ALL":
            try:
                sem = _clean_int(sem_raw)
            except ValueError:
                errs.append(f"Invalid semester '{sem_raw}'.")

        sec_raw = (_clean_str(row.get("section")) or "ALL").upper()
        if sec_raw not in ("A", "B", "ALL"):
            errs.append(f"Section format mismatch '{row.get('section')}' (expected 'A', 'B', or 'ALL').")

        subj_code = _clean_str(row.get("subject_code") or row.get("target") or "ALL")
        rule_type = _clean_str(row.get("rule_type")).upper()
        if rule_type == "PIN_SLOT":
            rule_type = "PIN_DAY_AND_TIME"
        if rule_type not in VALID_RULE_TYPES:
            errs.append(f"Unknown rule_type '{rule_type}'.")

        strength_raw = _clean_str(row.get("strength")).upper()
        if not strength_raw and _clean_str(row.get("is_hard")):
            strength_raw = "HARD" if _clean_bool(row.get("is_hard"), True) else "SOFT"
        strength = strength_raw or "HARD"
        if strength not in ("HARD", "SOFT"):
            errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")

        days_list: List[str] = []
        try:
            days_list = parse_days_input(row.get("allowed_days"))
        except ValueError as exc:
            errs.append(str(exc))

        time_range = _clean_str(row.get("time_range") or row.get("value"))
        try:
            slots_parsed, touches_lunch = parse_time_range_to_slot_indices(time_range)
            if (
                rule_type in ("PIN_TIME", "PIN_DAY_AND_TIME")
                and strength == "HARD"
                and touches_lunch
                and not slots_parsed
            ):
                errs.append(f"Pinned time '{time_range}' overlaps Lunch Break (13:00–14:00).")
        except ValueError as exc:
            errs.append(str(exc))

        notes = _clean_str(row.get("notes"))
        t_code = _clean_str(row.get("teacher_id"))
        if t_code and not _teacher_exists(t_code, ""):
            errs.append(f"Unknown teacher_id '{t_code}' in constraint row.")

        if not errs:
            parsed_rules.append({
                "rule_code": rule_id,
                "policy_version": session,
                "branch": branch,
                "semester": sem,
                "section": sec_raw,
                "subject_code": subj_code,
                "rule_type": rule_type,
                "allowed_days": days_list,
                "time_range": time_range if time_range.upper() != "NONE" else "",
                "strength": strength,
                "notes": notes,
                "teacher_code": t_code,
            })

        status = "ERROR" if errs else "OK"
        total_errors += 1 if errs else 0
        const_preview.append({
            "row_num": idx,
            "raw": row,
            "status": status,
            "message": "; ".join(errs) if errs else "Valid",
        })
    if const_rows:
        preview_sheets["constraints"] = const_preview

    # Append teacher unavailability rows parsed from teachers sheet into parsed_rules
    for idx_u, tu in enumerate(teacher_unavail_rules, start=1):
        parsed_rules.append({
            "rule_code": f"TU{idx_u}",
            "policy_version": tu["session"],
            "branch": "ALL",
            "semester": None,
            "section": "ALL",
            "subject_code": "ALL",
            "rule_type": "BLOCK_TEACHER",
            "allowed_days": tu["allowed_days"],
            "time_range": tu["time_range"],
            "strength": tu["strength"],
            "notes": tu["notes"],
            "teacher_code": tu["teacher_code"],
            "teacher_name": tu["teacher_name"],
        })

    return {
        "can_commit": total_errors == 0 and any(preview_sheets.values()),
        "total_errors": total_errors,
        "total_warnings": total_warnings,
        "preview_sheets": preview_sheets,
        "payload": {
            "rooms": list(staged_rooms.values()),
            "teachers": list(staged_teachers.values()),
            "allocations": parsed_allocations,
            "rules": parsed_rules,
        },
    }


def build_error_report_xlsx(dry_run_result: Dict[str, Any]) -> bytes:
    """Builds a downloadable .xlsx workbook highlighting every row's validation status."""
    wb = openpyxl.Workbook()
    # Remove default sheet once real sheets are added
    default_ws = wb.active
    added = False

    for sheet_name, rows in dry_run_result.get("preview_sheets", {}).items():
        if not rows:
            continue
        ws = wb.create_sheet(title=sheet_name[:31])
        added = True
        orig_cols = list(rows[0]["raw"].keys())
        headers = orig_cols + ["Validation_Status", "Validation_Message"]
        ws.append(headers)
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = HEADER_FILL
            cell.font = HEADER_FONT

        for r_idx, item in enumerate(rows, start=2):
            values = [
                ("" if pd.isna(item["raw"].get(c)) else item["raw"].get(c))
                for c in orig_cols
            ] + [item["status"], item["message"]]
            ws.append(values)
            is_err = item["status"] == "ERROR"
            for col_idx in range(1, len(headers) + 1):
                c = ws.cell(row=r_idx, column=col_idx)
                c.fill = RED_FILL if is_err else GREEN_FILL
                if is_err:
                    c.font = RED_FONT

        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 48)

    if added:
        wb.remove(default_ws)
    else:
        default_ws.title = "validation"
        default_ws.append(["Status", "Message"])
        default_ws.append(["EMPTY", "No rows found in uploaded file."])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ==============================================================================
# 4-FILE TEACHER WORKFLOW: SEPARATE TEMPLATES, STRICT VALIDATION & PREVIEW SYNC
# ==============================================================================

ALLOWED_CONSTRAINT_RULE_TYPES = {
    "AUTO",
    "PIN_DAY",
    "PIN_DAYS",
    "PIN_TIME",
    "PIN_DAY_AND_TIME",
    "BLOCK_SLOTS",
}


def _style_and_autosize_ws(ws):
    for col_idx in range(1, ws.max_column + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
    for col in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=12)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 14), 44)


def _add_dropdown(ws, col_letter: str, formula_list: str, max_row: int = 300):
    dv = DataValidation(type="list", formula1=f'"{formula_list}"', allow_blank=True)
    dv.error = f"Select a valid value from: {formula_list}"
    dv.errorTitle = "Invalid Dropdown Value"
    ws.add_data_validation(dv)
    dv.add(f"{col_letter}2:{col_letter}{max_row}")


def _strict_bool(val: Any, field_name: str, default: Optional[bool] = None) -> bool:
    if val is None or (isinstance(val, float) and pd.isna(val)) or str(val).strip() == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} must be TRUE or FALSE.")
    if isinstance(val, bool):
        return val
    txt = str(val).strip().upper()
    if txt in ("TRUE", "1", "YES", "Y"):
        return True
    if txt in ("FALSE", "0", "NO", "N"):
        return False
    raise ValueError(f"Invalid boolean '{val}' for {field_name} (expected TRUE or FALSE).")


def _strict_int(val: Any, field_name: str, default: Optional[int] = None) -> int:
    if val is None or (isinstance(val, float) and pd.isna(val)) or str(val).strip() == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} must be a whole number.")
    try:
        f = float(str(val).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer '{val}' for {field_name}.") from exc
    if not f.is_integer():
        raise ValueError(f"{field_name} must be a whole integer (got '{val}').")
    return int(f)


def _short_days_str(days_list: List[str]) -> str:
    return ";".join(SHORT_DAY_MAP.get(d, d[:3]).upper() for d in (days_list or []))


def build_template_01_allocations(branch: str, semester: int) -> bytes:
    """Builds 01_allocations.xlsx pre-filled from DB for (branch, semester)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "allocations"
    headers = [
        "section",
        "subject_code",
        "subject_name",
        "teacher_id",
        "teacher_name",
        "weekly_slots",
        "is_lab",
        "duration_slots",
        "preferred_room",
        "paired_section_sync",
    ]
    ws.append(headers)

    entries = list(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .select_related("subject", "teacher", "lab_instructor", "room")
        .order_by("section", "subject__type", "subject__code")
    )
    if entries:
        for e in entries:
            eff_t = e.effective_teacher
            is_lab = e.subject.type == "LAB"
            ws.append([
                e.section,
                e.subject.code,
                e.subject.name,
                eff_t.teacher_code if eff_t else "",
                eff_t.name if eff_t else "",
                int(e.effective_hours),
                "TRUE" if is_lab else "FALSE",
                int(e.session_block_hours),
                e.room.room_name if e.room else (e.subject.preferred_room.room_name if e.subject.preferred_room else ""),
                "TRUE" if e.paired_section_sync else "FALSE",
            ])
    else:
        subjects = list(
            Subject.objects.filter(branch__name=branch, semester_id=int(semester))
            .select_related("preferred_room")
            .order_by("type", "code")
        )
        for sec in ("A", "B"):
            for s in subjects:
                is_lab = s.type == "LAB"
                dur = max(2, s.session_duration) if is_lab else max(1, s.session_duration)
                ws.append([
                    sec,
                    s.code,
                    s.name,
                    "",
                    "",
                    int(s.weekly_lectures),
                    "TRUE" if is_lab else "FALSE",
                    int(dur),
                    s.preferred_room.room_name if s.preferred_room else "",
                    "TRUE" if is_lab else "FALSE",
                ])

    _add_dropdown(ws, "A", "A,B,ALL")
    _add_dropdown(ws, "G", "TRUE,FALSE")
    _add_dropdown(ws, "J", "TRUE,FALSE")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_02_constraints(branch: str, semester: int) -> bytes:
    """Builds 02_constraints.xlsx pre-filled from active PolicyVersion rules."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "constraints"
    headers = [
        "rule_id",
        "section",
        "subject_code",
        "rule_type",
        "allowed_days",
        "time_range",
        "strength",
        "notes",
    ]
    ws.append(headers)

    pv = ensure_default_policy_version()
    rules = list(
        SchedulingRule.objects.filter(
            policy_version=pv,
            is_active=True,
        )
        .exclude(rule_type="BLOCK_TEACHER")
        .order_by("rule_code", "id")
    )
    matched = [
        r for r in rules
        if (r.branch.upper() in ("ALL", branch.upper()))
        and (r.semester is None or int(r.semester) == int(semester))
    ]
    if matched:
        for idx, r in enumerate(matched, start=1):
            ws.append([
                r.rule_code or f"R{idx}",
                r.section or "ALL",
                r.subject_code or "ALL",
                r.rule_type,
                _short_days_str(r.allowed_days),
                r.time_range or "",
                r.strength or "HARD",
                r.notes or "",
            ])
    else:
        ws.append([
            "R1",
            "ALL",
            "ALL",
            "BLOCK_SLOTS",
            "MON;TUE;WED;THU;FRI",
            "13:00-14:00",
            "HARD",
            "Lunch break",
        ])

    _add_dropdown(ws, "B", "A,B,ALL")
    _add_dropdown(ws, "D", "AUTO,PIN_DAYS,PIN_TIME,PIN_DAY_AND_TIME,BLOCK_SLOTS")
    _add_dropdown(ws, "G", "HARD,SOFT")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_03_teachers_availability(branch: str, semester: int) -> bytes:
    """Builds 03_teachers_availability.xlsx pre-filled with DB teacher_id + availability."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "teachers_availability"
    headers = [
        "teacher_id",
        "teacher_name",
        "day",
        "blocked_time_range",
        "strength",
        "reason",
    ]
    ws.append(headers)

    pv = ensure_default_policy_version()
    blk_rules = list(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv, is_active=True, rule_type="BLOCK_TEACHER", teacher__isnull=False)
        .order_by("teacher__teacher_code", "teacher__name")
    )
    seen_tids = set()
    for r in blk_rules:
        seen_tids.add(r.teacher_id)
        ws.append([
            r.teacher.teacher_code,
            r.teacher.name,
            _short_days_str(r.allowed_days),
            r.time_range or "10:00-18:00",
            r.strength or "HARD",
            r.notes or "Unavailable",
        ])

    # Also include Teachers assigned to this branch/semester or department with blank day/time
    assigned_tids = set(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .values_list("teacher_id", flat=True)
    ) | set(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .values_list("lab_instructor_id", flat=True)
    )
    dept_teachers = list(Teacher.objects.filter(department__iexact=branch).order_by("teacher_code", "name"))
    extra_teachers = list(Teacher.objects.filter(id__in=[t for t in assigned_tids if t]).order_by("teacher_code", "name"))
    listed = {t.id: t for t in dept_teachers + extra_teachers}
    for tid, t in listed.items():
        if tid in seen_tids:
            continue
        ws.append([t.teacher_code, t.name, "", "", "HARD", ""])

    _add_dropdown(ws, "C", "MON,TUE,WED,THU,FRI,SAT")
    _add_dropdown(ws, "E", "HARD,SOFT")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_04_rooms() -> bytes:
    """Builds 04_rooms.xlsx pre-filled from DB rooms."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "rooms"
    headers = [
        "room_code",
        "room_type",
        "can_host_theory",
        "can_host_lab",
        "capacity",
        "active",
    ]
    ws.append(headers)

    for r in Room.objects.all().order_by("room_type", "room_name"):
        disp_type = "LECTURE" if (r.room_type == "THEORY" and r.capacity >= 100) else ("CLASSROOM" if r.room_type == "THEORY" else r.room_type)
        ws.append([
            r.room_name,
            disp_type,
            "TRUE" if r.can_host_theory else "FALSE",
            "TRUE" if r.can_host_lab else "FALSE",
            int(r.capacity),
            "TRUE" if r.is_active else "FALSE",
        ])

    _add_dropdown(ws, "B", "LECTURE,CLASSROOM,THEORY,LAB,BOTH")
    _add_dropdown(ws, "C", "TRUE,FALSE")
    _add_dropdown(ws, "D", "TRUE,FALSE")
    _add_dropdown(ws, "F", "TRUE,FALSE")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _read_single_sheet_records(file_bytes: bytes, filename: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    fname = (filename or "").lower()
    if fname.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(file_bytes))
    else:
        df = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, engine="openpyxl")
    cols = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
    return cols, _df_records(df)


def build_preview_workspace_from_db(branch: str, semester: int) -> Dict[str, Any]:
    """Loads current DB state for (branch, semester) into the editable Preview workspace structure."""
    settings_obj = ScheduleSettings.get_solo()
    pv = ensure_default_policy_version()

    rooms = [
        {
            "row_num": idx,
            "room_code": r.room_name,
            "room_type": r.room_type,
            "can_host_theory": bool(r.can_host_theory),
            "can_host_lab": bool(r.can_host_lab),
            "capacity": int(r.capacity),
            "active": bool(r.is_active),
        }
        for idx, r in enumerate(Room.objects.all().order_by("room_type", "room_name"), start=1)
    ]

    allocations = []
    entries = list(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .select_related("subject", "teacher", "lab_instructor", "room", "subject__preferred_room")
        .order_by("section", "subject__type", "subject__code")
    )
    if entries:
        for idx, e in enumerate(entries, start=1):
            eff_t = e.effective_teacher
            allocations.append({
                "row_num": idx,
                "section": e.section,
                "subject_code": e.subject.code,
                "subject_name": e.subject.name,
                "subject_type": e.subject.type,
                "is_nec": bool(e.is_nec_entry),
                "teacher_id": eff_t.teacher_code if eff_t else "",
                "teacher_name": eff_t.name if eff_t else "Activity Based (NEC)",
                "weekly_slots": int(e.effective_hours),
                "is_lab": bool(e.subject.type == "LAB"),
                "duration_slots": int(e.session_block_hours),
                "preferred_room": e.room.room_name if e.room else (e.subject.preferred_room.room_name if e.subject.preferred_room else ""),
                "paired_section_sync": bool(e.paired_section_sync),
            })
    else:
        subjs = list(
            Subject.objects.filter(branch__name=branch, semester_id=int(semester))
            .select_related("preferred_room")
            .order_by("type", "code")
        )
        r_idx = 1
        for sec in ("A", "B"):
            for s in subjs:
                is_lab = s.type == "LAB"
                allocations.append({
                    "row_num": r_idx,
                    "section": sec,
                    "subject_code": s.code,
                    "subject_name": s.name,
                    "subject_type": s.type,
                    "is_nec": bool(s.is_nec),
                    "teacher_id": "",
                    "teacher_name": "Activity Based (NEC)" if s.is_nec else "",
                    "weekly_slots": int(s.weekly_lectures),
                    "is_lab": is_lab,
                    "duration_slots": int(max(2, s.session_duration) if is_lab else max(1, s.session_duration)),
                    "preferred_room": s.preferred_room.room_name if s.preferred_room else "",
                    "paired_section_sync": is_lab,
                })
                r_idx += 1

    constraints = []
    other_policy_rules = []
    for idx, r in enumerate(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv)
        .exclude(rule_type="BLOCK_TEACHER")
        .order_by("rule_code", "id"),
        start=1,
    ):
        matches_scope = (
            r.branch.upper() in ("ALL", branch.upper())
            and (r.semester is None or int(r.semester) == int(semester))
        )
        item = {
            "id": r.id,
            "row_num": idx,
            "rule_id": r.rule_code or f"R{r.id}",
            "branch": r.branch,
            "semester": r.semester,
            "section": r.section or "ALL",
            "subject_code": r.subject_code or "ALL",
            "rule_type": r.rule_type,
            "allowed_days": _short_days_str(r.allowed_days),
            "time_range": r.time_range or "",
            "strength": r.strength or "HARD",
            "notes": r.notes or "",
            "is_active": bool(r.is_active),
        }
        if matches_scope:
            constraints.append(item)
        else:
            other_policy_rules.append(item)

    teacher_availability = []
    for idx, r in enumerate(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv, rule_type="BLOCK_TEACHER", teacher__isnull=False)
        .order_by("teacher__teacher_code", "id"),
        start=1,
    ):
        teacher_availability.append({
            "id": r.id,
            "row_num": idx,
            "teacher_id": r.teacher.teacher_code,
            "teacher_name": r.teacher.name,
            "day": _short_days_str(r.allowed_days),
            "blocked_time_range": r.time_range or "",
            "strength": r.strength or "HARD",
            "reason": r.notes or "",
            "is_active": bool(r.is_active),
        })

    return {
        "branch": branch,
        "semester": int(semester),
        "policy_version": pv,
        "section_size": int(settings_obj.section_size),
        "lab_batch_size": int(settings_obj.lab_batch_size),
        "max_labs_per_day": int(settings_obj.max_labs_per_day),
        "include_saturday": bool(settings_obj.include_saturday),
        "allocations": allocations,
        "constraints": constraints,
        "teacher_availability": teacher_availability,
        "rooms": rooms,
        "other_policy_rules": other_policy_rules,
    }


def validate_four_templates(
    branch: str,
    semester: int,
    files_dict: Dict[str, Optional[Tuple[bytes, str]]],
    base_workspace: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validates any combination of the 4 uploaded teacher templates
    (01_allocations, 02_constraints, 03_teachers_availability, 04_rooms)
    strictly against DB entities & format rules without saving partial data.
    """
    workspace = base_workspace if base_workspace is not None else build_preview_workspace_from_db(branch, semester)
    errors: List[str] = []

    db_teachers_by_code = {
        t.teacher_code.strip().upper(): t
        for t in Teacher.objects.all()
        if t.teacher_code
    }
    db_subjects_scope = {
        s.code.strip().upper(): s
        for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))
    }
    db_subjects_any = {
        s.code.strip().upper(): s
        for s in Subject.objects.filter(semester_id=int(semester))
    }
    section_size = int(workspace.get("section_size") or 60)
    lab_batch_size = int(workspace.get("lab_batch_size") or 35)

    # --- 1. Validate 04_rooms.xlsx (first so allocations can cross-check rooms) ---
    if files_dict.get("rooms"):
        fbytes, fname = files_dict["rooms"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[04_rooms.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_rooms = []
            seen_codes = set()
            for idx, row in enumerate(rows, start=2):
                code = _clean_str(row.get("room_code"))
                raw_type = _clean_str(row.get("room_type"))
                row_errs = []
                if not code:
                    row_errs.append("Missing room_code.")
                elif code.upper() in seen_codes:
                    row_errs.append(f"Duplicate room_code '{code}'.")
                seen_codes.add(code.upper())

                try:
                    can_th = _strict_bool(row.get("can_host_theory"), "can_host_theory")
                except ValueError as exc:
                    can_th = True
                    row_errs.append(str(exc))
                try:
                    can_lab = _strict_bool(row.get("can_host_lab"), "can_host_lab")
                except ValueError as exc:
                    can_lab = False
                    row_errs.append(str(exc))
                try:
                    active = _strict_bool(row.get("active"), "active")
                except ValueError as exc:
                    active = True
                    row_errs.append(str(exc))
                try:
                    cap = _strict_int(row.get("capacity"), "capacity")
                    if cap <= 0:
                        row_errs.append("capacity must be > 0.")
                except ValueError as exc:
                    cap = 60
                    row_errs.append(str(exc))
                try:
                    norm_type, norm_th, norm_lab = _normalize_room_type(raw_type, can_th, can_lab)
                except ValueError as exc:
                    norm_type, norm_th, norm_lab = "THEORY", can_th, can_lab
                    row_errs.append(str(exc))

                if row_errs:
                    errors.append(f"[04_rooms.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_rooms.append({
                        "row_num": idx,
                        "room_code": code,
                        "room_type": norm_type,
                        "can_host_theory": norm_th,
                        "can_host_lab": norm_lab,
                        "capacity": cap,
                        "active": active,
                    })
            if not any(e.startswith("[04_rooms.xlsx]") for e in errors):
                workspace["rooms"] = parsed_rooms

    room_map = {r["room_code"].upper(): r for r in workspace["rooms"]}

    # --- 2. Validate 03_teachers_availability.xlsx ---
    if files_dict.get("teachers"):
        fbytes, fname = files_dict["teachers"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"teacher_id", "teacher_name", "day", "blocked_time_range", "strength", "reason"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[03_teachers_availability.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_unavail = []
            for idx, row in enumerate(rows, start=2):
                tid = _clean_str(row.get("teacher_id"))
                day_str = _clean_str(row.get("day"))
                brange = _clean_str(row.get("blocked_time_range"))
                strength = (_clean_str(row.get("strength")) or "HARD").upper()
                reason = _clean_str(row.get("reason") or "Unavailable")
                row_errs = []

                if not tid:
                    row_errs.append("Missing teacher_id.")
                    t_obj = None
                else:
                    t_obj = db_teachers_by_code.get(tid.upper())
                    if not t_obj:
                        row_errs.append(f"Unknown teacher_id '{tid}' — not found in database (matching uses teacher_id only).")

                # Skip empty availability placeholder rows if teacher_id is valid and day + time are blank
                if not day_str and not brange:
                    if row_errs:
                        errors.append(f"[03_teachers_availability.xlsx] Row {idx}: {'; '.join(row_errs)}")
                    continue

                try:
                    days_parsed = parse_days_input(day_str)
                    if not days_parsed:
                        row_errs.append("day is required when blocked_time_range is provided.")
                except ValueError as exc:
                    row_errs.append(str(exc))

                try:
                    slots_parsed, _ = parse_time_range_to_slot_indices(brange)
                    if not slots_parsed:
                        row_errs.append("blocked_time_range must cover at least one teaching slot (10:00–18:00).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                if strength not in ("HARD", "SOFT"):
                    row_errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")

                if row_errs:
                    errors.append(f"[03_teachers_availability.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_unavail.append({
                        "row_num": idx,
                        "teacher_id": t_obj.teacher_code,
                        "teacher_name": t_obj.name,
                        "day": day_str,
                        "blocked_time_range": brange,
                        "strength": strength,
                        "reason": reason,
                        "is_active": True,
                    })
            if not any(e.startswith("[03_teachers_availability.xlsx]") for e in errors):
                workspace["teacher_availability"] = parsed_unavail

    # --- 3. Validate 01_allocations.xlsx ---
    if files_dict.get("allocations"):
        fbytes, fname = files_dict["allocations"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {
            "section", "subject_code", "subject_name", "teacher_id", "teacher_name",
            "weekly_slots", "is_lab", "duration_slots", "preferred_room", "paired_section_sync",
        }
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[01_allocations.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_allocs = []
            seen_sec_subj = set()
            for idx, row in enumerate(rows, start=2):
                sec = _clean_str(row.get("section")).upper()
                scode = _clean_str(row.get("subject_code"))
                sname = _clean_str(row.get("subject_name"))
                tid = _clean_str(row.get("teacher_id"))
                pref_room = _clean_str(row.get("preferred_room"))
                row_errs = []

                if sec not in ("A", "B", "ALL"):
                    row_errs.append(f"Invalid section '{row.get('section')}' (dropdown must be A, B, or ALL).")

                subj_obj = db_subjects_scope.get(scode.upper()) or db_subjects_any.get(scode.upper())
                if not scode:
                    row_errs.append("Missing subject_code.")
                elif not subj_obj:
                    row_errs.append(f"subject_code '{scode}' does not exist in database for Semester {semester}.")

                try:
                    is_lab = _strict_bool(row.get("is_lab"), "is_lab")
                except ValueError as exc:
                    is_lab = False
                    row_errs.append(str(exc))

                try:
                    paired_sync = _strict_bool(row.get("paired_section_sync"), "paired_section_sync", default=is_lab)
                except ValueError as exc:
                    paired_sync = False
                    row_errs.append(str(exc))

                try:
                    w_slots = _strict_int(row.get("weekly_slots"), "weekly_slots")
                    if w_slots <= 0:
                        row_errs.append("weekly_slots must be > 0.")
                except ValueError as exc:
                    w_slots = 0
                    row_errs.append(str(exc))

                try:
                    d_slots = _strict_int(row.get("duration_slots"), "duration_slots")
                    if d_slots not in (1, 2):
                        row_errs.append("duration_slots must be 1 or 2.")
                except ValueError as exc:
                    d_slots = 1
                    row_errs.append(str(exc))

                # Consistency of weekly_slots and duration_slots with is_lab
                if is_lab:
                    if d_slots != 2:
                        row_errs.append("is_lab=TRUE requires duration_slots=2.")
                    elif w_slots > 0 and w_slots % 2 != 0:
                        row_errs.append(f"is_lab=TRUE requires even weekly_slots (got {w_slots}).")
                else:
                    if d_slots == 2 and not (subj_obj and subj_obj.type == "PROJECT_WORKSHOP"):
                        row_errs.append("is_lab=FALSE non-project Theory subject requires duration_slots=1.")
                    elif w_slots > 0 and d_slots > 0 and w_slots % d_slots != 0:
                        row_errs.append("weekly_slots must be a multiple of duration_slots.")

                is_nec = bool(
                    (subj_obj and subj_obj.is_nec)
                    or "NEC" in scode.upper()
                    or "NEC" in sname.upper()
                )
                t_obj = None
                if tid:
                    t_obj = db_teachers_by_code.get(tid.upper())
                    if not t_obj:
                        row_errs.append(f"Unknown teacher_id '{tid}' — not found in database (matching uses teacher_id only).")
                elif not is_nec:
                    row_errs.append("teacher_id is required for non-NEC allocations.")

                if pref_room:
                    rm_info = room_map.get(pref_room.upper())
                    if not rm_info:
                        row_errs.append(f"Unknown room_code '{pref_room}' (not found in 04_rooms or database).")
                    else:
                        if not rm_info["active"]:
                            row_errs.append(f"Preferred room '{pref_room}' is inactive (active=FALSE).")
                        if is_lab and not rm_info["can_host_lab"]:
                            row_errs.append(f"Room '{pref_room}' cannot host LAB sessions (can_host_lab=FALSE).")
                        elif not is_lab and d_slots == 1 and not rm_info["can_host_theory"]:
                            row_errs.append(f"Room '{pref_room}' cannot host THEORY sessions (can_host_theory=FALSE).")
                        req_cap = lab_batch_size if (is_lab or (subj_obj and subj_obj.type == "PROJECT_WORKSHOP")) else section_size
                        if rm_info["capacity"] < req_cap:
                            row_errs.append(f"Room '{pref_room}' capacity ({rm_info['capacity']}) < required size ({req_cap}).")

                key = (sec, scode.upper())
                if key in seen_sec_subj:
                    row_errs.append(f"Duplicate allocation for Section '{sec}' and subject_code '{scode}'.")
                seen_sec_subj.add(key)

                if row_errs:
                    errors.append(f"[01_allocations.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_allocs.append({
                        "row_num": idx,
                        "section": sec,
                        "subject_code": subj_obj.code,
                        "subject_name": sname or subj_obj.name,
                        "subject_type": "LAB" if is_lab else (subj_obj.type if subj_obj else "THEORY"),
                        "is_nec": is_nec,
                        "teacher_id": t_obj.teacher_code if t_obj else "",
                        "teacher_name": t_obj.name if t_obj else "Activity Based (NEC)",
                        "weekly_slots": w_slots,
                        "is_lab": is_lab,
                        "duration_slots": d_slots,
                        "preferred_room": pref_room,
                        "paired_section_sync": paired_sync,
                    })
            if not any(e.startswith("[01_allocations.xlsx]") for e in errors):
                workspace["allocations"] = parsed_allocs

    alloc_subject_codes = {a["subject_code"].upper() for a in workspace["allocations"]}

    # --- 4. Validate 02_constraints.xlsx ---
    if files_dict.get("constraints"):
        fbytes, fname = files_dict["constraints"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"rule_id", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[02_constraints.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_consts = []
            for idx, row in enumerate(rows, start=2):
                rid = _clean_str(row.get("rule_id") or f"R{idx-1}")
                sec = (_clean_str(row.get("section")) or "ALL").upper()
                scode = _clean_str(row.get("subject_code") or "ALL")
                rtype = _clean_str(row.get("rule_type")).upper()
                days_raw = _clean_str(row.get("allowed_days"))
                trange = _clean_str(row.get("time_range"))
                strength = _clean_str(row.get("strength")).upper()
                notes = _clean_str(row.get("notes"))
                row_errs = []

                if sec not in ("A", "B", "ALL"):
                    row_errs.append(f"Invalid section '{row.get('section')}' (expected A, B, or ALL).")
                if rtype not in ALLOWED_CONSTRAINT_RULE_TYPES:
                    row_errs.append(f"Invalid rule_type '{rtype}' (expected AUTO, PIN_DAYS, PIN_TIME, PIN_DAY_AND_TIME, or BLOCK_SLOTS).")
                norm_rtype = "PIN_DAYS" if rtype == "PIN_DAY" else rtype

                if scode.upper() != "ALL" and scode.upper() not in alloc_subject_codes and scode.upper() not in db_subjects_scope:
                    row_errs.append(f"Unknown subject_code '{scode}' (not in 01_allocations or Semester {semester} subjects).")

                if norm_rtype == "AUTO":
                    strength = strength or "SOFT"
                elif strength not in ("HARD", "SOFT"):
                    row_errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")

                try:
                    parsed_days = parse_days_input(days_raw)
                    if norm_rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not parsed_days:
                        row_errs.append(f"{norm_rtype} requires allowed_days (e.g. MON;THU;FRI).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                try:
                    slots_parsed, touches_lunch = parse_time_range_to_slot_indices(trange)
                    if norm_rtype in ("PIN_TIME", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not trange:
                        row_errs.append(f"{norm_rtype} requires time_range (e.g. 10:00-12:00).")
                    elif norm_rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and strength == "HARD" and touches_lunch and not slots_parsed:
                        row_errs.append(f"Pinned time '{trange}' overlaps Lunch Break (13:00-14:00).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                if row_errs:
                    errors.append(f"[02_constraints.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_consts.append({
                        "row_num": idx,
                        "rule_id": rid,
                        "branch": "ALL" if scode.upper() == "ALL" else branch,
                        "semester": None if scode.upper() == "ALL" else int(semester),
                        "section": sec,
                        "subject_code": scode,
                        "rule_type": norm_rtype,
                        "allowed_days": days_raw if days_raw.upper() != "NONE" else "",
                        "time_range": trange if trange.upper() != "NONE" else "",
                        "strength": strength,
                        "notes": notes,
                        "is_active": True,
                    })
            if not any(e.startswith("[02_constraints.xlsx]") for e in errors):
                workspace["constraints"] = parsed_consts

    return {
        "is_valid": len(errors) == 0,
        "errors": errors,
        "workspace": workspace,
    }


def validate_preview_workspace(branch: str, semester: int, workspace: Dict[str, Any]) -> List[str]:
    """Re-validates all inline edits inside the Preview & Edit workspace before committing."""
    errors: List[str] = []
    db_teachers = {t.teacher_code.strip().upper(): t for t in Teacher.objects.all() if t.teacher_code}
    db_subjs = {s.code.strip().upper(): s for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))}
    db_subjs_any = {s.code.strip().upper(): s for s in Subject.objects.filter(semester_id=int(semester))}

    sec_size = int(workspace.get("section_size") or 60)
    lab_size = int(workspace.get("lab_batch_size") or 35)
    if sec_size <= 0 or lab_size <= 0:
        errors.append("[Sections] Section size and lab batch size must be positive integers.")

    room_map = {}
    for idx, r in enumerate(workspace.get("rooms", []), start=1):
        code = _clean_str(r.get("room_code"))
        if not code:
            errors.append(f"[Rooms] Row {idx}: Missing room_code.")
            continue
        cap = int(r.get("capacity") or 0)
        if cap <= 0:
            errors.append(f"[Rooms] Row {idx} ({code}): capacity must be > 0.")
        room_map[code.upper()] = r

    alloc_codes = set()
    seen_alloc = set()
    for idx, a in enumerate(workspace.get("allocations", []), start=1):
        sec = _clean_str(a.get("section")).upper()
        scode = _clean_str(a.get("subject_code"))
        tid = _clean_str(a.get("teacher_id"))
        is_lab = bool(a.get("is_lab"))
        w = int(a.get("weekly_slots") or 0)
        d = int(a.get("duration_slots") or 1)
        pref = _clean_str(a.get("preferred_room"))

        if sec not in ("A", "B", "ALL"):
            errors.append(f"[Allocations] Row {idx}: Invalid section '{sec}'.")
        subj = db_subjs.get(scode.upper()) or db_subjs_any.get(scode.upper())
        if not subj:
            errors.append(f"[Allocations] Row {idx}: Unknown subject_code '{scode}'.")
        else:
            alloc_codes.add(subj.code.upper())

        is_nec = bool(a.get("is_nec") or (subj and subj.is_nec) or "NEC" in scode.upper())
        if tid:
            t_obj = db_teachers.get(tid.upper())
            if not t_obj:
                errors.append(f"[Allocations] Row {idx}: Unknown teacher_id '{tid}'.")
            else:
                a["teacher_name"] = t_obj.name
        elif not is_nec:
            errors.append(f"[Allocations] Row {idx} ({scode}): teacher_id is required for non-NEC subjects.")

        if w <= 0 or d not in (1, 2):
            errors.append(f"[Allocations] Row {idx} ({scode}): Invalid weekly_slots ({w}) or duration_slots ({d}).")
        elif is_lab and (d != 2 or w % 2 != 0):
            errors.append(f"[Allocations] Row {idx} ({scode}): Lab requires duration_slots=2 and even weekly_slots.")

        if pref:
            rm = room_map.get(pref.upper())
            if not rm:
                errors.append(f"[Allocations] Row {idx} ({scode}): Unknown preferred_room '{pref}'.")
            elif not rm.get("active", True):
                errors.append(f"[Allocations] Row {idx} ({scode}): Preferred room '{pref}' is inactive.")
            elif is_lab and not rm.get("can_host_lab"):
                errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' cannot host LAB.")
            elif not is_lab and d == 1 and not rm.get("can_host_theory"):
                errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' cannot host THEORY.")
            else:
                req_cap = lab_size if is_lab else sec_size
                if int(rm.get("capacity", 0)) < req_cap:
                    errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' capacity ({rm.get('capacity')}) < required ({req_cap}).")

        if (sec, scode.upper()) in seen_alloc:
            errors.append(f"[Allocations] Row {idx}: Duplicate (Section {sec}, {scode}).")
        seen_alloc.add((sec, scode.upper()))

    for idx, c in enumerate(workspace.get("constraints", []), start=1):
        rtype = _clean_str(c.get("rule_type")).upper()
        rtype = "PIN_DAYS" if rtype == "PIN_DAY" else rtype
        sec = _clean_str(c.get("section") or "ALL").upper()
        scode = _clean_str(c.get("subject_code") or "ALL")
        strength = _clean_str(c.get("strength") or "HARD").upper()
        if sec not in ("A", "B", "ALL"):
            errors.append(f"[Constraints] Row {idx}: Invalid section '{sec}'.")
        if rtype not in VALID_RULE_TYPES:
            errors.append(f"[Constraints] Row {idx}: Invalid rule_type '{rtype}'.")
        if scode.upper() != "ALL" and scode.upper() not in alloc_codes and scode.upper() not in db_subjs:
            errors.append(f"[Constraints] Row {idx}: Unknown subject_code '{scode}'.")
        if strength not in ("HARD", "SOFT"):
            errors.append(f"[Constraints] Row {idx}: Invalid strength '{strength}'.")
        try:
            days_p = parse_days_input(c.get("allowed_days"))
            slots_p, lunch_t = parse_time_range_to_slot_indices(c.get("time_range"))
            if rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and strength == "HARD" and lunch_t and not slots_p:
                errors.append(f"[Constraints] Row {idx}: Pinned time overlaps Lunch Break.")
            if rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not days_p:
                errors.append(f"[Constraints] Row {idx}: allowed_days required for {rtype}.")
        except ValueError as exc:
            errors.append(f"[Constraints] Row {idx}: {exc}")

    for idx, ta in enumerate(workspace.get("teacher_availability", []), start=1):
        tid = _clean_str(ta.get("teacher_id"))
        t_obj = db_teachers.get(tid.upper())
        if not t_obj:
            errors.append(f"[Teacher Availability] Row {idx}: Unknown teacher_id '{tid}'.")
        else:
            ta["teacher_name"] = t_obj.name
        try:
            d_p = parse_days_input(ta.get("day"))
            s_p, _ = parse_time_range_to_slot_indices(ta.get("blocked_time_range"))
            if not d_p or not s_p:
                errors.append(f"[Teacher Availability] Row {idx}: Valid day and blocked_time_range are required.")
        except ValueError as exc:
            errors.append(f"[Teacher Availability] Row {idx}: {exc}")

    return errors


@transaction.atomic
def commit_preview_workspace(branch: str, semester: int, workspace: Dict[str, Any]) -> Dict[str, int]:
    """
    Atomically persists validated Preview/4-sheet workspace data for (branch, semester)
    using teacher_id strictly for matching. Zero partial writes on error.
    """
    errs = validate_preview_workspace(branch, semester, workspace)
    if errs:
        raise ValueError("\n".join(errs))

    pv = workspace.get("policy_version") or ensure_default_policy_version()
    PolicyVersion.objects.get_or_create(code=pv, defaults={"name": f"Session {pv}", "is_active": True})

    settings_obj = ScheduleSettings.get_solo()
    settings_obj.active_policy_version = pv
    settings_obj.section_size = int(workspace.get("section_size") or 60)
    settings_obj.lab_batch_size = int(workspace.get("lab_batch_size") or 35)
    settings_obj.max_labs_per_day = int(workspace.get("max_labs_per_day") or 1)
    settings_obj.include_saturday = bool(workspace.get("include_saturday", False))
    settings_obj.save()

    # 1. Rooms
    room_objs = {}
    for r in workspace.get("rooms", []):
        norm_type, can_th, can_lab = _normalize_room_type(
            r["room_type"], bool(r["can_host_theory"]), bool(r["can_host_lab"])
        )
        rm, _ = Room.objects.update_or_create(
            room_name=r["room_code"],
            defaults={
                "room_type": norm_type,
                "can_host_theory": can_th,
                "can_host_lab": can_lab,
                "capacity": int(r["capacity"]),
                "is_active": bool(r.get("active", True)),
            },
        )
        # Preserve explicit capability flags if BOTH/custom
        if rm.can_host_theory != can_th or rm.can_host_lab != can_lab:
            Room.objects.filter(pk=rm.pk).update(can_host_theory=can_th, can_host_lab=can_lab)
            rm.refresh_from_db()
        room_objs[rm.room_name.upper()] = rm
    for rm in Room.objects.all():
        room_objs.setdefault(rm.room_name.upper(), rm)

    # 2. Allocations (replace cleanly for this branch & semester)
    teachers_by_code = {t.teacher_code.strip().upper(): t for t in Teacher.objects.all() if t.teacher_code}
    subjs_by_code = {s.code.strip().upper(): s for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))}
    subjs_any = {s.code.strip().upper(): s for s in Subject.objects.filter(semester_id=int(semester))}

    BranchSemesterAssignment.objects.filter(branch=branch, semester=int(semester)).delete()
    TimetableEntry.objects.filter(branch=branch, semester=int(semester)).delete()
    ScheduleSlot.objects.filter(requirement__branch=branch, requirement__semester=int(semester)).delete()

    grouped_by_subj = defaultdict(dict)
    for a in workspace.get("allocations", []):
        subj = subjs_by_code.get(a["subject_code"].upper()) or subjs_any[a["subject_code"].upper()]
        if a.get("subject_name") and subj.name != a["subject_name"]:
            subj.name = a["subject_name"]
        subj.type = "LAB" if a.get("is_lab") else subj.type
        subj.weekly_lectures = int(a["weekly_slots"])
        subj.session_duration = int(a["duration_slots"])
        subj.is_nec = bool(a.get("is_nec", subj.is_nec))
        subj.save()

        t_obj = teachers_by_code.get(a["teacher_id"].upper()) if a.get("teacher_id") else None
        rm_obj = room_objs.get(a["preferred_room"].upper()) if a.get("preferred_room") else None
        grouped_by_subj[subj.id][a["section"]] = {
            "subj": subj,
            "teacher": t_obj,
            "room": rm_obj,
            "weekly_slots": int(a["weekly_slots"]),
            "paired_section_sync": bool(a.get("paired_section_sync", True)),
        }

    alloc_count = 0
    for _sid, sec_map in grouped_by_subj.items():
        if "ALL" in sec_map:
            d = sec_map["ALL"]
            BranchSemesterAssignment.objects.create(
                branch=branch,
                semester=int(semester),
                subject=d["subj"],
                teacher=d["teacher"],
                room=d["room"],
                room_sec_b=None if d["subj"].type == "LAB" else d["room"],
                section_scope="ALL",
                weekly_hours=d["weekly_slots"],
                session_code=pv,
                paired_section_sync=d["paired_section_sync"],
            )
            alloc_count += 2
        else:
            has_a = "A" in sec_map
            has_b = "B" in sec_map
            da = sec_map.get("A")
            db = sec_map.get("B")
            primary = da or db
            scope = "ALL" if (has_a and has_b) else ("A" if has_a else "B")
            BranchSemesterAssignment.objects.create(
                branch=branch,
                semester=int(semester),
                subject=primary["subj"],
                teacher=primary["teacher"],
                teacher_sec_b=(db["teacher"] if (da and db and db["teacher"] != da["teacher"]) else None),
                room=da["room"] if da else None,
                room_sec_b=db["room"] if db else None,
                section_scope=scope,
                weekly_hours=primary["weekly_slots"],
                session_code=pv,
                paired_section_sync=primary["paired_section_sync"],
            )
            alloc_count += len(sec_map)

    sync_branch_semester_to_sections(branch=branch, semester=int(semester))

    # 3. Constraints for this branch/semester + global ALL rules
    SchedulingRule.objects.filter(
        policy_version=pv,
        branch__in=[branch, "ALL"],
    ).filter(
        semester__in=[int(semester), None]
    ).exclude(rule_type="BLOCK_TEACHER").delete()

    rule_count = 0
    for idx, c in enumerate(workspace.get("constraints", []), start=1):
        rtype = "PIN_DAYS" if c["rule_type"].upper() == "PIN_DAY" else c["rule_type"].upper()
        scode = c.get("subject_code") or "ALL"
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code=c.get("rule_id") or f"R{idx}",
            rule_type=rtype,
            branch="ALL" if scode.upper() == "ALL" else branch,
            semester=None if scode.upper() == "ALL" else int(semester),
            section=(c.get("section") or "ALL").upper(),
            subject_code=scode,
            allowed_days=parse_days_input(c.get("allowed_days")),
            time_range=c.get("time_range") or "",
            strength=(c.get("strength") or "HARD").upper(),
            is_active=bool(c.get("is_active", True)),
            notes=c.get("notes") or "",
        )
        rule_count += 1

    # 4. Teacher Unavailability rules (BLOCK_TEACHER)
    SchedulingRule.objects.filter(policy_version=pv, rule_type="BLOCK_TEACHER").delete()
    ta_count = 0
    for idx, ta in enumerate(workspace.get("teacher_availability", []), start=1):
        t_obj = teachers_by_code.get(ta["teacher_id"].upper())
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code=f"TU{idx}",
            rule_type="BLOCK_TEACHER",
            branch="ALL",
            semester=None,
            section="ALL",
            subject_code="ALL",
            teacher=t_obj,
            allowed_days=parse_days_input(ta.get("day")),
            time_range=ta.get("blocked_time_range") or "",
            strength=(ta.get("strength") or "HARD").upper(),
            is_active=bool(ta.get("is_active", True)),
            notes=ta.get("reason") or "Teacher unavailability",
        )
        ta_count += 1

    # 5. Update Other Admin Panel Policy Rules edited inline
    if "other_policy_rules" in workspace:
        kept_ids = set()
        for orule in workspace.get("other_policy_rules", []):
            oid = orule.get("id")
            if oid:
                SchedulingRule.objects.filter(pk=oid).update(
                    rule_type=orule.get("rule_type") or "PIN_DAYS",
                    allowed_days=parse_days_input(orule.get("allowed_days")),
                    time_range=orule.get("time_range") or "",
                    strength=(orule.get("strength") or "HARD").upper(),
                    notes=orule.get("notes") or "",
                    is_active=bool(orule.get("is_active", True)),
                )
                kept_ids.add(oid)
        existing_other_ids = set(
            SchedulingRule.objects.filter(policy_version=pv)
            .exclude(rule_type="BLOCK_TEACHER")
            .exclude(branch__in=[branch, "ALL"], semester__in=[int(semester), None])
            .values_list("id", flat=True)
        )
        for del_id in existing_other_ids - kept_ids:
            SchedulingRule.objects.filter(pk=del_id).delete()

    return {
        "rooms": len(workspace.get("rooms", [])),
        "allocations": alloc_count,
        "rules": rule_count,
        "teacher_availability": ta_count,
    }


@transaction.atomic
def commit_import_payload(payload: Dict[str, Any]) -> Dict[str, int]:
    """
    Idempotent upsert commit executed ONLY after dry-run passes with 0 errors.
    Keyed on:
      - Rooms: room_name
      - Teachers: teacher_code (or name)
      - Subjects: (branch, semester, code)
      - Allocations: (session, branch, section, subject_code)
      - Rules: (policy_version, rule_code)
    """
    counts = {"rooms": 0, "teachers": 0, "allocations": 0, "rules": 0}
    default_prog, _ = Program.objects.get_or_create(name="B.Tech")

    # 1. Rooms
    room_map: Dict[str, Room] = {r.room_name.upper(): r for r in Room.objects.all()}
    for rm_data in payload.get("rooms", []):
        rm, _ = Room.objects.update_or_create(
            room_name=rm_data["room_name"],
            defaults={
                "room_type": rm_data["room_type"],
                "can_host_theory": rm_data["can_host_theory"],
                "can_host_lab": rm_data["can_host_lab"],
                "capacity": rm_data["capacity"],
                "is_active": rm_data["is_active"],
            },
        )
        room_map[rm.room_name.upper()] = rm
        counts["rooms"] += 1

    # 2. Teachers
    teacher_by_code = {t.teacher_code.upper(): t for t in Teacher.objects.all() if t.teacher_code}
    teacher_by_name = {t.name.upper(): t for t in Teacher.objects.all()}
    for t_data in payload.get("teachers", []):
        t_code = t_data["teacher_code"]
        t_name = t_data["name"]
        existing = (
            teacher_by_code.get(t_code.upper()) if t_code else None
        ) or teacher_by_name.get(t_name.upper())
        if existing:
            if t_code:
                existing.teacher_code = t_code
            if t_name:
                existing.name = t_name
            if t_data.get("department"):
                existing.department = t_data["department"]
            existing.max_hours_per_day = t_data["max_hours_per_day"]
            existing.save()
            t_obj = existing
        else:
            t_obj = Teacher.objects.create(
                teacher_code=t_code,
                name=t_name,
                department=t_data.get("department") or None,
                max_hours_per_day=t_data["max_hours_per_day"],
            )
        if t_obj.teacher_code:
            teacher_by_code[t_obj.teacher_code.upper()] = t_obj
        teacher_by_name[t_obj.name.upper()] = t_obj
        counts["teachers"] += 1

    # 3. Allocations & PolicyVersion
    sessions_seen = set()
    synced_pairs = set()
    for alloc in payload.get("allocations", []):
        sessions_seen.add(alloc["session"])
        br_obj, _ = Branch.objects.get_or_create(
            name=alloc["branch"],
            defaults={"full_name": alloc["branch"], "program": default_prog},
        )
        t_obj = None
        if alloc["teacher_code"] and alloc["teacher_code"].upper() in teacher_by_code:
            t_obj = teacher_by_code[alloc["teacher_code"].upper()]
        elif alloc["teacher_name"] and alloc["teacher_name"].upper() in teacher_by_name:
            t_obj = teacher_by_name[alloc["teacher_name"].upper()]

        pref_rm = room_map.get(alloc["preferred_room"].upper()) if alloc["preferred_room"] else None
        stype = "LAB" if alloc["is_lab"] else ("PROJECT_WORKSHOP" if alloc["is_nec"] or alloc["duration_slots"] == 2 else "THEORY")

        subj, _ = Subject.objects.update_or_create(
            branch=br_obj,
            semester_id=alloc["semester"],
            code=alloc["subject_code"],
            defaults={
                "name": alloc["subject_name"],
                "short_code": alloc["subject_code"],
                "type": stype,
                "weekly_lectures": alloc["weekly_slots"],
                "session_duration": alloc["duration_slots"],
                "is_nec": alloc["is_nec"],
                "preferred_room": pref_rm,
            },
        )

        if alloc["section"] == "ALL":
            BranchSemesterAssignment.objects.update_or_create(
                branch=alloc["branch"],
                semester=alloc["semester"],
                subject=subj,
                defaults={
                    "teacher": t_obj,
                    "room": pref_rm,
                    "weekly_hours": alloc["weekly_slots"],
                    "session_code": alloc["session"],
                    "paired_section_sync": True,
                },
            )
            synced_pairs.add((alloc["branch"], alloc["semester"]))
        else:
            # Explicit Section A / B row (idempotent upsert keyed on branch, semester, section, subject)
            TimetableEntry.objects.update_or_create(
                branch=alloc["branch"],
                semester=alloc["semester"],
                section=alloc["section"],
                subject=subj,
                batch="ALL",
                defaults={
                    "teacher": t_obj,
                    "room": None if alloc["is_lab"] else pref_rm,
                    "weekly_hours": alloc["weekly_slots"],
                },
            )
            # Keep single-input table aware when paired_section_sync=True
            bsa, created = BranchSemesterAssignment.objects.get_or_create(
                branch=alloc["branch"],
                semester=alloc["semester"],
                subject=subj,
                defaults={
                    "teacher": t_obj,
                    "room": pref_rm if alloc["section"] == "A" else None,
                    "room_sec_b": pref_rm if (alloc["section"] == "B" and not alloc["is_lab"]) else None,
                    "weekly_hours": alloc["weekly_slots"],
                    "session_code": alloc["session"],
                    "paired_section_sync": alloc["paired_section_sync"],
                },
            )
            if not created:
                if alloc["section"] == "A":
                    bsa.teacher = t_obj or bsa.teacher
                    if pref_rm:
                        bsa.room = pref_rm
                elif alloc["section"] == "B":
                    if t_obj and bsa.teacher_id != t_obj.id:
                        bsa.lab_instructor = t_obj
                    if pref_rm and not alloc["is_lab"]:
                        bsa.room_sec_b = pref_rm
                bsa.session_code = alloc["session"]
                bsa.save()

        counts["allocations"] += 1

    for br, sem in synced_pairs:
        sync_branch_semester_to_sections(branch=br, semester=sem)

    # 4. Rules & PolicyVersion
    for r_data in payload.get("rules", []):
        sessions_seen.add(r_data["policy_version"])
        t_obj = None
        tc = r_data.get("teacher_code", "")
        tn = r_data.get("teacher_name", "")
        if tc and tc.upper() in teacher_by_code:
            t_obj = teacher_by_code[tc.upper()]
        elif tn and tn.upper() in teacher_by_name:
            t_obj = teacher_by_name[tn.upper()]

        SchedulingRule.objects.update_or_create(
            policy_version=r_data["policy_version"],
            rule_code=r_data["rule_code"],
            defaults={
                "rule_type": r_data["rule_type"],
                "branch": r_data["branch"],
                "semester": r_data["semester"],
                "section": r_data["section"],
                "subject_code": r_data["subject_code"],
                "teacher": t_obj,
                "allowed_days": r_data["allowed_days"],
                "time_range": r_data["time_range"],
                "strength": r_data["strength"],
                "notes": r_data["notes"],
                "is_active": True,
            },
        )
        counts["rules"] += 1

    for sess in sorted(sessions_seen):
        PolicyVersion.objects.get_or_create(
            code=sess,
            defaults={"name": f"Session {sess}", "is_active": True},
        )
    if sessions_seen:
        settings_obj = ScheduleSettings.get_solo()
        settings_obj.active_policy_version = sorted(sessions_seen)[0]
        settings_obj.save()

    return counts


def build_sample_template_xlsx() -> bytes:
    """Generates a ready-to-edit 4-sheet Excel template (.xlsx) for bulk import."""
    wb = openpyxl.Workbook()

    ws_alloc = wb.active
    ws_alloc.title = "allocations"
    ws_alloc.append([
        "session", "branch", "semester", "section", "subject_code", "subject_name",
        "teacher_id", "teacher_name", "weekly_slots", "is_lab", "duration_slots",
        "preferred_room", "paired_section_sync",
    ])
    sample_allocs = [
        ["2026-ODD", "CSD", 3, "A", "CS301", "Data Structures & Algorithms", "T01", "Prof. R. Verma", 3, False, 1, "113A", False],
        ["2026-ODD", "CSD", 3, "B", "CS301", "Data Structures & Algorithms", "T02", "Prof. S. Nair", 3, False, 1, "113B", False],
        ["2026-ODD", "CSD", 3, "A", "CS302", "Operating Systems", "T03", "Prof. A. Kulkarni", 3, False, 1, "LT2", False],
        ["2026-ODD", "CSD", 3, "B", "CS302", "Operating Systems", "T03", "Prof. A. Kulkarni", 3, False, 1, "113B", False],
        ["2026-ODD", "CSD", 3, "A", "CS301L", "DSA Lab", "T01", "Prof. R. Verma", 2, True, 2, "PL1-LAB", True],
        ["2026-ODD", "CSD", 3, "B", "CS301L", "DSA Lab", "T02", "Prof. S. Nair", 2, True, 2, "PL2-LAB", True],
        ["2026-ODD", "CSD", 3, "A", "CS302L", "OS & Python Lab", "T03", "Prof. A. Kulkarni", 2, True, 2, "CC-LAB", True],
        ["2026-ODD", "CSD", 3, "B", "CS302L", "OS & Python Lab", "T03", "Prof. A. Kulkarni", 2, True, 2, "DCD-LAB", True],
    ]
    for r in sample_allocs:
        ws_alloc.append(r)

    ws_rooms = wb.create_sheet("rooms")
    ws_rooms.append(["room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"])
    for r in [
        ["LT2", "LECTURE", True, False, 140, True],
        ["004", "CLASSROOM", True, False, 70, True],
        ["105", "CLASSROOM", True, False, 70, True],
        ["113A", "CLASSROOM", True, False, 70, True],
        ["113B", "CLASSROOM", True, False, 70, True],
        ["PL1-LAB", "LAB", False, True, 35, True],
        ["PL2-LAB", "BOTH", True, True, 40, True],
        ["DCD-LAB", "BOTH", True, True, 35, True],
        ["CC-LAB", "LAB", False, True, 40, True],
    ]:
        ws_rooms.append(r)

    ws_const = wb.create_sheet("constraints")
    ws_const.append([
        "rule_id", "session", "branch", "semester", "section", "subject_code",
        "rule_type", "allowed_days", "time_range", "strength", "notes",
    ])
    for r in [
        ["R1", "2026-ODD", "CSD", 3, "A", "CS301", "PIN_DAY_AND_TIME", "MON", "10:00-12:00", "HARD", "DSA on Mon 10 to 12"],
        ["R2", "2026-ODD", "CSD", 3, "B", "CS301", "PIN_DAYS", "MON/THU/FRI", "NONE", "HARD", "DSA only Mon Thu Fri"],
        ["R3", "2026-ODD", "CSD", 3, "A", "CS302", "PIN_TIME", "NONE", "14:00-16:00", "SOFT", "OS afternoon preferred"],
        ["R4", "2026-ODD", "CSD", 3, "A", "CS301L", "AUTO", "NONE", "NONE", "SOFT", "Default solver behavior"],
        ["R5", "2026-ODD", "ALL", "ALL", "ALL", "ALL", "BLOCK_SLOTS", "MON/TUE/WED/THU/FRI", "13:00-14:00", "HARD", "Lunch break"],
    ]:
        ws_const.append(r)

    ws_teach = wb.create_sheet("teachers")
    ws_teach.append([
        "teacher_id", "name", "department", "max_per_day",
        "session", "day", "blocked_time_range", "strength", "reason",
    ])
    for r in [
        ["T01", "Prof. R. Verma", "CSD", 5, "2026-ODD", "WED", "15:00-18:00", "SOFT", "Departmental meeting"],
        ["T02", "Prof. S. Nair", "CSD", 5, "", "", "", "", ""],
        ["T03", "Prof. A. Kulkarni", "CSD", 5, "", "", "", "", ""],
        ["T04", "Dr. M. Joshi", "CSE", 5, "2026-ODD", "FRI", "10:00-18:00", "HARD", "External/research duty"],
    ]:
        ws_teach.append(r)

    for ws in wb.worksheets:
        for col_idx in range(1, ws.max_column + 1):
            c = ws.cell(row=1, column=col_idx)
            c.fill = HEADER_FILL
            c.font = HEADER_FONT
        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(max_len + 4, 42)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ==============================================================================
# 4-FILE TEACHER WORKFLOW: SEPARATE TEMPLATES, STRICT VALIDATION & PREVIEW SYNC
# ==============================================================================

ALLOWED_CONSTRAINT_RULE_TYPES = {
    "AUTO",
    "PIN_DAY",
    "PIN_DAYS",
    "PIN_TIME",
    "PIN_DAY_AND_TIME",
    "BLOCK_SLOTS",
}


def _style_and_autosize_ws(ws):
    for col_idx in range(1, ws.max_column + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = HEADER_FILL
        c.font = HEADER_FONT
    for col in ws.columns:
        max_len = max((len(str(c.value or "")) for c in col), default=12)
        ws.column_dimensions[col[0].column_letter].width = min(max(max_len + 4, 14), 44)


def _add_dropdown(ws, col_letter: str, formula_list: str, max_row: int = 300):
    dv = DataValidation(type="list", formula1=f'"{formula_list}"', allow_blank=True)
    dv.error = f"Select a valid value from: {formula_list}"
    dv.errorTitle = "Invalid Dropdown Value"
    ws.add_data_validation(dv)
    dv.add(f"{col_letter}2:{col_letter}{max_row}")


def _strict_bool(val: Any, field_name: str, default: Optional[bool] = None) -> bool:
    if val is None or (isinstance(val, float) and pd.isna(val)) or str(val).strip() == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} must be TRUE or FALSE.")
    if isinstance(val, bool):
        return val
    txt = str(val).strip().upper()
    if txt in ("TRUE", "1", "YES", "Y"):
        return True
    if txt in ("FALSE", "0", "NO", "N"):
        return False
    raise ValueError(f"Invalid boolean '{val}' for {field_name} (expected TRUE or FALSE).")


def _strict_int(val: Any, field_name: str, default: Optional[int] = None) -> int:
    if val is None or (isinstance(val, float) and pd.isna(val)) or str(val).strip() == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} must be a whole number.")
    try:
        f = float(str(val).strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer '{val}' for {field_name}.") from exc
    if not f.is_integer():
        raise ValueError(f"{field_name} must be a whole integer (got '{val}').")
    return int(f)


def _short_days_str(days_list: List[str]) -> str:
    return ";".join(SHORT_DAY_MAP.get(d, d[:3]).upper() for d in (days_list or []))


def build_template_01_allocations(branch: str, semester: int) -> bytes:
    """Builds 01_allocations.xlsx pre-filled from DB for (branch, semester)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "allocations"
    headers = [
        "section",
        "subject_code",
        "subject_name",
        "teacher_id",
        "teacher_name",
        "weekly_slots",
        "is_lab",
        "duration_slots",
        "preferred_room",
        "paired_section_sync",
    ]
    ws.append(headers)

    entries = list(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .select_related("subject", "teacher", "lab_instructor", "room")
        .order_by("section", "subject__type", "subject__code")
    )
    if entries:
        for e in entries:
            eff_t = e.effective_teacher
            is_lab = e.subject.type == "LAB"
            ws.append([
                e.section,
                e.subject.code,
                e.subject.name,
                eff_t.teacher_code if eff_t else "",
                eff_t.name if eff_t else "",
                int(e.effective_hours),
                "TRUE" if is_lab else "FALSE",
                int(e.session_block_hours),
                e.room.room_name if e.room else (e.subject.preferred_room.room_name if e.subject.preferred_room else ""),
                "TRUE" if e.paired_section_sync else "FALSE",
            ])
    else:
        subjects = list(
            Subject.objects.filter(branch__name=branch, semester_id=int(semester))
            .select_related("preferred_room")
            .order_by("type", "code")
        )
        for sec in ("A", "B"):
            for s in subjects:
                is_lab = s.type == "LAB"
                dur = max(2, s.session_duration) if is_lab else max(1, s.session_duration)
                ws.append([
                    sec,
                    s.code,
                    s.name,
                    "",
                    "",
                    int(s.weekly_lectures),
                    "TRUE" if is_lab else "FALSE",
                    int(dur),
                    s.preferred_room.room_name if s.preferred_room else "",
                    "TRUE" if is_lab else "FALSE",
                ])

    _add_dropdown(ws, "A", "A,B,ALL")
    _add_dropdown(ws, "G", "TRUE,FALSE")
    _add_dropdown(ws, "J", "TRUE,FALSE")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_02_constraints(branch: str, semester: int) -> bytes:
    """Builds 02_constraints.xlsx pre-filled from active PolicyVersion rules."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "constraints"
    headers = [
        "rule_id",
        "section",
        "subject_code",
        "rule_type",
        "allowed_days",
        "time_range",
        "strength",
        "notes",
    ]
    ws.append(headers)

    pv = ensure_default_policy_version()
    rules = list(
        SchedulingRule.objects.filter(
            policy_version=pv,
            is_active=True,
        )
        .exclude(rule_type="BLOCK_TEACHER")
        .order_by("rule_code", "id")
    )
    matched = [
        r for r in rules
        if (r.branch.upper() in ("ALL", branch.upper()))
        and (r.semester is None or int(r.semester) == int(semester))
    ]
    if matched:
        for idx, r in enumerate(matched, start=1):
            ws.append([
                r.rule_code or f"R{idx}",
                r.section or "ALL",
                r.subject_code or "ALL",
                r.rule_type,
                _short_days_str(r.allowed_days),
                r.time_range or "",
                r.strength or "HARD",
                r.notes or "",
            ])
    else:
        ws.append([
            "R1",
            "ALL",
            "ALL",
            "BLOCK_SLOTS",
            "MON;TUE;WED;THU;FRI",
            "13:00-14:00",
            "HARD",
            "Lunch break",
        ])

    _add_dropdown(ws, "B", "A,B,ALL")
    _add_dropdown(ws, "D", "AUTO,PIN_DAYS,PIN_TIME,PIN_DAY_AND_TIME,BLOCK_SLOTS")
    _add_dropdown(ws, "G", "HARD,SOFT")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_03_teachers_availability(branch: str, semester: int) -> bytes:
    """Builds 03_teachers_availability.xlsx pre-filled with DB teacher_id + availability."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "teachers_availability"
    headers = [
        "teacher_id",
        "teacher_name",
        "day",
        "blocked_time_range",
        "strength",
        "reason",
    ]
    ws.append(headers)

    pv = ensure_default_policy_version()
    blk_rules = list(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv, is_active=True, rule_type="BLOCK_TEACHER", teacher__isnull=False)
        .order_by("teacher__teacher_code", "teacher__name")
    )
    seen_tids = set()
    for r in blk_rules:
        seen_tids.add(r.teacher_id)
        ws.append([
            r.teacher.teacher_code,
            r.teacher.name,
            _short_days_str(r.allowed_days),
            r.time_range or "10:00-18:00",
            r.strength or "HARD",
            r.notes or "Unavailable",
        ])

    # Also include Teachers assigned to this branch/semester or department with blank day/time
    assigned_tids = set(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .values_list("teacher_id", flat=True)
    ) | set(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .values_list("lab_instructor_id", flat=True)
    )
    dept_teachers = list(Teacher.objects.filter(department__iexact=branch).order_by("teacher_code", "name"))
    extra_teachers = list(Teacher.objects.filter(id__in=[t for t in assigned_tids if t]).order_by("teacher_code", "name"))
    listed = {t.id: t for t in dept_teachers + extra_teachers}
    for tid, t in listed.items():
        if tid in seen_tids:
            continue
        ws.append([t.teacher_code, t.name, "", "", "HARD", ""])

    _add_dropdown(ws, "C", "MON,TUE,WED,THU,FRI,SAT")
    _add_dropdown(ws, "E", "HARD,SOFT")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_template_04_rooms() -> bytes:
    """Builds 04_rooms.xlsx pre-filled from DB rooms."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "rooms"
    headers = [
        "room_code",
        "room_type",
        "can_host_theory",
        "can_host_lab",
        "capacity",
        "active",
    ]
    ws.append(headers)

    for r in Room.objects.all().order_by("room_type", "room_name"):
        disp_type = "LECTURE" if (r.room_type == "THEORY" and r.capacity >= 100) else ("CLASSROOM" if r.room_type == "THEORY" else r.room_type)
        ws.append([
            r.room_name,
            disp_type,
            "TRUE" if r.can_host_theory else "FALSE",
            "TRUE" if r.can_host_lab else "FALSE",
            int(r.capacity),
            "TRUE" if r.is_active else "FALSE",
        ])

    _add_dropdown(ws, "B", "LECTURE,CLASSROOM,THEORY,LAB,BOTH")
    _add_dropdown(ws, "C", "TRUE,FALSE")
    _add_dropdown(ws, "D", "TRUE,FALSE")
    _add_dropdown(ws, "F", "TRUE,FALSE")
    _style_and_autosize_ws(ws)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _read_single_sheet_records(file_bytes: bytes, filename: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    fname = (filename or "").lower()
    if fname.endswith(".csv"):
        df = pd.read_csv(io.BytesIO(file_bytes))
    else:
        df = pd.read_excel(io.BytesIO(file_bytes), sheet_name=0, engine="openpyxl")
    cols = [str(c).strip().lower().replace(" ", "_") for c in df.columns]
    return cols, _df_records(df)


def build_preview_workspace_from_db(branch: str, semester: int) -> Dict[str, Any]:
    """Loads current DB state for (branch, semester) into the editable Preview workspace structure."""
    settings_obj = ScheduleSettings.get_solo()
    pv = ensure_default_policy_version()

    rooms = [
        {
            "row_num": idx,
            "room_code": r.room_name,
            "room_type": r.room_type,
            "can_host_theory": bool(r.can_host_theory),
            "can_host_lab": bool(r.can_host_lab),
            "capacity": int(r.capacity),
            "active": bool(r.is_active),
        }
        for idx, r in enumerate(Room.objects.all().order_by("room_type", "room_name"), start=1)
    ]

    allocations = []
    entries = list(
        TimetableEntry.objects.filter(branch=branch, semester=int(semester))
        .select_related("subject", "teacher", "lab_instructor", "room", "subject__preferred_room")
        .order_by("section", "subject__type", "subject__code")
    )
    if entries:
        for idx, e in enumerate(entries, start=1):
            eff_t = e.effective_teacher
            allocations.append({
                "row_num": idx,
                "section": e.section,
                "subject_code": e.subject.code,
                "subject_name": e.subject.name,
                "subject_type": e.subject.type,
                "is_nec": bool(e.is_nec_entry),
                "teacher_id": eff_t.teacher_code if eff_t else "",
                "teacher_name": eff_t.name if eff_t else "Activity Based (NEC)",
                "weekly_slots": int(e.effective_hours),
                "is_lab": bool(e.subject.type == "LAB"),
                "duration_slots": int(e.session_block_hours),
                "preferred_room": e.room.room_name if e.room else (e.subject.preferred_room.room_name if e.subject.preferred_room else ""),
                "paired_section_sync": bool(e.paired_section_sync),
            })
    else:
        subjs = list(
            Subject.objects.filter(branch__name=branch, semester_id=int(semester))
            .select_related("preferred_room")
            .order_by("type", "code")
        )
        r_idx = 1
        for sec in ("A", "B"):
            for s in subjs:
                is_lab = s.type == "LAB"
                allocations.append({
                    "row_num": r_idx,
                    "section": sec,
                    "subject_code": s.code,
                    "subject_name": s.name,
                    "subject_type": s.type,
                    "is_nec": bool(s.is_nec),
                    "teacher_id": "",
                    "teacher_name": "Activity Based (NEC)" if s.is_nec else "",
                    "weekly_slots": int(s.weekly_lectures),
                    "is_lab": is_lab,
                    "duration_slots": int(max(2, s.session_duration) if is_lab else max(1, s.session_duration)),
                    "preferred_room": s.preferred_room.room_name if s.preferred_room else "",
                    "paired_section_sync": is_lab,
                })
                r_idx += 1

    constraints = []
    other_policy_rules = []
    for idx, r in enumerate(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv)
        .exclude(rule_type="BLOCK_TEACHER")
        .order_by("rule_code", "id"),
        start=1,
    ):
        matches_scope = (
            r.branch.upper() in ("ALL", branch.upper())
            and (r.semester is None or int(r.semester) == int(semester))
        )
        item = {
            "id": r.id,
            "row_num": idx,
            "rule_id": r.rule_code or f"R{r.id}",
            "branch": r.branch,
            "semester": r.semester,
            "section": r.section or "ALL",
            "subject_code": r.subject_code or "ALL",
            "rule_type": r.rule_type,
            "allowed_days": _short_days_str(r.allowed_days),
            "time_range": r.time_range or "",
            "strength": r.strength or "HARD",
            "notes": r.notes or "",
            "is_active": bool(r.is_active),
        }
        if matches_scope:
            constraints.append(item)
        else:
            other_policy_rules.append(item)

    teacher_availability = []
    for idx, r in enumerate(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv, rule_type="BLOCK_TEACHER", teacher__isnull=False)
        .order_by("teacher__teacher_code", "id"),
        start=1,
    ):
        teacher_availability.append({
            "id": r.id,
            "row_num": idx,
            "teacher_id": r.teacher.teacher_code,
            "teacher_name": r.teacher.name,
            "day": _short_days_str(r.allowed_days),
            "blocked_time_range": r.time_range or "",
            "strength": r.strength or "HARD",
            "reason": r.notes or "",
            "is_active": bool(r.is_active),
        })

    return {
        "branch": branch,
        "semester": int(semester),
        "policy_version": pv,
        "section_size": int(settings_obj.section_size),
        "lab_batch_size": int(settings_obj.lab_batch_size),
        "max_labs_per_day": int(settings_obj.max_labs_per_day),
        "include_saturday": bool(settings_obj.include_saturday),
        "allocations": allocations,
        "constraints": constraints,
        "teacher_availability": teacher_availability,
        "rooms": rooms,
        "other_policy_rules": other_policy_rules,
    }


def validate_four_templates(
    branch: str,
    semester: int,
    files_dict: Dict[str, Optional[Tuple[bytes, str]]],
    base_workspace: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Validates any combination of the 4 uploaded teacher templates
    (01_allocations, 02_constraints, 03_teachers_availability, 04_rooms)
    strictly against DB entities & format rules without saving partial data.
    """
    workspace = base_workspace if base_workspace is not None else build_preview_workspace_from_db(branch, semester)
    errors: List[str] = []

    db_teachers_by_code = {
        t.teacher_code.strip().upper(): t
        for t in Teacher.objects.all()
        if t.teacher_code
    }
    db_subjects_scope = {
        s.code.strip().upper(): s
        for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))
    }
    db_subjects_any = {
        s.code.strip().upper(): s
        for s in Subject.objects.filter(semester_id=int(semester))
    }
    section_size = int(workspace.get("section_size") or 60)
    lab_batch_size = int(workspace.get("lab_batch_size") or 35)

    # --- 1. Validate 04_rooms.xlsx (first so allocations can cross-check rooms) ---
    if files_dict.get("rooms"):
        fbytes, fname = files_dict["rooms"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[04_rooms.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_rooms = []
            seen_codes = set()
            for idx, row in enumerate(rows, start=2):
                code = _clean_str(row.get("room_code"))
                raw_type = _clean_str(row.get("room_type"))
                row_errs = []
                if not code:
                    row_errs.append("Missing room_code.")
                elif code.upper() in seen_codes:
                    row_errs.append(f"Duplicate room_code '{code}'.")
                seen_codes.add(code.upper())

                try:
                    can_th = _strict_bool(row.get("can_host_theory"), "can_host_theory")
                except ValueError as exc:
                    can_th = True
                    row_errs.append(str(exc))
                try:
                    can_lab = _strict_bool(row.get("can_host_lab"), "can_host_lab")
                except ValueError as exc:
                    can_lab = False
                    row_errs.append(str(exc))
                try:
                    active = _strict_bool(row.get("active"), "active")
                except ValueError as exc:
                    active = True
                    row_errs.append(str(exc))
                try:
                    cap = _strict_int(row.get("capacity"), "capacity")
                    if cap <= 0:
                        row_errs.append("capacity must be > 0.")
                except ValueError as exc:
                    cap = 60
                    row_errs.append(str(exc))
                try:
                    norm_type, norm_th, norm_lab = _normalize_room_type(raw_type, can_th, can_lab)
                except ValueError as exc:
                    norm_type, norm_th, norm_lab = "THEORY", can_th, can_lab
                    row_errs.append(str(exc))

                if row_errs:
                    errors.append(f"[04_rooms.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_rooms.append({
                        "row_num": idx,
                        "room_code": code,
                        "room_type": norm_type,
                        "can_host_theory": norm_th,
                        "can_host_lab": norm_lab,
                        "capacity": cap,
                        "active": active,
                    })
            if not any(e.startswith("[04_rooms.xlsx]") for e in errors):
                workspace["rooms"] = parsed_rooms

    room_map = {r["room_code"].upper(): r for r in workspace["rooms"]}

    # --- 2. Validate 03_teachers_availability.xlsx ---
    if files_dict.get("teachers"):
        fbytes, fname = files_dict["teachers"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"teacher_id", "teacher_name", "day", "blocked_time_range", "strength", "reason"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[03_teachers_availability.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_unavail = []
            for idx, row in enumerate(rows, start=2):
                tid = _clean_str(row.get("teacher_id"))
                day_str = _clean_str(row.get("day"))
                brange = _clean_str(row.get("blocked_time_range"))
                strength = (_clean_str(row.get("strength")) or "HARD").upper()
                reason = _clean_str(row.get("reason") or "Unavailable")
                row_errs = []

                if not tid:
                    row_errs.append("Missing teacher_id.")
                    t_obj = None
                else:
                    t_obj = db_teachers_by_code.get(tid.upper())
                    if not t_obj:
                        row_errs.append(f"Unknown teacher_id '{tid}' — not found in database (matching uses teacher_id only).")

                # Skip empty availability placeholder rows if teacher_id is valid and day + time are blank
                if not day_str and not brange:
                    if row_errs:
                        errors.append(f"[03_teachers_availability.xlsx] Row {idx}: {'; '.join(row_errs)}")
                    continue

                try:
                    days_parsed = parse_days_input(day_str)
                    if not days_parsed:
                        row_errs.append("day is required when blocked_time_range is provided.")
                except ValueError as exc:
                    row_errs.append(str(exc))

                try:
                    slots_parsed, _ = parse_time_range_to_slot_indices(brange)
                    if not slots_parsed:
                        row_errs.append("blocked_time_range must cover at least one teaching slot (10:00–18:00).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                if strength not in ("HARD", "SOFT"):
                    row_errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")

                if row_errs:
                    errors.append(f"[03_teachers_availability.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_unavail.append({
                        "row_num": idx,
                        "teacher_id": t_obj.teacher_code,
                        "teacher_name": t_obj.name,
                        "day": day_str,
                        "blocked_time_range": brange,
                        "strength": strength,
                        "reason": reason,
                        "is_active": True,
                    })
            if not any(e.startswith("[03_teachers_availability.xlsx]") for e in errors):
                workspace["teacher_availability"] = parsed_unavail

    # --- 3. Validate 01_allocations.xlsx ---
    if files_dict.get("allocations"):
        fbytes, fname = files_dict["allocations"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {
            "section", "subject_code", "subject_name", "teacher_id", "teacher_name",
            "weekly_slots", "is_lab", "duration_slots", "preferred_room", "paired_section_sync",
        }
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[01_allocations.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_allocs = []
            seen_sec_subj = set()
            for idx, row in enumerate(rows, start=2):
                sec = _clean_str(row.get("section")).upper()
                scode = _clean_str(row.get("subject_code"))
                sname = _clean_str(row.get("subject_name"))
                tid = _clean_str(row.get("teacher_id"))
                pref_room = _clean_str(row.get("preferred_room"))
                row_errs = []

                if sec not in ("A", "B", "ALL"):
                    row_errs.append(f"Invalid section '{row.get('section')}' (dropdown must be A, B, or ALL).")

                subj_obj = db_subjects_scope.get(scode.upper()) or db_subjects_any.get(scode.upper())
                if not scode:
                    row_errs.append("Missing subject_code.")
                elif not subj_obj:
                    row_errs.append(f"subject_code '{scode}' does not exist in database for Semester {semester}.")

                try:
                    is_lab = _strict_bool(row.get("is_lab"), "is_lab")
                except ValueError as exc:
                    is_lab = False
                    row_errs.append(str(exc))

                try:
                    paired_sync = _strict_bool(row.get("paired_section_sync"), "paired_section_sync", default=is_lab)
                except ValueError as exc:
                    paired_sync = False
                    row_errs.append(str(exc))

                try:
                    w_slots = _strict_int(row.get("weekly_slots"), "weekly_slots")
                    if w_slots <= 0:
                        row_errs.append("weekly_slots must be > 0.")
                except ValueError as exc:
                    w_slots = 0
                    row_errs.append(str(exc))

                try:
                    d_slots = _strict_int(row.get("duration_slots"), "duration_slots")
                    if d_slots not in (1, 2):
                        row_errs.append("duration_slots must be 1 or 2.")
                except ValueError as exc:
                    d_slots = 1
                    row_errs.append(str(exc))

                # Consistency of weekly_slots and duration_slots with is_lab
                if is_lab:
                    if d_slots != 2:
                        row_errs.append("is_lab=TRUE requires duration_slots=2.")
                    elif w_slots > 0 and w_slots % 2 != 0:
                        row_errs.append(f"is_lab=TRUE requires even weekly_slots (got {w_slots}).")
                else:
                    if d_slots == 2 and not (subj_obj and subj_obj.type == "PROJECT_WORKSHOP"):
                        row_errs.append("is_lab=FALSE non-project Theory subject requires duration_slots=1.")
                    elif w_slots > 0 and d_slots > 0 and w_slots % d_slots != 0:
                        row_errs.append("weekly_slots must be a multiple of duration_slots.")

                is_nec = bool(
                    (subj_obj and subj_obj.is_nec)
                    or "NEC" in scode.upper()
                    or "NEC" in sname.upper()
                )
                t_obj = None
                if tid:
                    t_obj = db_teachers_by_code.get(tid.upper())
                    if not t_obj:
                        row_errs.append(f"Unknown teacher_id '{tid}' — not found in database (matching uses teacher_id only).")
                elif not is_nec:
                    row_errs.append("teacher_id is required for non-NEC allocations.")

                if pref_room:
                    rm_info = room_map.get(pref_room.upper())
                    if not rm_info:
                        row_errs.append(f"Unknown room_code '{pref_room}' (not found in 04_rooms or database).")
                    else:
                        if not rm_info["active"]:
                            row_errs.append(f"Preferred room '{pref_room}' is inactive (active=FALSE).")
                        if is_lab and not rm_info["can_host_lab"]:
                            row_errs.append(f"Room '{pref_room}' cannot host LAB sessions (can_host_lab=FALSE).")
                        elif not is_lab and d_slots == 1 and not rm_info["can_host_theory"]:
                            row_errs.append(f"Room '{pref_room}' cannot host THEORY sessions (can_host_theory=FALSE).")
                        req_cap = lab_batch_size if (is_lab or (subj_obj and subj_obj.type == "PROJECT_WORKSHOP")) else section_size
                        if rm_info["capacity"] < req_cap:
                            row_errs.append(f"Room '{pref_room}' capacity ({rm_info['capacity']}) < required size ({req_cap}).")

                key = (sec, scode.upper())
                if key in seen_sec_subj:
                    row_errs.append(f"Duplicate allocation for Section '{sec}' and subject_code '{scode}'.")
                seen_sec_subj.add(key)

                if row_errs:
                    errors.append(f"[01_allocations.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_allocs.append({
                        "row_num": idx,
                        "section": sec,
                        "subject_code": subj_obj.code,
                        "subject_name": sname or subj_obj.name,
                        "subject_type": "LAB" if is_lab else (subj_obj.type if subj_obj else "THEORY"),
                        "is_nec": is_nec,
                        "teacher_id": t_obj.teacher_code if t_obj else "",
                        "teacher_name": t_obj.name if t_obj else "Activity Based (NEC)",
                        "weekly_slots": w_slots,
                        "is_lab": is_lab,
                        "duration_slots": d_slots,
                        "preferred_room": pref_room,
                        "paired_section_sync": paired_sync,
                    })
            if not any(e.startswith("[01_allocations.xlsx]") for e in errors):
                workspace["allocations"] = parsed_allocs

    alloc_subject_codes = {a["subject_code"].upper() for a in workspace["allocations"]}

    # --- 4. Validate 02_constraints.xlsx ---
    if files_dict.get("constraints"):
        fbytes, fname = files_dict["constraints"]
        cols, rows = _read_single_sheet_records(fbytes, fname)
        req_cols = {"rule_id", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"}
        missing = sorted(req_cols - set(cols))
        if missing:
            errors.append(f"[02_constraints.xlsx] Row 1: Missing required column(s): {', '.join(missing)}.")
        else:
            parsed_consts = []
            for idx, row in enumerate(rows, start=2):
                rid = _clean_str(row.get("rule_id") or f"R{idx-1}")
                sec = (_clean_str(row.get("section")) or "ALL").upper()
                scode = _clean_str(row.get("subject_code") or "ALL")
                rtype = _clean_str(row.get("rule_type")).upper()
                days_raw = _clean_str(row.get("allowed_days"))
                trange = _clean_str(row.get("time_range"))
                strength = _clean_str(row.get("strength")).upper()
                notes = _clean_str(row.get("notes"))
                row_errs = []

                if sec not in ("A", "B", "ALL"):
                    row_errs.append(f"Invalid section '{row.get('section')}' (expected A, B, or ALL).")
                if rtype not in ALLOWED_CONSTRAINT_RULE_TYPES:
                    row_errs.append(f"Invalid rule_type '{rtype}' (expected AUTO, PIN_DAYS, PIN_TIME, PIN_DAY_AND_TIME, or BLOCK_SLOTS).")
                norm_rtype = "PIN_DAYS" if rtype == "PIN_DAY" else rtype

                if scode.upper() != "ALL" and scode.upper() not in alloc_subject_codes and scode.upper() not in db_subjects_scope:
                    row_errs.append(f"Unknown subject_code '{scode}' (not in 01_allocations or Semester {semester} subjects).")

                if norm_rtype == "AUTO":
                    strength = strength or "SOFT"
                elif strength not in ("HARD", "SOFT"):
                    row_errs.append(f"Invalid strength '{strength}' (expected HARD or SOFT).")

                try:
                    parsed_days = parse_days_input(days_raw)
                    if norm_rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not parsed_days:
                        row_errs.append(f"{norm_rtype} requires allowed_days (e.g. MON;THU;FRI).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                try:
                    slots_parsed, touches_lunch = parse_time_range_to_slot_indices(trange)
                    if norm_rtype in ("PIN_TIME", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not trange:
                        row_errs.append(f"{norm_rtype} requires time_range (e.g. 10:00-12:00).")
                    elif norm_rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and strength == "HARD" and touches_lunch and not slots_parsed:
                        row_errs.append(f"Pinned time '{trange}' overlaps Lunch Break (13:00-14:00).")
                except ValueError as exc:
                    row_errs.append(str(exc))

                if row_errs:
                    errors.append(f"[02_constraints.xlsx] Row {idx}: {'; '.join(row_errs)}")
                else:
                    parsed_consts.append({
                        "row_num": idx,
                        "rule_id": rid,
                        "branch": "ALL" if scode.upper() == "ALL" else branch,
                        "semester": None if scode.upper() == "ALL" else int(semester),
                        "section": sec,
                        "subject_code": scode,
                        "rule_type": norm_rtype,
                        "allowed_days": days_raw if days_raw.upper() != "NONE" else "",
                        "time_range": trange if trange.upper() != "NONE" else "",
                        "strength": strength,
                        "notes": notes,
                        "is_active": True,
                    })
            if not any(e.startswith("[02_constraints.xlsx]") for e in errors):
                workspace["constraints"] = parsed_consts

    return {
        "is_valid": len(errors) == 0,
        "errors": errors,
        "workspace": workspace,
    }


def validate_preview_workspace(branch: str, semester: int, workspace: Dict[str, Any]) -> List[str]:
    """Re-validates all inline edits inside the Preview & Edit workspace before committing."""
    errors: List[str] = []
    db_teachers = {t.teacher_code.strip().upper(): t for t in Teacher.objects.all() if t.teacher_code}
    db_subjs = {s.code.strip().upper(): s for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))}
    db_subjs_any = {s.code.strip().upper(): s for s in Subject.objects.filter(semester_id=int(semester))}

    sec_size = int(workspace.get("section_size") or 60)
    lab_size = int(workspace.get("lab_batch_size") or 35)
    if sec_size <= 0 or lab_size <= 0:
        errors.append("[Sections] Section size and lab batch size must be positive integers.")

    room_map = {}
    for idx, r in enumerate(workspace.get("rooms", []), start=1):
        code = _clean_str(r.get("room_code"))
        if not code:
            errors.append(f"[Rooms] Row {idx}: Missing room_code.")
            continue
        cap = int(r.get("capacity") or 0)
        if cap <= 0:
            errors.append(f"[Rooms] Row {idx} ({code}): capacity must be > 0.")
        room_map[code.upper()] = r

    alloc_codes = set()
    seen_alloc = set()
    for idx, a in enumerate(workspace.get("allocations", []), start=1):
        sec = _clean_str(a.get("section")).upper()
        scode = _clean_str(a.get("subject_code"))
        tid = _clean_str(a.get("teacher_id"))
        is_lab = bool(a.get("is_lab"))
        w = int(a.get("weekly_slots") or 0)
        d = int(a.get("duration_slots") or 1)
        pref = _clean_str(a.get("preferred_room"))

        if sec not in ("A", "B", "ALL"):
            errors.append(f"[Allocations] Row {idx}: Invalid section '{sec}'.")
        subj = db_subjs.get(scode.upper()) or db_subjs_any.get(scode.upper())
        if not subj:
            errors.append(f"[Allocations] Row {idx}: Unknown subject_code '{scode}'.")
        else:
            alloc_codes.add(subj.code.upper())

        is_nec = bool(a.get("is_nec") or (subj and subj.is_nec) or "NEC" in scode.upper())
        if tid:
            t_obj = db_teachers.get(tid.upper())
            if not t_obj:
                errors.append(f"[Allocations] Row {idx}: Unknown teacher_id '{tid}'.")
            else:
                a["teacher_name"] = t_obj.name
        elif not is_nec:
            errors.append(f"[Allocations] Row {idx} ({scode}): teacher_id is required for non-NEC subjects.")

        if w <= 0 or d not in (1, 2):
            errors.append(f"[Allocations] Row {idx} ({scode}): Invalid weekly_slots ({w}) or duration_slots ({d}).")
        elif is_lab and (d != 2 or w % 2 != 0):
            errors.append(f"[Allocations] Row {idx} ({scode}): Lab requires duration_slots=2 and even weekly_slots.")

        if pref:
            rm = room_map.get(pref.upper())
            if not rm:
                errors.append(f"[Allocations] Row {idx} ({scode}): Unknown preferred_room '{pref}'.")
            elif not rm.get("active", True):
                errors.append(f"[Allocations] Row {idx} ({scode}): Preferred room '{pref}' is inactive.")
            elif is_lab and not rm.get("can_host_lab"):
                errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' cannot host LAB.")
            elif not is_lab and d == 1 and not rm.get("can_host_theory"):
                errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' cannot host THEORY.")
            else:
                req_cap = lab_size if is_lab else sec_size
                if int(rm.get("capacity", 0)) < req_cap:
                    errors.append(f"[Allocations] Row {idx} ({scode}): Room '{pref}' capacity ({rm.get('capacity')}) < required ({req_cap}).")

        if (sec, scode.upper()) in seen_alloc:
            errors.append(f"[Allocations] Row {idx}: Duplicate (Section {sec}, {scode}).")
        seen_alloc.add((sec, scode.upper()))

    for idx, c in enumerate(workspace.get("constraints", []), start=1):
        rtype = _clean_str(c.get("rule_type")).upper()
        rtype = "PIN_DAYS" if rtype == "PIN_DAY" else rtype
        sec = _clean_str(c.get("section") or "ALL").upper()
        scode = _clean_str(c.get("subject_code") or "ALL")
        strength = _clean_str(c.get("strength") or "HARD").upper()
        if sec not in ("A", "B", "ALL"):
            errors.append(f"[Constraints] Row {idx}: Invalid section '{sec}'.")
        if rtype not in VALID_RULE_TYPES:
            errors.append(f"[Constraints] Row {idx}: Invalid rule_type '{rtype}'.")
        if scode.upper() != "ALL" and scode.upper() not in alloc_codes and scode.upper() not in db_subjs:
            errors.append(f"[Constraints] Row {idx}: Unknown subject_code '{scode}'.")
        if strength not in ("HARD", "SOFT"):
            errors.append(f"[Constraints] Row {idx}: Invalid strength '{strength}'.")
        try:
            days_p = parse_days_input(c.get("allowed_days"))
            slots_p, lunch_t = parse_time_range_to_slot_indices(c.get("time_range"))
            if rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and strength == "HARD" and lunch_t and not slots_p:
                errors.append(f"[Constraints] Row {idx}: Pinned time overlaps Lunch Break.")
            if rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME", "BLOCK_SLOTS") and not days_p:
                errors.append(f"[Constraints] Row {idx}: allowed_days required for {rtype}.")
        except ValueError as exc:
            errors.append(f"[Constraints] Row {idx}: {exc}")

    for idx, ta in enumerate(workspace.get("teacher_availability", []), start=1):
        tid = _clean_str(ta.get("teacher_id"))
        t_obj = db_teachers.get(tid.upper())
        if not t_obj:
            errors.append(f"[Teacher Availability] Row {idx}: Unknown teacher_id '{tid}'.")
        else:
            ta["teacher_name"] = t_obj.name
        try:
            d_p = parse_days_input(ta.get("day"))
            s_p, _ = parse_time_range_to_slot_indices(ta.get("blocked_time_range"))
            if not d_p or not s_p:
                errors.append(f"[Teacher Availability] Row {idx}: Valid day and blocked_time_range are required.")
        except ValueError as exc:
            errors.append(f"[Teacher Availability] Row {idx}: {exc}")

    return errors


@transaction.atomic
def commit_preview_workspace(branch: str, semester: int, workspace: Dict[str, Any]) -> Dict[str, int]:
    """
    Atomically persists validated Preview/4-sheet workspace data for (branch, semester)
    using teacher_id strictly for matching. Zero partial writes on error.
    """
    errs = validate_preview_workspace(branch, semester, workspace)
    if errs:
        raise ValueError("\n".join(errs))

    pv = workspace.get("policy_version") or ensure_default_policy_version()
    PolicyVersion.objects.get_or_create(code=pv, defaults={"name": f"Session {pv}", "is_active": True})

    settings_obj = ScheduleSettings.get_solo()
    settings_obj.active_policy_version = pv
    settings_obj.section_size = int(workspace.get("section_size") or 60)
    settings_obj.lab_batch_size = int(workspace.get("lab_batch_size") or 35)
    settings_obj.max_labs_per_day = int(workspace.get("max_labs_per_day") or 1)
    settings_obj.include_saturday = bool(workspace.get("include_saturday", False))
    settings_obj.save()

    # 1. Rooms
    room_objs = {}
    for r in workspace.get("rooms", []):
        norm_type, can_th, can_lab = _normalize_room_type(
            r["room_type"], bool(r["can_host_theory"]), bool(r["can_host_lab"])
        )
        rm, _ = Room.objects.update_or_create(
            room_name=r["room_code"],
            defaults={
                "room_type": norm_type,
                "can_host_theory": can_th,
                "can_host_lab": can_lab,
                "capacity": int(r["capacity"]),
                "is_active": bool(r.get("active", True)),
            },
        )
        # Preserve explicit capability flags if BOTH/custom
        if rm.can_host_theory != can_th or rm.can_host_lab != can_lab:
            Room.objects.filter(pk=rm.pk).update(can_host_theory=can_th, can_host_lab=can_lab)
            rm.refresh_from_db()
        room_objs[rm.room_name.upper()] = rm
    for rm in Room.objects.all():
        room_objs.setdefault(rm.room_name.upper(), rm)

    # 2. Allocations (replace cleanly for this branch & semester)
    teachers_by_code = {t.teacher_code.strip().upper(): t for t in Teacher.objects.all() if t.teacher_code}
    subjs_by_code = {s.code.strip().upper(): s for s in Subject.objects.filter(branch__name=branch, semester_id=int(semester))}
    subjs_any = {s.code.strip().upper(): s for s in Subject.objects.filter(semester_id=int(semester))}

    BranchSemesterAssignment.objects.filter(branch=branch, semester=int(semester)).delete()
    TimetableEntry.objects.filter(branch=branch, semester=int(semester)).delete()
    ScheduleSlot.objects.filter(requirement__branch=branch, requirement__semester=int(semester)).delete()

    grouped_by_subj = defaultdict(dict)
    for a in workspace.get("allocations", []):
        subj = subjs_by_code.get(a["subject_code"].upper()) or subjs_any[a["subject_code"].upper()]
        if a.get("subject_name") and subj.name != a["subject_name"]:
            subj.name = a["subject_name"]
        subj.type = "LAB" if a.get("is_lab") else subj.type
        subj.weekly_lectures = int(a["weekly_slots"])
        subj.session_duration = int(a["duration_slots"])
        subj.is_nec = bool(a.get("is_nec", subj.is_nec))
        subj.save()

        t_obj = teachers_by_code.get(a["teacher_id"].upper()) if a.get("teacher_id") else None
        rm_obj = room_objs.get(a["preferred_room"].upper()) if a.get("preferred_room") else None
        grouped_by_subj[subj.id][a["section"]] = {
            "subj": subj,
            "teacher": t_obj,
            "room": rm_obj,
            "weekly_slots": int(a["weekly_slots"]),
            "paired_section_sync": bool(a.get("paired_section_sync", True)),
        }

    alloc_count = 0
    for _sid, sec_map in grouped_by_subj.items():
        if "ALL" in sec_map:
            d = sec_map["ALL"]
            BranchSemesterAssignment.objects.create(
                branch=branch,
                semester=int(semester),
                subject=d["subj"],
                teacher=d["teacher"],
                room=d["room"],
                room_sec_b=None if d["subj"].type == "LAB" else d["room"],
                section_scope="ALL",
                weekly_hours=d["weekly_slots"],
                session_code=pv,
                paired_section_sync=d["paired_section_sync"],
            )
            alloc_count += 2
        else:
            has_a = "A" in sec_map
            has_b = "B" in sec_map
            da = sec_map.get("A")
            db = sec_map.get("B")
            primary = da or db
            scope = "ALL" if (has_a and has_b) else ("A" if has_a else "B")
            BranchSemesterAssignment.objects.create(
                branch=branch,
                semester=int(semester),
                subject=primary["subj"],
                teacher=primary["teacher"],
                teacher_sec_b=(db["teacher"] if (da and db and db["teacher"] != da["teacher"]) else None),
                room=da["room"] if da else None,
                room_sec_b=db["room"] if db else None,
                section_scope=scope,
                weekly_hours=primary["weekly_slots"],
                session_code=pv,
                paired_section_sync=primary["paired_section_sync"],
            )
            alloc_count += len(sec_map)

    sync_branch_semester_to_sections(branch=branch, semester=int(semester))

    # 3. Constraints for this branch/semester + global ALL rules
    SchedulingRule.objects.filter(
        policy_version=pv,
        branch__in=[branch, "ALL"],
    ).filter(
        semester__in=[int(semester), None]
    ).exclude(rule_type="BLOCK_TEACHER").delete()

    rule_count = 0
    for idx, c in enumerate(workspace.get("constraints", []), start=1):
        rtype = "PIN_DAYS" if c["rule_type"].upper() == "PIN_DAY" else c["rule_type"].upper()
        scode = c.get("subject_code") or "ALL"
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code=c.get("rule_id") or f"R{idx}",
            rule_type=rtype,
            branch="ALL" if scode.upper() == "ALL" else branch,
            semester=None if scode.upper() == "ALL" else int(semester),
            section=(c.get("section") or "ALL").upper(),
            subject_code=scode,
            allowed_days=parse_days_input(c.get("allowed_days")),
            time_range=c.get("time_range") or "",
            strength=(c.get("strength") or "HARD").upper(),
            is_active=bool(c.get("is_active", True)),
            notes=c.get("notes") or "",
        )
        rule_count += 1

    # 4. Teacher Unavailability rules (BLOCK_TEACHER)
    SchedulingRule.objects.filter(policy_version=pv, rule_type="BLOCK_TEACHER").delete()
    ta_count = 0
    for idx, ta in enumerate(workspace.get("teacher_availability", []), start=1):
        t_obj = teachers_by_code.get(ta["teacher_id"].upper())
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code=f"TU{idx}",
            rule_type="BLOCK_TEACHER",
            branch="ALL",
            semester=None,
            section="ALL",
            subject_code="ALL",
            teacher=t_obj,
            allowed_days=parse_days_input(ta.get("day")),
            time_range=ta.get("blocked_time_range") or "",
            strength=(ta.get("strength") or "HARD").upper(),
            is_active=bool(ta.get("is_active", True)),
            notes=ta.get("reason") or "Teacher unavailability",
        )
        ta_count += 1

    # 5. Update Other Admin Panel Policy Rules edited inline
    if "other_policy_rules" in workspace:
        kept_ids = set()
        for orule in workspace.get("other_policy_rules", []):
            oid = orule.get("id")
            if oid:
                SchedulingRule.objects.filter(pk=oid).update(
                    rule_type=orule.get("rule_type") or "PIN_DAYS",
                    allowed_days=parse_days_input(orule.get("allowed_days")),
                    time_range=orule.get("time_range") or "",
                    strength=(orule.get("strength") or "HARD").upper(),
                    notes=orule.get("notes") or "",
                    is_active=bool(orule.get("is_active", True)),
                )
                kept_ids.add(oid)
        existing_other_ids = set(
            SchedulingRule.objects.filter(policy_version=pv)
            .exclude(rule_type="BLOCK_TEACHER")
            .exclude(branch__in=[branch, "ALL"], semester__in=[int(semester), None])
            .values_list("id", flat=True)
        )
        for del_id in existing_other_ids - kept_ids:
            SchedulingRule.objects.filter(pk=del_id).delete()

    return {
        "rooms": len(workspace.get("rooms", [])),
        "allocations": alloc_count,
        "rules": rule_count,
        "teacher_availability": ta_count,
    }
