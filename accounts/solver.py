import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from django.db import transaction
from ortools.sat.python import cp_model

from .models import Room, ScheduleSettings, ScheduleSlot, SchedulingRule, TimetableEntry
from .rule_engine import (
    compile_rules_for_entries,
    ensure_default_policy_version,
    parse_days_input,
    parse_time_range_to_slot_indices,
    rule_matches_entry,
)
from .sync import backfill_legacy_assignments
from .schedule_config import (
    DAYS_5,
    DAYS_6,
    DEFAULT_NEC_TIME_SLOT,
    DISPLAY_SLOTS,
    LAB_START_INDICES,
    LUNCH_SLOT,
    SECTION_PAIRS,
    SLOT_WEIGHTS,
    TEACHING_SLOTS,
    get_year_for_semester,
    normalize_nec_day_map,
    validate_nec_config,
)


class ScheduleValidationError(Exception):
    """Raised when the generated schedule violates one or more hard constraints."""


@dataclass
class SolveResult:
    success: bool
    status_name: str
    message: str
    scheduled_count: int = 0
    diagnostics: List[str] = field(default_factory=list)
    audit: Dict = field(default_factory=dict)
    solver_wall_time: float = 0.0


def get_active_days(include_saturday: Optional[bool] = None) -> List[str]:
    if include_saturday is None:
        include_saturday = ScheduleSettings.get_solo().include_saturday
    return list(DAYS_6 if include_saturday else DAYS_5)


def _teacher_unavailable_set(teacher) -> set:
    """Normalizes Teacher.unavailable_slots into a set of (day, time_slot) tuples."""
    blocked = set()
    raw = getattr(teacher, "unavailable_slots", None) or []
    for item in raw:
        if isinstance(item, dict):
            d, s = item.get("day"), item.get("slot")
            if d and s:
                blocked.add((d, s))
        elif isinstance(item, str) and "|" in item:
            d, s = item.split("|", 1)
            blocked.add((d.strip(), s.strip()))
    return blocked


def _required_capacity_for_entry(entry: TimetableEntry, settings_obj: ScheduleSettings) -> int:
    """Returns required room seat count for Theory vs Lab/Project entries."""
    if entry.subject.type == "LAB":
        return int(getattr(settings_obj, "lab_batch_size", 35) or 35)
    if entry.subject.type == "PROJECT_WORKSHOP":
        return int(getattr(settings_obj, "lab_batch_size", 35) or 35)
    return int(getattr(settings_obj, "section_size", 60) or 60)


def _room_matches_branch(room: Room, branch: str, allow_all: bool = False) -> bool:
    rb = (getattr(room, "branch", "ALL") or "ALL").strip().upper()
    eb = (branch or "").strip().upper()
    if rb == eb:
        return True
    return bool(allow_all and rb == "ALL")


def _eligible_rooms_for_entry(
    entry: TimetableEntry,
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
    settings_obj: Optional[ScheduleSettings] = None,
) -> Tuple[List[Room], Optional[str]]:
    """
    Enforces Strict Branch Room Ownership, Room-Type Matching, Active Status,
    and Capacity >= Section/Batch Size:
      - CSE rooms/labs are strictly isolated from CSD rooms/labs
      - Inactive rooms (is_active=False) are never eligible
      - THEORY -> branch rooms with can_host_theory=True and capacity >= section_size
      - LAB -> branch labs with can_host_lab=True and capacity >= lab_batch_size
      - PROJECT_WORKSHOP / NEC -> branch rooms (or shared ALL when preferred)
    """
    settings_obj = settings_obj or ScheduleSettings.get_solo()
    req_cap = _required_capacity_for_entry(entry, settings_obj)
    subj_type = entry.subject.type
    pinned = entry.room
    br = (entry.branch or "").strip().upper()

    if pinned:
        if not pinned.is_active:
            return [], (
                f"Inactive room conflict for {entry.branch}-{entry.semester}{entry.section} "
                f"'{entry.subject.name}': pinned room '{pinned.room_name}' is marked inactive (active=FALSE)."
            )
        if not _room_matches_branch(pinned, br, allow_all=True):
            return [], (
                f"Branch room conflict for {entry.branch}-{entry.semester}{entry.section} "
                f"'{entry.subject.name}': room '{pinned.room_name}' belongs to branch '{pinned.branch}', "
                f"not '{entry.branch}' (resources are not shared between branches)."
            )
        if pinned.capacity < req_cap:
            return [], (
                f"Room capacity conflict for {entry.branch}-{entry.semester}{entry.section} "
                f"'{entry.subject.name}': room '{pinned.room_name}' capacity ({pinned.capacity}) < required size ({req_cap})."
            )

    if subj_type == "THEORY":
        if pinned:
            if not pinned.can_host_theory:
                return [], (
                    f"Room type mismatch for {entry.branch}-{entry.semester}{entry.section} "
                    f"'{entry.subject.name}': THEORY subject cannot be hosted in LAB-only room '{pinned.room_name}'."
                )
            return [pinned], None
        sized = [
            r for r in theory_rooms
            if r.is_active and r.capacity >= req_cap and _room_matches_branch(r, br, allow_all=False)
        ]
        if not sized:
            sized = [
                r for r in theory_rooms
                if r.is_active and r.capacity >= req_cap and _room_matches_branch(r, br, allow_all=True)
            ]
        if not sized:
            return [], (
                f"Insufficient Theory room capacity for {entry.branch}-{entry.semester}{entry.section} "
                f"'{entry.subject.name}': no active {entry.branch} classroom has capacity >= {req_cap}."
            )
        return sized, None

    if subj_type == "LAB":
        if pinned:
            if not pinned.can_host_lab:
                return [], (
                    f"Room type mismatch for {entry.branch}-{entry.semester}{entry.section} "
                    f"'{entry.subject.name}': LAB subject cannot be hosted in THEORY-only room '{pinned.room_name}'."
                )
            return [pinned], None
        pref_id = entry.subject.preferred_room_id
        sized = [
            r for r in lab_rooms
            if r.is_active and r.capacity >= req_cap and (
                _room_matches_branch(r, br, allow_all=False)
                or (pref_id and r.id == pref_id and _room_matches_branch(r, br, allow_all=True))
            )
        ]
        if not sized:
            sized = [
                r for r in lab_rooms
                if r.is_active and r.capacity >= req_cap and _room_matches_branch(r, br, allow_all=True)
            ]
        if not sized:
            return [], (
                f"Insufficient Lab room capacity for {entry.branch}-{entry.semester}{entry.section} "
                f"'{entry.subject.name}': no active {entry.branch} lab has capacity >= {req_cap}."
            )
        return sized, None

    if pinned:
        return [pinned], None
    sized = [
        r for r in all_rooms
        if r.is_active and r.capacity >= req_cap and _room_matches_branch(r, br, allow_all=False)
    ]
    if not sized:
        sized = [
            r for r in all_rooms
            if r.is_active and r.capacity >= req_cap and _room_matches_branch(r, br, allow_all=True)
        ]
    return (sized if sized else all_rooms), None


def _has_teacher_clash_free_derangement(
    labs_a: List[TimetableEntry], labs_b: List[TimetableEntry]
) -> bool:
    """
    Checks whether there exists at least one weekly pairing of Section A's labs
    with Section B's labs such that in every paired slot:
      1) subj_A != subj_B, and
      2) effective_teacher(A) != effective_teacher(B).
    """
    n = len(labs_a)
    if n != len(labs_b) or n < 2:
        return False

    used_b = [False] * n

    def _bt(idx: int) -> bool:
        if idx == n:
            return True
        la = labs_a[idx]
        ta = la.effective_teacher_id
        for j, lb in enumerate(labs_b):
            if used_b[j]:
                continue
            if lb.subject_id == la.subject_id:
                continue
            if lb.effective_teacher_id == ta:
                continue
            used_b[j] = True
            if _bt(idx + 1):
                return True
            used_b[j] = False
        return False

    return _bt(0)


def _validate_paired_labs(
    entries: List[TimetableEntry],
) -> Tuple[List[Tuple[str, int, str, str, List[TimetableEntry], List[TimetableEntry]]], List[str]]:
    """
    Validates the Paired-Section Lab Rule for every (branch, semester) having
    paired sections (e.g. A and B):
      - Both sections must have identical lab subject sets,
      - At least 2 distinct lab subjects must exist so sections can run different labs simultaneously,
      - Paired lab slots must admit a teacher-clash-free alternation (or flag exact teacher conflicts).
    """
    by_sec = defaultdict(list)
    for e in entries:
        if e.subject.type == "LAB" and e.batch == "ALL" and e.effective_hours > 0 and e.paired_section_sync:
            by_sec[(e.branch, e.semester, e.section)].append(e)

    paired_groups = []
    errors: List[str] = []

    branch_sems = sorted({(b, s) for (b, s, _) in by_sec.keys()})
    for br, sem in branch_sems:
        for sec_a, sec_b in SECTION_PAIRS:
            labs_a = by_sec.get((br, sem, sec_a), [])
            labs_b = by_sec.get((br, sem, sec_b), [])
            if not labs_a and not labs_b:
                continue
            if bool(labs_a) != bool(labs_b):
                errors.append(
                    f"Paired-section lab mismatch in {br} Sem {sem}: Section {sec_a} has {len(labs_a)} lab(s) "
                    f"while Section {sec_b} has {len(labs_b)} lab(s). Both sections must share the same lab subjects."
                )
                continue

            subjs_a = {e.subject_id: e.subject.name for e in labs_a}
            subjs_b = {e.subject_id: e.subject.name for e in labs_b}
            if set(subjs_a.keys()) != set(subjs_b.keys()):
                missing_in_b = [name for sid, name in subjs_a.items() if sid not in subjs_b]
                missing_in_a = [name for sid, name in subjs_b.items() if sid not in subjs_a]
                details = []
                if missing_in_b:
                    details.append(f"Section {sec_b} is missing: {', '.join(missing_in_b)}")
                if missing_in_a:
                    details.append(f"Section {sec_a} is missing: {', '.join(missing_in_a)}")
                errors.append(
                    f"Paired-section lab mismatch in {br} Sem {sem}: {'; '.join(details)}. "
                    f"Both sections must share the same lab subjects."
                )
                continue

            if len(labs_a) < 2:
                only_name = labs_a[0].subject.name
                errors.append(
                    f"Paired-section lab impossible for {br} Sem {sem}: only 1 lab subject ('{only_name}') is defined, "
                    f"so Sections {sec_a} and {sec_b} cannot do DIFFERENT lab subjects simultaneously. "
                    f"Smallest fix: add a second 2-hour lab subject for {br} Sem {sem}."
                )
                continue

            if not _has_teacher_clash_free_derangement(labs_a, labs_b):
                shared_teachers = sorted(
                    {
                        f"{la.effective_teacher.name} ({la.subject.short_code or la.subject.name})"
                        for la in labs_a
                        for lb in labs_b
                        if la.subject_id != lb.subject_id
                        and la.effective_teacher_id == lb.effective_teacher_id
                    }
                )
                errors.append(
                    f"Paired-section lab teacher conflict in {br} Sem {sem}: same-time labs force a teacher clash "
                    f"for {', '.join(shared_teachers)}. "
                    f"Smallest fix: assign a separate lab instructor/assistant (`lab_instructor`) to Section {sec_a} or Section {sec_b}."
                )
                continue

            paired_groups.append((br, sem, sec_a, sec_b, labs_a, labs_b))

    return paired_groups, errors


def _validate_nec_entries(
    entries: List[TimetableEntry],
    days: List[str],
    nec_day_map: Dict[int, str],
    nec_slot: str,
) -> List[str]:
    """Validates NEC configuration, durations, teacher availability, and non-overlapping instructors."""
    active_years = sorted({get_year_for_semester(e.semester) for e in entries})
    errors = validate_nec_config(nec_day_map, nec_slot, days, active_years=active_years)
    if errors:
        return errors

    nec_teachers_by_year = defaultdict(list)
    for e in entries:
        eff_teacher = e.effective_teacher
        if not e.is_nec_entry:
            if eff_teacher is None:
                errors.append(
                    f"Missing teacher for {e.branch}-{e.semester}{e.section} '{e.subject.name}': "
                    "non-NEC subjects require a primary teacher."
                )
            continue
        if e.effective_hours != 1:
            errors.append(
                f"NEC duration error for {e.branch}-{e.semester}{e.section} '{e.subject.name}': "
                f"NEC must be 1 hour/week (currently {e.effective_hours})."
            )
        if eff_teacher is None:
            # Activity-based NEC: teacher is optional
            continue
        yr = get_year_for_semester(e.semester)
        nec_day = nec_day_map[yr]
        if (nec_day, nec_slot) in _teacher_unavailable_set(eff_teacher):
            errors.append(
                f"NEC teacher unavailability: '{eff_teacher.name}' is marked unavailable during "
                f"Year {yr} NEC slot ({nec_day} {nec_slot})."
            )
        nec_teachers_by_year[(yr, eff_teacher.id)].append(e)

    for (yr, _tid), group in nec_teachers_by_year.items():
        if len(group) > 1:
            tname = group[0].effective_teacher.name
            secs = ", ".join(f"{g.branch}-{g.semester}{g.section}" for g in group)
            errors.append(
                f"NEC teacher conflict for Year {yr} ({nec_day_map[yr]} {nec_slot}): '{tname}' is assigned to "
                f"multiple simultaneous NEC sections ({secs}). Smallest fix: leave NEC teacher unassigned (activity-based) or assign distinct mentors."
            )

    return errors


def diagnose_infeasibility(
    entries: List[TimetableEntry],
    days: List[str],
    max_labs_per_day: int,
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
    nec_day_map: Optional[Dict[int, str]] = None,
    nec_slot: Optional[str] = None,
) -> List[str]:
    """
    Performs structural bottleneck analysis over teachers, rooms, batches,
    NEC reservations, and paired-section labs.
    """
    issues: List[str] = []
    num_days = len(days)
    slots_per_week = num_days * len(TEACHING_SLOTS)

    if nec_day_map and nec_slot:
        issues.extend(_validate_nec_entries(entries, days, nec_day_map, nec_slot))

    _, paired_errors = _validate_paired_labs(entries)
    issues.extend(paired_errors)

    teacher_hours = defaultdict(int)
    teacher_objs = {}
    section_hours = defaultdict(int)
    section_batch_hours = defaultdict(int)
    section_labs = defaultdict(int)
    pinned_room_hours = defaultdict(int)
    room_objs = {}

    total_theory_hours = 0
    total_lab_sessions = 0

    for entry in entries:
        hours = entry.effective_hours
        if hours <= 0:
            continue

        _, room_err = _eligible_rooms_for_entry(entry, theory_rooms, lab_rooms, all_rooms)
        if room_err:
            issues.append(room_err)

        tid = entry.effective_teacher_id
        if tid is not None:
            teacher_hours[tid] += hours
            teacher_objs[tid] = entry.effective_teacher

        sec_key = (entry.branch, entry.semester, entry.section)
        if entry.batch in ("ALL", "A"):
            section_batch_hours[(sec_key, "A")] += hours
        if entry.batch in ("ALL", "B"):
            section_batch_hours[(sec_key, "B")] += hours
        section_hours[sec_key] = max(
            section_batch_hours[(sec_key, "A")],
            section_batch_hours[(sec_key, "B")],
        )

        if entry.subject.type == "LAB":
            sessions = max(1, hours // 2)
            total_lab_sessions += sessions
            if entry.batch in ("ALL", "A"):
                section_labs[(sec_key, "A")] += sessions
            if entry.batch in ("ALL", "B"):
                section_labs[(sec_key, "B")] += sessions
        elif entry.subject.type == "THEORY":
            total_theory_hours += hours

        if entry.room_id:
            pinned_room_hours[entry.room_id] += hours
            room_objs[entry.room_id] = entry.room

    for tid, hrs in teacher_hours.items():
        t = teacher_objs[tid]
        avail = slots_per_week - len(_teacher_unavailable_set(t))
        if hrs > avail:
            issues.append(
                f"Teacher overload: '{t.name}' is assigned {hrs} hrs/week, "
                f"but only {avail} slots are available."
            )

    for sec_key, hrs in section_hours.items():
        br, sem, sec = sec_key
        if hrs > slots_per_week:
            issues.append(
                f"Batch overload: {br} Sem {sem} Sec {sec} requires {hrs} hrs/week "
                f"(max {slots_per_week} slots across {num_days} days)."
            )

    # Each 2-hr lab needs at most 2 slots/day when <=5 labs, or ceil(L/days) when >5 labs.
    seen_sec_lab = set()
    for (sec_key, _sub), lab_cnt in section_labs.items():
        # A 5-day week has 2 non-overlapping lab windows/day (morning + afternoon)
        max_possible_per_day = 2
        if lab_cnt > num_days * max_possible_per_day and sec_key not in seen_sec_lab:
            seen_sec_lab.add(sec_key)
            br, sem, sec = sec_key
            issues.append(
                f"Lab limit conflict: {br} Sem {sem} Sec {sec} has {lab_cnt} lab sessions, "
                f"exceeding max {num_days * max_possible_per_day} ({max_possible_per_day}/day × {num_days} days)."
            )

    for rid, hrs in pinned_room_hours.items():
        r = room_objs[rid]
        if hrs > slots_per_week:
            issues.append(
                f"Room overload: '{r.room_name}' has {hrs} pinned hours/week (max {slots_per_week})."
            )

    theory_cap = len(theory_rooms) * slots_per_week
    if total_theory_hours > theory_cap:
        issues.append(
            f"Lecture classroom shortage: {total_theory_hours} THEORY hours needed, "
            f"but {len(theory_rooms)} classrooms only provide {theory_cap} slot-hours/week."
        )

    lab_cap = len(lab_rooms) * num_days * 2
    if total_lab_sessions > lab_cap:
        issues.append(
            f"Laboratory shortage: {total_lab_sessions} 2-hour lab sessions needed, "
            f"but {len(lab_rooms)} labs provide at most {lab_cap} non-overlapping blocks/week."
        )

    if not issues:
        top_teachers = sorted(
            ((hrs, teacher_objs[tid].name) for tid, hrs in teacher_hours.items()),
            reverse=True,
        )[:3]
        top_sections = sorted(
            ((hrs, f"{k[0]}-{k[1]}{k[2]}") for k, hrs in section_hours.items()),
            reverse=True,
        )[:3]
        issues.append(
            "Combinatorial contention prevented a zero-clash assignment under hard NEC, paired-lab, and zero-gap constraints. "
            f"Highest teacher loads: {', '.join(f'{n} ({h}h)' for h, n in top_teachers)}. "
            f"Highest section loads: {', '.join(f'{s} ({h}h)' for h, s in top_sections)}. "
            "Smallest fix: enable Saturday in Schedule Settings or balance shared lab/theory instructors."
        )

    return issues


def format_audit_report(audit: Dict) -> str:
    """Builds a clean, human-readable validation report from audit_schedule() output."""
    lines = [
        f"=== Timetable Validation Report ({audit['total_slots']} slots) ===",
        f"Overall Status: {'PASS (0 Clashes)' if audit['is_valid'] else f'FAIL ({audit['total_clashes']} Clashes)'}",
    ]
    checks = [
        ("Teacher Clashes", audit["teacher_clashes"]),
        ("Room / Lab Clashes", audit["room_clashes"]),
        ("Section Clashes", audit["section_clashes"]),
        ("Room Type Violations", audit["room_type_violations"]),
        ("Branch Room Isolation Violations", audit.get("branch_room_violations", [])),
        ("Room Capacity Violations", audit.get("capacity_violations", [])),
        ("Inactive Room Violations", audit.get("inactive_room_violations", [])),
        ("Weekly Slot Count Violations", audit.get("weekly_slot_violations", [])),
        ("Lunch Break Violations", audit["lunch_violations"]),
        ("Lab Continuity Violations", audit["lab_continuity_violations"]),
        ("Daily Lab Limit Violations", audit["daily_lab_limit_violations"]),
        ("Mid-Day Student Gaps", audit["mid_day_gaps"]),
        ("NEC Rule Violations", audit["nec_violations"]),
        ("Paired-Section Lab Violations", audit["paired_lab_violations"]),
        ("Policy Rule Violations", audit.get("rule_violations", [])),
    ]
    for label, errs in checks:
        lines.append(f"- {label}: {len(errs)}")
        for err in errs:
            lines.append(f"    * {err}")
    return "\n".join(lines)


def audit_schedule(
    slots=None,
    raise_on_error: bool = False,
    expected_entries: Optional[List[TimetableEntry]] = None,
) -> Dict:
    """
    Post-generation Automatic Validation Pass (Independent Verifier).
    Checks ALL hard constraints:
      - Zero Teacher Clashes (respecting lab_instructor when assigned)
      - Zero Room / Lab Clashes
      - Zero Batch / Section Clashes
      - Room Type Matching (Theory vs Lab) & Active Rooms Only
      - Room Capacity >= Section/Batch Size
      - Weekly Slot Counts == weekly_slots for every scheduled subject & section
      - Lunch Break Isolation (01:00 PM - 02:00 PM)
      - 2-Hour Contiguous Lab Rule (no split across break)
      - Max Labs Per Day Per Section
      - Zero Mid-Day Student Gaps (bubble constraint)
      - NEC Rule (1 hr/week, fixed distinct day per year, synchronized across branches, no overlaps)
      - Paired-Section Lab Rule (when paired_section_sync=True: same slot for A & B, different lab subjects)
      - Active HARD Policy Rules (PIN_DAY/PIN_DAYS, PIN_TIME, PIN_DAY_AND_TIME, BLOCK_SLOTS, BLOCK_TEACHER)
    """
    if slots is None:
        slots = list(
            ScheduleSlot.objects.select_related(
                "requirement",
                "requirement__subject",
                "requirement__teacher",
                "requirement__lab_instructor",
                "requirement__room",
                "assigned_room",
            ).all()
        )

    # Reconcile any pre-upgrade legacy rows / stale unpaired ScheduleSlots before solving
    backfill_legacy_assignments()

    settings_obj = ScheduleSettings.get_solo()
    max_labs_per_day = settings_obj.max_labs_per_day
    days = get_active_days(settings_obj.include_saturday)
    nec_day_map = normalize_nec_day_map(settings_obj.nec_day_by_year)
    nec_slot = settings_obj.nec_time_slot or DEFAULT_NEC_TIME_SLOT

    by_teacher = defaultdict(list)
    by_room = defaultdict(list)
    by_section = defaultdict(list)
    section_day_labs = defaultdict(set)
    section_day_busy = defaultdict(set)
    two_hour_slots_by_req_day = defaultdict(list)
    slot_counts_by_req = defaultdict(int)
    seen_reqs = {}

    # For NEC & Paired-Lab audits
    nec_slots_by_year = defaultdict(list)
    non_nec_by_year_day_slot = defaultdict(list)
    paired_lab_map = defaultdict(list)  # (branch, semester, section, day, slot) -> [ScheduleSlot]
    paired_lab_subjects = defaultdict(set)  # (branch, semester, section) -> {subject_id}

    teacher_clashes = []
    room_clashes = []
    section_clashes = []
    room_type_violations = []
    branch_room_violations = []
    capacity_violations = []
    inactive_room_violations = []
    weekly_slot_violations = []
    lunch_violations = []
    lab_continuity_violations = []
    daily_lab_limit_violations = []
    mid_day_gaps = []
    nec_violations = []
    paired_lab_violations = []
    rule_violations = []

    sub_batches_by_sec = defaultdict(set)
    for slot in slots:
        req = slot.requirement
        if req.batch and req.batch != "ALL":
            sub_batches_by_sec[(req.branch, req.semester, req.section)].add(req.batch)

    for slot in slots:
        req = slot.requirement
        seen_reqs[req.id] = req
        slot_counts_by_req[req.id] += 1
        room = slot.room_obj
        day = slot.day
        ts = slot.time_slot
        yr = get_year_for_semester(req.semester)

        if ts == LUNCH_SLOT or ts not in TEACHING_SLOTS:
            lunch_violations.append(f"{req} scheduled in invalid/lunch slot {day} {ts}")

        eff_tid = req.effective_teacher_id
        if eff_tid is not None:
            by_teacher[(eff_tid, day, ts)].append(slot)

        if room:
            by_room[(room.id, day, ts)].append(slot)
            if not _room_matches_branch(room, req.branch, allow_all=True):
                branch_room_violations.append(
                    f"Room '{room.room_name}' ({room.branch}) assigned to cross-branch class {req} on {day} {ts}"
                )
            if not room.is_active:
                inactive_room_violations.append(
                    f"Inactive room '{room.room_name}' used by {req} on {day} {ts}"
                )
            req_cap = _required_capacity_for_entry(req, settings_obj)
            if room.capacity < req_cap:
                capacity_violations.append(
                    f"Room '{room.room_name}' capacity ({room.capacity}) < required ({req_cap}) for {req} on {day} {ts}"
                )
            if req.subject.type == "THEORY" and not room.can_host_theory:
                room_type_violations.append(
                    f"THEORY '{req.subject.name}' in LAB-only room '{room.room_name}' on {day} {ts}"
                )
            elif req.subject.type == "LAB" and not room.can_host_lab:
                room_type_violations.append(
                    f"LAB '{req.subject.name}' in THEORY-only room '{room.room_name}' on {day} {ts}"
                )
        elif not req.is_nec_entry:
            room_type_violations.append(f"Missing room assignment for {req} on {day} {ts}")

        sec_key = (req.branch, req.semester, req.section)
        sec_subs = sorted(sub_batches_by_sec.get(sec_key) or {"A"})
        target_batches = sec_subs if req.batch == "ALL" else [req.batch]
        for sb in target_batches:
            by_section[(sec_key, sb, day, ts)].append(slot)
            if ts in TEACHING_SLOTS:
                section_day_busy[(sec_key, sb, day)].add(TEACHING_SLOTS.index(ts))

        if req.is_nec_entry:
            nec_slots_by_year[yr].append(slot)
        else:
            non_nec_by_year_day_slot[(yr, day, ts)].append(slot)

        if req.session_block_hours == 2 and ts in TEACHING_SLOTS:
            two_hour_slots_by_req_day[(req.id, day)].append(
                (TEACHING_SLOTS.index(ts), room.id if room else None)
            )

        if req.subject.type == "LAB" and ts in TEACHING_SLOTS:
            for sb in target_batches:
                section_day_labs[(sec_key, sb, day)].add(req.id)
            if req.batch == "ALL" and req.paired_section_sync:
                paired_lab_map[(req.branch, req.semester, req.section, day, ts)].append(slot)
                paired_lab_subjects[(req.branch, req.semester, req.section)].add(req.subject_id)

    for (_tid, day, ts), group in by_teacher.items():
        if len(group) > 1:
            tname = group[0].requirement.effective_teacher.name
            desc = ", ".join(
                f"{g.requirement.branch}-{g.requirement.semester}{g.requirement.section} ({g.requirement.subject.short_code or g.requirement.subject.name})"
                for g in group
            )
            teacher_clashes.append(f"{tname} double-booked on {day} {ts}: {desc}")

    for (_rid, day, ts), group in by_room.items():
        if len(group) > 1:
            rname = group[0].room_obj.room_name
            desc = ", ".join(
                f"{g.requirement.branch}-{g.requirement.semester}{g.requirement.section} ({g.requirement.subject.short_code or g.requirement.subject.name})"
                for g in group
            )
            room_clashes.append(f"Room {rname} double-booked on {day} {ts}: {desc}")

    seen_sec_clash = set()
    for (sec_key, sub_batch, day, ts), group in by_section.items():
        if len(group) > 1:
            sig = (sec_key, day, ts, tuple(sorted(g.id for g in group)))
            if sig not in seen_sec_clash:
                seen_sec_clash.add(sig)
                br, sem, sec = sec_key
                desc = ", ".join(g.requirement.subject.name for g in group)
                section_clashes.append(
                    f"{br}-{sem}{sec} ({sub_batch}) clash on {day} {ts}: {desc}"
                )

    for (req_id, day), idx_rooms in two_hour_slots_by_req_day.items():
        indices = sorted(i for i, _ in idx_rooms)
        rooms_used = {r for _, r in idx_rooms}
        if len(indices) % 2 != 0:
            lab_continuity_violations.append(
                f"2-hour block req #{req_id} on {day} does not have 2 contiguous slots."
            )
        elif len(rooms_used) > 1:
            lab_continuity_violations.append(
                f"2-hour block req #{req_id} on {day} changed rooms mid-session."
            )
        else:
            for j in range(0, len(indices), 2):
                p1, p2 = indices[j], indices[j + 1]
                if p2 != p1 + 1 or p1 not in LAB_START_INDICES:
                    lab_continuity_violations.append(
                        f"2-hour block req #{req_id} on {day} spans non-contiguous or lunch-crossing slots ({p1}, {p2})."
                    )

    seen_daily_lab = set()
    # Compute total lab sessions per (sec_key, sub) so >5 labs in 5 days cleanly allows ceil(L / num_days) per day
    total_labs_by_sec = defaultdict(set)
    for (sec_key, sub, day), req_ids in section_day_labs.items():
        for rid in req_ids:
            total_labs_by_sec[(sec_key, sub)].add((rid, day))

    num_active_days = max(1, len(days))
    for (sec_key, sub, day), req_ids in section_day_labs.items():
        total_sec_labs = len(total_labs_by_sec[(sec_key, sub)])
        allowed_today = max(max_labs_per_day, math.ceil(total_sec_labs / num_active_days))
        if len(req_ids) > allowed_today and (sec_key, day) not in seen_daily_lab:
            seen_daily_lab.add((sec_key, day))
            br, sem, sec = sec_key
            daily_lab_limit_violations.append(
                f"{br}-{sem}{sec} has {len(req_ids)} labs on {day} (max {allowed_today})."
            )

    seen_gap = set()
    for (sec_key, sub_batch, day), busy_indices in section_day_busy.items():
        if len(busy_indices) < 2:
            continue
        lo, hi = min(busy_indices), max(busy_indices)
        missing = [t for t in range(lo, hi + 1) if t not in busy_indices]
        if missing and (sec_key, day, tuple(missing)) not in seen_gap:
            seen_gap.add((sec_key, day, tuple(missing)))
            br, sem, sec = sec_key
            gap_names = ", ".join(TEACHING_SLOTS[t] for t in missing)
            mid_day_gaps.append(
                f"{br}-{sem}{sec} ({sub_batch}) has idle mid-day gap(s) on {day}: {gap_names}"
            )

    # NEC Audit
    if nec_slots_by_year:
        nec_violations.extend(
            validate_nec_config(
                nec_day_map, nec_slot, days, active_years=sorted(nec_slots_by_year.keys())
            )
        )
    for yr, yr_nec_slots in nec_slots_by_year.items():
        expected_day = nec_day_map.get(yr)
        seen_day_slots = {(s.day, s.time_slot) for s in yr_nec_slots}
        if len(seen_day_slots) > 1:
            nec_violations.append(
                f"Year {yr} NEC is not synchronized across branches/sections: found {sorted(seen_day_slots)}."
            )
        for s in yr_nec_slots:
            if s.day != expected_day or s.time_slot != nec_slot:
                nec_violations.append(
                    f"NEC slot mismatch for {s.requirement.branch}-{s.requirement.semester}{s.requirement.section}: "
                    f"scheduled {s.day} {s.time_slot}, expected {expected_day} {nec_slot}."
                )
        for overlap in non_nec_by_year_day_slot.get((yr, expected_day, nec_slot), []):
            nec_violations.append(
                f"Non-NEC class '{overlap.requirement.subject.name}' ({overlap.requirement.branch}-"
                f"{overlap.requirement.semester}{overlap.requirement.section}) overlaps Year {yr} NEC slot "
                f"({expected_day} {nec_slot})."
            )

    # Paired-Section Lab Audit
    branch_sems_with_labs = sorted({(b, s) for (b, s, _) in paired_lab_subjects.keys()})
    for br, sem in branch_sems_with_labs:
        for sec_a, sec_b in SECTION_PAIRS:
            subjs_a = paired_lab_subjects.get((br, sem, sec_a), set())
            subjs_b = paired_lab_subjects.get((br, sem, sec_b), set())
            if not subjs_a and not subjs_b:
                continue
            if subjs_a != subjs_b:
                paired_lab_violations.append(
                    f"Paired lab subjects mismatch in {br} Sem {sem}: Sec {sec_a} vs Sec {sec_b}."
                )
            for day in days:
                for ts in TEACHING_SLOTS:
                    la = paired_lab_map.get((br, sem, sec_a, day, ts), [])
                    lb = paired_lab_map.get((br, sem, sec_b, day, ts), [])
                    if bool(la) != bool(lb):
                        paired_lab_violations.append(
                            f"Unpaired lab in {br} Sem {sem} on {day} {ts}: "
                            f"Sec {sec_a} has {len(la)} slot(s), Sec {sec_b} has {len(lb)} slot(s)."
                        )
                    elif la and lb:
                        sa_ids = {s.requirement.subject_id for s in la}
                        sb_ids = {s.requirement.subject_id for s in lb}
                        overlap_subjs = sa_ids & sb_ids
                        if overlap_subjs:
                            paired_lab_violations.append(
                                f"Same-lab collision in {br} Sem {sem} on {day} {ts}: "
                                f"both Sec {sec_a} and Sec {sec_b} scheduled the same lab subject simultaneously."
                            )

    # Weekly slot counts audit
    check_targets = expected_entries if expected_entries is not None else list(seen_reqs.values())
    for req in check_targets:
        actual = slot_counts_by_req.get(req.id, 0)
        if actual != req.effective_hours:
            weekly_slot_violations.append(
                f"{req}: scheduled {actual} hr(s)/week, expected {req.effective_hours} hr(s)/week."
            )

    # Active HARD Policy Rules Audit
    pv = settings_obj.active_policy_version or "2026-ODD"
    hard_rules = list(
        SchedulingRule.objects.select_related("teacher").filter(
            policy_version=pv, is_active=True, strength="HARD"
        )
    )
    req_day_counts = defaultdict(int)
    for slot in slots:
        req = slot.requirement
        req_day_counts[(req.id, slot.day)] += 1
        s_idx = TEACHING_SLOTS.index(slot.time_slot) if slot.time_slot in TEACHING_SLOTS else -1
        for rule in hard_rules:
            rtype = "PIN_DAYS" if (rule.rule_type or "").upper() == "PIN_DAY" else rule.rule_type
            if rtype == "AUTO":
                continue
            if rtype == "BLOCK_TEACHER":
                if rule.teacher_id and req.effective_teacher_id != rule.teacher_id:
                    continue
                if not rule_matches_entry(rule, req):
                    continue
            elif not rule_matches_entry(rule, req):
                continue

            r_days = parse_days_input(rule.allowed_days) or list(days)
            r_slots, touches_lunch = parse_time_range_to_slot_indices(rule.time_range)
            if rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME") and rule.allowed_days:
                allowed_d = set(parse_days_input(rule.allowed_days))
                if allowed_d and slot.day not in allowed_d:
                    rule_violations.append(
                        f"Rule {rule.rule_code or rule.id}: {req} scheduled on {slot.day}, allowed {sorted(allowed_d)}."
                    )
            if rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and r_slots:
                if s_idx not in r_slots:
                    rule_violations.append(
                        f"Rule {rule.rule_code or rule.id}: {req} scheduled at {slot.time_slot}, outside pinned time {rule.time_range}."
                    )
            if rtype in ("BLOCK_SLOTS", "BLOCK_TEACHER"):
                if r_slots:
                    target_s = set(r_slots)
                elif touches_lunch:
                    # 13:00-14:00 is already enforced by LUNCH_SLOT; no teaching slots are blocked by this range
                    target_s = set()
                elif rtype == "BLOCK_TEACHER":
                    target_s = set(range(len(TEACHING_SLOTS)))
                else:
                    target_s = set()
                if slot.day in r_days and s_idx in target_s:
                    rule_violations.append(
                        f"Rule {rule.rule_code or rule.id}: {req} placed in blocked slot {slot.day} {slot.time_slot}."
                    )
            if rtype == "MAX_PER_DAY" and rule.max_per_day:
                if req_day_counts[(req.id, slot.day)] > rule.max_per_day:
                    rule_violations.append(
                        f"Rule {rule.rule_code or rule.id}: {req} exceeded max {rule.max_per_day}/day on {slot.day}."
                    )

    total_clashes = (
        len(teacher_clashes)
        + len(room_clashes)
        + len(section_clashes)
        + len(room_type_violations)
        + len(branch_room_violations)
        + len(capacity_violations)
        + len(inactive_room_violations)
        + len(weekly_slot_violations)
        + len(lunch_violations)
        + len(lab_continuity_violations)
        + len(daily_lab_limit_violations)
        + len(mid_day_gaps)
        + len(nec_violations)
        + len(paired_lab_violations)
        + len(rule_violations)
    )

    audit = {
        "is_valid": total_clashes == 0,
        "total_clashes": total_clashes,
        "total_slots": len(slots),
        "teacher_clashes": teacher_clashes,
        "room_clashes": room_clashes,
        "section_clashes": section_clashes,
        "room_type_violations": room_type_violations,
        "branch_room_violations": branch_room_violations,
        "capacity_violations": capacity_violations,
        "inactive_room_violations": inactive_room_violations,
        "weekly_slot_violations": weekly_slot_violations,
        "lunch_violations": lunch_violations,
        "lab_continuity_violations": lab_continuity_violations,
        "daily_lab_limit_violations": daily_lab_limit_violations,
        "mid_day_gaps": mid_day_gaps,
        "nec_violations": nec_violations,
        "paired_lab_violations": paired_lab_violations,
        "rule_violations": rule_violations,
    }
    if raise_on_error and not audit["is_valid"]:
        raise ScheduleValidationError(format_audit_report(audit))
    return audit


def _assign_rooms_stage2(
    scheduled_sessions: List[Dict],
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
    locked_room_busy: set,
    settings_obj: Optional[ScheduleSettings] = None,
) -> Optional[List[Tuple[int, int, int, int]]]:
    """
    Stage 2 CP-SAT Room Assignment:
    Assigns exact active rooms with zero clashes and sufficient capacity,
    preserving same-room continuity for 2-hour labs and prioritizing Subject.preferred_room.
    """
    settings_obj = settings_obj or ScheduleSettings.get_solo()
    model = cp_model.CpModel()
    room_occ = defaultdict(list)
    session_room_vars = []
    obj_terms = []

    for idx, sess in enumerate(scheduled_sessions):
        entry = sess["entry"]
        d_idx = sess["d_idx"]
        slots_tuple = sess["slots"]

        elig_rooms, _ = _eligible_rooms_for_entry(
            entry, theory_rooms, lab_rooms, all_rooms, settings_obj=settings_obj
        )
        pref_room_id = entry.subject.preferred_room_id
        cand_vars = []

        for rm in elig_rooms:
            if any((rm.id, d_idx, s_occ) in locked_room_busy for s_occ in slots_tuple):
                continue
            v = model.NewBoolVar(f"r_{idx}_{rm.id}")
            cand_vars.append((rm.id, v))
            for s_occ in slots_tuple:
                room_occ[(rm.id, d_idx, s_occ)].append(v)

            score = 0
            if pref_room_id and rm.id == pref_room_id:
                score += 100
            elif rm.branch.upper() == entry.branch.upper():
                score += 25
            if entry.subject.type == "THEORY" and rm.room_type == "THEORY":
                score += 20
            elif entry.subject.type == "PROJECT_WORKSHOP" and rm.can_host_theory:
                score += 5
            if entry.semester in (5, 6) and entry.room is None and rm.can_host_theory:
                # Encourage 3rd-year dynamic borrowing from any free branch classroom
                score += 10
            if score:
                obj_terms.append(score * v)

        if not cand_vars:
            if entry.is_nec_entry and entry.room is None:
                session_room_vars.append((sess, []))
                continue
            return None

        model.Add(sum(v for _, v in cand_vars) == 1)
        session_room_vars.append((sess, cand_vars))

    for occ_list in room_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    if obj_terms:
        model.Maximize(sum(obj_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 10.0
    solver.parameters.num_search_workers = 8
    status = solver.Solve(model)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return None

    output = []
    for sess, cand_vars in session_room_vars:
        if not cand_vars:
            chosen_room_id = None
        else:
            chosen_room_id = next(rid for rid, v in cand_vars if solver.Value(v) == 1)
        for s_occ in sess["slots"]:
            output.append((sess["entry"].id, sess["d_idx"], s_occ, chosen_room_id))
    return output


def solve_global_timetable(
    branch: Optional[str] = None,
    semester: Optional[int] = None,
    section: Optional[str] = None,
    include_saturday: Optional[bool] = None,
    time_limit_seconds: float = 12.0,
) -> SolveResult:
    """
    Two-Stage Symmetry-Free Google OR-Tools CP-SAT Timetable Solver.

    Enforces ALL Hard Constraints:
      1. Zero Teacher Clash (respecting separate lab_instructor when configured)
      2. Zero Room / Lab Clash & Room-Type Matching
      3. Zero Batch / Section Clash
      4. 2-Hour Contiguous Lab Rule (never crossing 1-2 PM lunch)
      5. Max Labs Per Day Per Section
      6. Zero Mid-Day Student Gaps
      7. NEC Rule (1 hr/wk synchronized across all branches of a year on a unique fixed day)
      8. Paired-Section Lab Rule (Sections A & B run labs simultaneously with different subjects)
    """
    # Reconcile any pre-upgrade legacy rows / stale unpaired ScheduleSlots before solving
    backfill_legacy_assignments()

    settings_obj = ScheduleSettings.get_solo()
    days = get_active_days(include_saturday)
    max_labs_per_day = settings_obj.max_labs_per_day
    nec_day_map = normalize_nec_day_map(settings_obj.nec_day_by_year)
    nec_slot = settings_obj.nec_time_slot or DEFAULT_NEC_TIME_SLOT

    all_rooms = list(Room.objects.filter(is_active=True))
    theory_rooms = [r for r in all_rooms if r.can_host_theory and r.capacity >= settings_obj.section_size]
    lab_rooms = [r for r in all_rooms if r.can_host_lab and r.capacity >= settings_obj.lab_batch_size]

    if not theory_rooms or not lab_rooms:
        return SolveResult(
            success=False,
            status_name="INVALID_INFRASTRUCTURE",
            message=(
                f"Active Lecture Classrooms (capacity >= {settings_obj.section_size}) and "
                f"Laboratories (capacity >= {settings_obj.lab_batch_size}) must exist before generating."
            ),
            diagnostics=["Missing active / adequately sized THEORY or LAB rooms in database."],
        )

    is_partial = all(v is not None for v in (branch, semester, section))

    entries_qs = TimetableEntry.objects.select_related(
        "subject", "teacher", "lab_instructor", "room", "subject__preferred_room"
    )
    if is_partial:
        # Solve the full (branch, semester) pair together so paired-section labs stay synchronized
        entries = list(entries_qs.filter(branch=branch, semester=int(semester)))
        locked_slots = list(
            ScheduleSlot.objects.select_related(
                "requirement",
                "requirement__teacher",
                "requirement__lab_instructor",
                "assigned_room",
                "requirement__room",
            ).exclude(
                requirement__branch=branch,
                requirement__semester=int(semester),
            )
        )
    else:
        entries = list(entries_qs.all())
        locked_slots = []

    entries = [e for e in entries if e.effective_hours > 0]
    if not entries:
        return SolveResult(
            success=False,
            status_name="NO_ENTRIES",
            message="No subject-faculty assignments found to schedule.",
            diagnostics=["Please add subject-faculty assignments first."],
        )

    # Pre-validate room-type, active status, capacity, NEC config/teachers, and paired-section lab feasibility
    pre_issues: List[str] = []
    for entry in entries:
        _, err = _eligible_rooms_for_entry(
            entry, theory_rooms, lab_rooms, all_rooms, settings_obj=settings_obj
        )
        if err:
            pre_issues.append(err)

    pre_issues.extend(_validate_nec_entries(entries, days, nec_day_map, nec_slot))
    paired_groups, paired_errors = _validate_paired_labs(entries)
    pre_issues.extend(paired_errors)

    policy_version = ensure_default_policy_version()
    compiled_rules, active_rules, rule_errors = compile_rules_for_entries(
        entries, days, policy_version=policy_version
    )
    pre_issues.extend(rule_errors)

    if pre_issues:
        return SolveResult(
            success=False,
            status_name="VALIDATION_ERROR",
            message="Hard constraint pre-check failed. Cannot generate clash-free schedule.",
            diagnostics=pre_issues,
        )

    day_to_idx = {d: i for i, d in enumerate(days)}
    slot_to_idx = {s: i for i, s in enumerate(TEACHING_SLOTS)}
    nec_slot_idx = slot_to_idx[nec_slot]

    # Map academic years that have active NEC classes -> fixed nec_day_idx
    nec_day_idx_by_year = {
        get_year_for_semester(e.semester): day_to_idx[nec_day_map[get_year_for_semester(e.semester)]]
        for e in entries
        if e.is_nec_entry
    }

    # Locked occupancy tables (used when solving a single branch-semester against existing schedules)
    locked_teacher_busy = set()
    locked_room_busy = set()
    locked_theory_used = defaultdict(int)
    locked_lab_used = defaultdict(int)
    locked_total_used = defaultdict(int)
    locked_br_theory_used = defaultdict(int)
    locked_br_lab_used = defaultdict(int)
    locked_br_total_used = defaultdict(int)

    for ls in locked_slots:
        d_idx = day_to_idx.get(ls.day)
        s_idx = slot_to_idx.get(ls.time_slot)
        if d_idx is None or s_idx is None:
            continue
        if ls.requirement.effective_teacher_id is not None:
            locked_teacher_busy.add((ls.requirement.effective_teacher_id, d_idx, s_idx))
        rm = ls.room_obj
        if rm:
            locked_room_busy.add((rm.id, d_idx, s_idx))
            locked_total_used[(d_idx, s_idx)] += 1
            rb = (rm.branch or "ALL").strip().upper()
            locked_br_total_used[(rb, d_idx, s_idx)] += 1
            if rm.can_host_theory and not rm.can_host_lab:
                locked_theory_used[(d_idx, s_idx)] += 1
                locked_br_theory_used[(rb, d_idx, s_idx)] += 1
            elif rm.can_host_lab and not rm.can_host_theory:
                locked_lab_used[(d_idx, s_idx)] += 1
                locked_br_lab_used[(rb, d_idx, s_idx)] += 1

    # ---------------- STAGE 1: TIME-SLOT OPTIMIZATION ----------------
    model = cp_model.CpModel()
    num_days = len(days)
    num_slots = len(TEACHING_SLOTS)

    x_vars = {}  # (entry_id, d_idx, s_idx) -> BoolVar
    y_vars = {}  # (entry_id, d_idx, p_idx) -> BoolVar

    teacher_occ = defaultdict(list)
    teacher_day_occ = defaultdict(list)
    pinned_room_occ = defaultdict(list)
    sec_batch_occ = defaultdict(list)
    sec_day_labs = defaultdict(list)
    sec_theory_occ = defaultdict(list)  # (sec_key, d_idx, s_idx) -> [theory_vars]

    theory_pool_occ = defaultdict(list)
    lab_pool_occ = defaultdict(list)
    total_pool_occ = defaultdict(list)
    branch_theory_pool_occ = defaultdict(list)
    branch_lab_pool_occ = defaultdict(list)
    branch_total_pool_occ = defaultdict(list)

    objective_terms = []
    entry_lookup = {e.id: e for e in entries}

    # Variables for Stage 1 -> Stage 2 pool consistency:
    # For 2-hr PROJECT_WORKSHOP blocks without a pinned room, split choice into y_th vs y_lb
    # so the block stays within a single room pool (THEORY or LAB) across both consecutive hours.
    y_pool_choice = {}  # (entry_id, d_idx, p_idx) -> (var_th, var_lb)

    # Discover sub-batches per section (supports whole-section 'ALL', legacy 'A'/'B', and 8-batch 'B1'..'B8')
    sub_batches_for_sec = defaultdict(set)
    for e in entries:
        if e.batch and e.batch != "ALL":
            sub_batches_for_sec[(e.branch, e.semester, e.section)].add(e.batch)
    active_sections = sorted({(e.branch, e.semester, e.section) for e in entries})
    section_sub_batches = {
        sec_key: sorted(sub_batches_for_sec.get(sec_key) or {"A"})
        for sec_key in active_sections
    }

    for entry in entries:
        eff_teacher = entry.effective_teacher
        eff_tid = eff_teacher.id if eff_teacher else None
        t_blocked = _teacher_unavailable_set(eff_teacher) if eff_teacher else set()
        sec_key = (entry.branch, entry.semester, entry.section)
        entry_target_batches = section_sub_batches[sec_key] if entry.batch == "ALL" else [entry.batch]
        yr = get_year_for_semester(entry.semester)
        yr_nec_d_idx = nec_day_idx_by_year.get(yr)
        hours = entry.effective_hours
        pinned = entry.room
        cr = compiled_rules[entry.id]

        if entry.is_nec_entry:
            d_idx = day_to_idx[nec_day_map[yr]]
            s_idx = nec_slot_idx
            if (cr.allowed_days is not None and days[d_idx] not in cr.allowed_days) or (
                cr.allowed_slots is not None and s_idx not in cr.allowed_slots
            ) or ((days[d_idx], s_idx) in cr.hard_blocked_pairs):
                return SolveResult(
                    success=False,
                    status_name="RULE_CONFLICT",
                    message=f"NEC slot ({days[d_idx]} {nec_slot}) conflicts with a HARD rule on {entry.subject.name}.",
                    diagnostics=[f"NEC {entry.branch}-{entry.semester}{entry.section} pinned to {days[d_idx]} {nec_slot} violates HARD rule."],
                )
            if eff_tid is not None and (eff_tid, d_idx, s_idx) in locked_teacher_busy:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"NEC teacher '{eff_teacher.name}' is already busy during {days[d_idx]} {nec_slot}.",
                    diagnostics=[f"Locked schedule conflict for NEC instructor {eff_teacher.name}."],
                )
            if pinned and (pinned.id, d_idx, s_idx) in locked_room_busy:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"Pinned room '{pinned.room_name}' is occupied during NEC slot {days[d_idx]} {nec_slot}.",
                    diagnostics=[f"Room {pinned.room_name} unavailable during NEC."],
                )
            var = model.NewBoolVar(f"nec_{entry.id}_{d_idx}_{s_idx}")
            x_vars[(entry.id, d_idx, s_idx)] = var
            model.Add(var == 1)

            if eff_tid is not None:
                teacher_occ[(eff_tid, d_idx, s_idx)].append(var)
                teacher_day_occ[(eff_tid, d_idx)].append(var)
            if pinned:
                pinned_room_occ[(pinned.id, d_idx, s_idx)].append(var)
            for sb in entry_target_batches:
                sec_batch_occ[(sec_key, sb, d_idx, s_idx)].append(var)

            if entry.subject.type == "THEORY" or (pinned and pinned.room_type == "THEORY"):
                theory_pool_occ[(d_idx, s_idx)].append(var)
                branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
            elif pinned and pinned.room_type == "LAB":
                lab_pool_occ[(d_idx, s_idx)].append(var)
                branch_lab_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
            if pinned or eff_tid is not None:
                total_pool_occ[(d_idx, s_idx)].append(var)
                branch_total_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
            continue

        if entry.session_block_hours == 2:
            num_blocks = max(1, hours // 2)
            is_lab_entry = entry.subject.type == "LAB"
            entry_vars = []
            for d_idx, day_name in enumerate(days):
                if cr.allowed_days is not None and day_name not in cr.allowed_days:
                    continue
                day_vars = []
                for p_idx in LAB_START_INDICES:
                    if cr.allowed_slots is not None and (
                        p_idx not in cr.allowed_slots or (p_idx + 1) not in cr.allowed_slots
                    ):
                        continue
                    if (day_name, p_idx) in cr.hard_blocked_pairs or (day_name, p_idx + 1) in cr.hard_blocked_pairs:
                        continue
                    # Hard NEC isolation: no 2-hour block for this year can overlap the year's NEC slot
                    if yr_nec_d_idx is not None and d_idx == yr_nec_d_idx and nec_slot_idx in (p_idx, p_idx + 1):
                        continue

                    s1_name = TEACHING_SLOTS[p_idx]
                    s2_name = TEACHING_SLOTS[p_idx + 1]
                    if (day_name, s1_name) in t_blocked or (day_name, s2_name) in t_blocked:
                        continue
                    if (eff_tid, d_idx, p_idx) in locked_teacher_busy or (
                        eff_tid,
                        d_idx,
                        p_idx + 1,
                    ) in locked_teacher_busy:
                        continue
                    if pinned and (
                        (pinned.id, d_idx, p_idx) in locked_room_busy
                        or (pinned.id, d_idx, p_idx + 1) in locked_room_busy
                    ):
                        continue

                    var = model.NewBoolVar(f"y_{entry.id}_{d_idx}_{p_idx}")
                    y_vars[(entry.id, d_idx, p_idx)] = var
                    entry_vars.append(var)
                    day_vars.append(var)

                    if not is_lab_entry and not pinned:
                        v_th = model.NewBoolVar(f"yth_{entry.id}_{d_idx}_{p_idx}")
                        v_lb = model.NewBoolVar(f"ylb_{entry.id}_{d_idx}_{p_idx}")
                        model.Add(v_th + v_lb == var)
                        y_pool_choice[(entry.id, d_idx, p_idx)] = (v_th, v_lb)
                    else:
                        v_th = v_lb = None

                    for s_occ in (p_idx, p_idx + 1):
                        teacher_occ[(eff_tid, d_idx, s_occ)].append(var)
                        teacher_day_occ[(eff_tid, d_idx)].append(var)
                        if pinned:
                            pinned_room_occ[(pinned.id, d_idx, s_occ)].append(var)
                        for sb in entry_target_batches:
                            sec_batch_occ[(sec_key, sb, d_idx, s_occ)].append(var)
                        if is_lab_entry or (pinned and pinned.can_host_lab and not pinned.can_host_theory):
                            lab_pool_occ[(d_idx, s_occ)].append(var)
                            branch_lab_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(var)
                        elif pinned and pinned.can_host_theory and not pinned.can_host_lab:
                            theory_pool_occ[(d_idx, s_occ)].append(var)
                            branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(var)
                        elif v_th is not None:
                            theory_pool_occ[(d_idx, s_occ)].append(v_th)
                            lab_pool_occ[(d_idx, s_occ)].append(v_lb)
                            branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(v_th)
                            branch_lab_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(v_lb)
                        total_pool_occ[(d_idx, s_occ)].append(var)
                        branch_total_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(var)

                    if is_lab_entry:
                        for sb in entry_target_batches:
                            sec_day_labs[(sec_key, sb, d_idx)].append(var)

                    soft_score = (
                        SLOT_WEIGHTS.get(p_idx, 0)
                        + cr.soft_preferred_days.get(day_name, 0)
                        + cr.soft_preferred_slots.get(p_idx, 0)
                        + cr.soft_preferred_slots.get(p_idx + 1, 0)
                        - cr.soft_blocked_pairs.get((day_name, p_idx), 0)
                        - cr.soft_blocked_pairs.get((day_name, p_idx + 1), 0)
                    )
                    objective_terms.append(soft_score * var)

                if day_vars:
                    model.Add(sum(day_vars) <= 1)

            if len(entry_vars) < num_blocks:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"Insufficient valid 2-hour slots for '{entry.subject.name}' ({entry.branch}-{entry.semester}{entry.section}).",
                    diagnostics=diagnose_infeasibility(
                        entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms, nec_day_map, nec_slot
                    ),
                )
            model.Add(sum(entry_vars) == num_blocks)

        else:
            entry_vars = []
            max_per_day = 1 if hours <= num_days else ((hours + num_days - 1) // num_days)
            if cr.max_per_day_override is not None:
                max_per_day = min(max_per_day, cr.max_per_day_override)
            for d_idx, day_name in enumerate(days):
                if cr.allowed_days is not None and day_name not in cr.allowed_days:
                    continue
                day_vars = []
                for s_idx, slot_name in enumerate(TEACHING_SLOTS):
                    if cr.allowed_slots is not None and s_idx not in cr.allowed_slots:
                        continue
                    if (day_name, s_idx) in cr.hard_blocked_pairs:
                        continue
                    # Hard NEC isolation: no non-NEC class of this year can use (nec_day, nec_slot)
                    if yr_nec_d_idx is not None and d_idx == yr_nec_d_idx and s_idx == nec_slot_idx:
                        continue
                    if (day_name, slot_name) in t_blocked:
                        continue
                    if (eff_tid, d_idx, s_idx) in locked_teacher_busy:
                        continue
                    if pinned and (pinned.id, d_idx, s_idx) in locked_room_busy:
                        continue

                    var = model.NewBoolVar(f"x_{entry.id}_{d_idx}_{s_idx}")
                    x_vars[(entry.id, d_idx, s_idx)] = var
                    entry_vars.append(var)
                    day_vars.append(var)

                    teacher_occ[(eff_tid, d_idx, s_idx)].append(var)
                    teacher_day_occ[(eff_tid, d_idx)].append(var)
                    if pinned:
                        pinned_room_occ[(pinned.id, d_idx, s_idx)].append(var)
                    for sb in entry_target_batches:
                        sec_batch_occ[(sec_key, sb, d_idx, s_idx)].append(var)

                    if entry.subject.type == "THEORY":
                        sec_theory_occ[(sec_key, d_idx, s_idx)].append(var)
                    if entry.subject.type == "THEORY" or (
                        pinned and pinned.can_host_theory and not pinned.can_host_lab
                    ):
                        theory_pool_occ[(d_idx, s_idx)].append(var)
                        branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
                    elif pinned and pinned.can_host_lab and not pinned.can_host_theory:
                        lab_pool_occ[(d_idx, s_idx)].append(var)
                        branch_lab_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
                    total_pool_occ[(d_idx, s_idx)].append(var)
                    branch_total_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)

                    soft_score = (
                        SLOT_WEIGHTS.get(s_idx, 0)
                        + cr.soft_preferred_days.get(day_name, 0)
                        + cr.soft_preferred_slots.get(s_idx, 0)
                        - cr.soft_blocked_pairs.get((day_name, s_idx), 0)
                    )
                    objective_terms.append(soft_score * var)

                if day_vars:
                    model.Add(sum(day_vars) <= max_per_day)

            if len(entry_vars) < hours:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"Insufficient valid slots for '{entry.subject.name}' ({entry.branch}-{entry.semester}{entry.section}).",
                    diagnostics=diagnose_infeasibility(
                        entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms, nec_day_map, nec_slot
                    ),
                )
            model.Add(sum(entry_vars) == hours)

    # Hard clash constraints
    for occ_list in teacher_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    for occ_list in pinned_room_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    for occ_list in sec_batch_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    # HARD CONSTRAINT: Max Labs Per Day Per Section / Batch
    # Default is 1 lab/day; if a section/batch has >5 labs in a 5-day week (e.g. 6+ labs),
    # automatically scale daily cap to ceil(total_labs / num_days) and minimize days with >1 lab.
    sec_total_lab_sessions = defaultdict(int)
    for e in entries:
        if e.subject.type == "LAB" and e.effective_hours > 0:
            sec_key = (e.branch, e.semester, e.section)
            sessions = max(1, e.effective_hours // 2)
            t_batches = section_sub_batches[sec_key] if e.batch == "ALL" else [e.batch]
            for sb in t_batches:
                sec_total_lab_sessions[(sec_key, sb)] += sessions

    for (sec_key, sub_batch, d_idx), lab_list in sec_day_labs.items():
        total_labs = sec_total_lab_sessions[(sec_key, sub_batch)]
        sec_daily_cap = max(max_labs_per_day, math.ceil(total_labs / max(1, num_days)))
        if len(lab_list) > sec_daily_cap:
            model.Add(sum(lab_list) <= sec_daily_cap)
        if len(lab_list) > max_labs_per_day:
            extra_labs = model.NewIntVar(0, len(lab_list), f"extra_lab_{sec_key[0]}_{sec_key[1]}_{sec_key[2]}_{sub_batch}_{d_idx}")
            model.Add(extra_labs >= sum(lab_list) - max_labs_per_day)
            objective_terms.append(-30 * extra_labs)

    # HARD CONSTRAINT: Paired-Section Labs (same day & slot, different subjects)
    for _br, _sem, _sec_a, _sec_b, labs_a, labs_b in paired_groups:
        subj_ids = sorted({e.subject_id for e in labs_a})
        for d_idx in range(num_days):
            for p_idx in LAB_START_INDICES:
                vars_a = [y_vars[(e.id, d_idx, p_idx)] for e in labs_a if (e.id, d_idx, p_idx) in y_vars]
                vars_b = [y_vars[(e.id, d_idx, p_idx)] for e in labs_b if (e.id, d_idx, p_idx) in y_vars]
                if vars_a or vars_b:
                    model.Add(sum(vars_a) == sum(vars_b))
                for sid in subj_ids:
                    va = [
                        y_vars[(e.id, d_idx, p_idx)]
                        for e in labs_a
                        if e.subject_id == sid and (e.id, d_idx, p_idx) in y_vars
                    ]
                    vb = [
                        y_vars[(e.id, d_idx, p_idx)]
                        for e in labs_b
                        if e.subject_id == sid and (e.id, d_idx, p_idx) in y_vars
                    ]
                    if va or vb:
                        model.Add(sum(va) + sum(vb) <= 1)

    # HARD CONSTRAINT 4c: Shared-teacher 2-hour Project/Workshop sessions for Sec A & B go on different days
    shared_two_hr_groups = defaultdict(list)
    for e in entries:
        if (
            e.session_block_hours == 2
            and e.subject.type != "LAB"
            and e.batch == "ALL"
            and e.effective_teacher_id is not None
        ):
            shared_two_hr_groups[(e.branch, e.semester, e.subject_id, e.effective_teacher_id)].append(e)
    for group in shared_two_hr_groups.values():
        if len(group) > 1:
            for d_idx in range(num_days):
                day_block_vars = [
                    y_vars[(e.id, d_idx, p_idx)]
                    for e in group
                    for p_idx in LAB_START_INDICES
                    if (e.id, d_idx, p_idx) in y_vars
                ]
                if len(day_block_vars) > 1:
                    model.Add(sum(day_block_vars) <= 1)

    # HARD CONSTRAINT: Zero Mid-Day Student Gaps (Contiguous Daily Schedule)
    for sec_key in active_sections:
        sub_batches = section_sub_batches[sec_key]
        for sub_batch in sub_batches:
            for d_idx in range(num_days):
                is_busy = []
                for t in range(num_slots):
                    b_var = model.NewBoolVar(
                        f"busy_{sec_key[0]}_{sec_key[1]}_{sec_key[2]}_{sub_batch}_{d_idx}_{t}"
                    )
                    occ_vars = sec_batch_occ[(sec_key, sub_batch, d_idx, t)]
                    if occ_vars:
                        model.Add(b_var == sum(occ_vars))
                    else:
                        model.Add(b_var == 0)
                    is_busy.append(b_var)

                # Forbid 1 -> 0 -> 1 across every triple 0 <= t1 < t2 < t3 <= 6
                for t1 in range(num_slots - 2):
                    for t2 in range(t1 + 1, num_slots - 1):
                        for t3 in range(t2 + 1, num_slots):
                            model.AddBoolOr(
                                [is_busy[t1].Not(), is_busy[t2], is_busy[t3].Not()]
                            )

                # Soft objective: prefer morning starts (t=0 busy) so sections finish earlier
                objective_terms.append(6 * is_busy[0])

    # Soft objective: AVOID_BACK_TO_BACK_THEORY rules
    b2b_rules = [r for r in active_rules if r.rule_type == "AVOID_BACK_TO_BACK_THEORY"]
    if b2b_rules:
        consecutive_theory_pairs = [(0, 1), (1, 2), (3, 4), (4, 5), (5, 6)]
        for sec_key in active_sections:
            sec_weight = 0
            for rule in b2b_rules:
                if (rule.branch.upper() in ("ALL", sec_key[0].upper())) and (
                    rule.semester is None or int(rule.semester) == int(sec_key[1])
                ) and (rule.section.upper() in ("ALL", sec_key[2].upper())):
                    sec_weight += rule.penalty_weight
            if sec_weight <= 0:
                continue
            for d_idx in range(num_days):
                for s1, s2 in consecutive_theory_pairs:
                    occ1 = sec_theory_occ.get((sec_key, d_idx, s1), [])
                    occ2 = sec_theory_occ.get((sec_key, d_idx, s2), [])
                    if occ1 and occ2:
                        b2b = model.NewBoolVar(f"b2b_{sec_key[0]}_{sec_key[1]}_{sec_key[2]}_{d_idx}_{s1}")
                        model.Add(b2b >= sum(occ1) + sum(occ2) - 1)
                        objective_terms.append(-sec_weight * b2b)

    # Exact global AND per-branch room-pool capacity per (day, slot)
    active_branches = sorted({e.branch.upper() for e in entries})
    br_theory_counts = {
        br: len([r for r in theory_rooms if _room_matches_branch(r, br, allow_all=False)])
        or len([r for r in theory_rooms if _room_matches_branch(r, br, allow_all=True)])
        for br in active_branches
    }
    br_lab_counts = {
        br: len([r for r in lab_rooms if _room_matches_branch(r, br, allow_all=False)])
        or len([r for r in lab_rooms if _room_matches_branch(r, br, allow_all=True)])
        for br in active_branches
    }
    br_all_counts = {
        br: len([r for r in all_rooms if _room_matches_branch(r, br, allow_all=False)])
        or len([r for r in all_rooms if _room_matches_branch(r, br, allow_all=True)])
        for br in active_branches
    }

    for d_idx in range(num_days):
        for s_idx in range(num_slots):
            t_cap = len(theory_rooms) - locked_theory_used[(d_idx, s_idx)]
            l_cap = len(lab_rooms) - locked_lab_used[(d_idx, s_idx)]
            all_cap = len(all_rooms) - locked_total_used[(d_idx, s_idx)]
            if theory_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(theory_pool_occ[(d_idx, s_idx)]) <= max(0, t_cap))
            if lab_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(lab_pool_occ[(d_idx, s_idx)]) <= max(0, l_cap))
            if total_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(total_pool_occ[(d_idx, s_idx)]) <= max(0, all_cap))
            for br in active_branches:
                bt_cap = br_theory_counts[br] - locked_br_theory_used[(br, d_idx, s_idx)]
                bl_cap = br_lab_counts[br] - locked_br_lab_used[(br, d_idx, s_idx)]
                ba_cap = br_all_counts[br] - locked_br_total_used[(br, d_idx, s_idx)]
                if branch_theory_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_theory_pool_occ[(br, d_idx, s_idx)]) <= max(0, bt_cap))
                if branch_lab_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_lab_pool_occ[(br, d_idx, s_idx)]) <= max(0, bl_cap))
                if branch_total_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_total_pool_occ[(br, d_idx, s_idx)]) <= max(0, ba_cap))

    # Soft teacher daily load cap
    teacher_map = {
        e.effective_teacher_id: e.effective_teacher
        for e in entries
        if e.effective_teacher_id is not None
    }
    for (tid, d_idx), day_occ in teacher_day_occ.items():
        cap = teacher_map[tid].max_hours_per_day
        if len(day_occ) > cap:
            excess = model.NewIntVar(0, num_slots, f"t_excess_{tid}_{d_idx}")
            model.Add(excess >= sum(day_occ) - cap)
            objective_terms.append(-15 * excess)

    if objective_terms:
        model.Maximize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = 8
    solver.parameters.relative_gap_limit = 0.02

    status = solver.Solve(model)
    status_name = solver.StatusName(status)

    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        diag = diagnose_infeasibility(
            entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms, nec_day_map, nec_slot
        )
        hard_rule_notes = [
            f"Active HARD rule [{r.rule_code or r.id}]: {r.rule_type} ({r.branch} S{r.semester or 'ALL'} Sec {r.section} {r.subject_code} {r.allowed_days} {r.time_range})"
            for r in active_rules
            if r.strength == "HARD" and r.rule_type != "AUTO"
        ]
        if hard_rule_notes:
            diag.append(
                "Check active HARD policy rules that may over-constrain shared teachers/rooms: "
                + "; ".join(hard_rule_notes[:5])
            )
        return SolveResult(
            success=False,
            status_name=status_name,
            message="No clash-free timetable exists under the current hard constraints.",
            diagnostics=diag,
            solver_wall_time=solver.WallTime(),
        )

    scheduled_sessions = []
    for (entry_id, d_idx, s_idx), var in x_vars.items():
        if solver.Value(var) == 1:
            scheduled_sessions.append(
                {"entry": entry_lookup[entry_id], "d_idx": d_idx, "slots": (s_idx,)}
            )
    for (entry_id, d_idx, p_idx), var in y_vars.items():
        if solver.Value(var) == 1:
            scheduled_sessions.append(
                {
                    "entry": entry_lookup[entry_id],
                    "d_idx": d_idx,
                    "slots": (p_idx, p_idx + 1),
                }
            )

    # ---------------- STAGE 2: OPTIMAL ROOM ASSIGNMENT ----------------
    room_assignments = _assign_rooms_stage2(
        scheduled_sessions=scheduled_sessions,
        theory_rooms=theory_rooms,
        lab_rooms=lab_rooms,
        all_rooms=all_rooms,
        locked_room_busy=locked_room_busy,
        settings_obj=settings_obj,
    )

    if room_assignments is None:
        return SolveResult(
            success=False,
            status_name="ROOM_ASSIGNMENT_CONFLICT",
            message="Time slots were valid, but room-type/pinned-room constraints conflicted.",
            diagnostics=diagnose_infeasibility(
                entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms, nec_day_map, nec_slot
            ),
            solver_wall_time=solver.WallTime(),
        )

    new_slots = [
        ScheduleSlot(
            requirement_id=entry_id,
            assigned_room_id=room_id,
            day=days[d_idx],
            time_slot=TEACHING_SLOTS[s_idx],
            is_published=True,
        )
        for entry_id, d_idx, s_idx, room_id in room_assignments
    ]

    try:
        with transaction.atomic():
            if is_partial:
                ScheduleSlot.objects.filter(
                    requirement__branch=branch,
                    requirement__semester=int(semester),
                ).delete()
            else:
                ScheduleSlot.objects.all().delete()
            ScheduleSlot.objects.bulk_create(new_slots)

            # Automatic strict validation pass — fails loudly & rolls back if any clash exists
            audit_expected = None if is_partial else entries
            if is_partial:
                # Verify newly generated partial scope has exact weekly_slots AND full DB has 0 clashes
                audit = audit_schedule()
                partial_counts = defaultdict(int)
                for sl in new_slots:
                    partial_counts[sl.requirement_id] += 1
                for req in entries:
                    if partial_counts.get(req.id, 0) != req.effective_hours:
                        audit["weekly_slot_violations"].append(
                            f"{req}: scheduled {partial_counts.get(req.id, 0)} hr(s)/week, expected {req.effective_hours} hr(s)/week."
                        )
                        audit["total_clashes"] += 1
                        audit["is_valid"] = False
            else:
                audit = audit_schedule(expected_entries=audit_expected)
            print(format_audit_report(audit))
            if not audit["is_valid"]:
                raise ScheduleValidationError(format_audit_report(audit))
    except ScheduleValidationError as exc:
        return SolveResult(
            success=False,
            status_name="POST_VALIDATION_FAILED",
            message="Automatic validation failed; changes rolled back so no clash-ridden schedule was saved.",
            diagnostics=[str(exc)],
            solver_wall_time=solver.WallTime(),
        )

    return SolveResult(
        success=True,
        status_name=status_name,
        message=(
            f"OR-Tools CP-SAT ({status_name}) generated {len(new_slots)} slots "
            f"in {solver.WallTime():.2f}s with 0 clashes."
        ),
        scheduled_count=len(new_slots),
        audit=audit,
        solver_wall_time=solver.WallTime(),
    )
