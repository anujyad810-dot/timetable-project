import io
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
import pandas as pd
from django.db import transaction
from openpyxl.styles import Font, PatternFill

from .models import (
    Branch,
    BranchSemesterAssignment,
    PolicyVersion,
    Program,
    Room,
    ScheduleSettings,
    SchedulingRule,
    Subject,
    Teacher,
    TimetableEntry,
)
from .rule_engine import parse_days_input, parse_time_range_to_slot_indices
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
