from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from django.db import transaction
from ortools.sat.python import cp_model

from .models import Room, ScheduleSettings, ScheduleSlot, TimetableEntry

# Canonical schedule slots (July–December 2026 MITS Gwalior format)
DAYS_5 = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
DAYS_6 = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

SLOT_1 = "10:00 AM – 11:00 AM"
SLOT_2 = "11:00 AM – 12:00 PM"
SLOT_3 = "12:00 PM – 01:00 PM"
LUNCH_SLOT = "01:00 PM – 02:00 PM"
SLOT_4 = "02:00 PM – 03:00 PM"
SLOT_5 = "03:00 PM – 04:00 PM"
SLOT_6 = "04:00 PM – 05:00 PM"
SLOT_7 = "05:00 PM – 06:00 PM"

# 7 teachable 1-hour slots (LUNCH_SLOT is hard-blocked)
TEACHING_SLOTS = [SLOT_1, SLOT_2, SLOT_3, SLOT_4, SLOT_5, SLOT_6, SLOT_7]

# 8 columns shown in Timetable View & PDF
DISPLAY_SLOTS = [SLOT_1, SLOT_2, SLOT_3, LUNCH_SLOT, SLOT_4, SLOT_5, SLOT_6, SLOT_7]

# Valid 2-hour contiguous lab start indices in TEACHING_SLOTS:
# 0 -> [10-12], 1 -> [11-1], 3 -> [2-4], 4 -> [3-5], 5 -> [4-6]
# Index 2 (12-1 -> 2-3) is excluded because it spans the 1-2 PM lunch break.
LAB_START_INDICES = [0, 1, 3, 4, 5]

# Earlier slots receive higher preference weight to keep student schedules compact
SLOT_WEIGHTS = {
    0: 12,  # 10-11 AM
    1: 12,  # 11-12 PM
    2: 10,  # 12-1 PM
    3: 10,  # 2-3 PM
    4: 8,   # 3-4 PM
    5: 4,   # 4-5 PM
    6: 0,   # 5-6 PM
}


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


def _eligible_rooms_for_entry(
    entry: TimetableEntry,
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
) -> Tuple[List[Room], Optional[str]]:
    """
    Enforces Rule 6:
      - THEORY -> only the Lecture Classrooms
      - LAB -> only the Laboratories
      - PROJECT_WORKSHOP -> pinned room if set, otherwise any available room
    """
    subj_type = entry.subject.type
    pinned = entry.room

    if subj_type == "THEORY":
        if pinned:
            if pinned.room_type != "THEORY":
                return [], (
                    f"Room type mismatch for {entry.branch}-{entry.semester}{entry.section} "
                    f"'{entry.subject.name}': THEORY subject is pinned to LAB room '{pinned.room_name}'."
                )
            return [pinned], None
        return theory_rooms, None

    if subj_type == "LAB":
        if pinned:
            if pinned.room_type != "LAB":
                return [], (
                    f"Room type mismatch for {entry.branch}-{entry.semester}{entry.section} "
                    f"'{entry.subject.name}': LAB subject is pinned to THEORY room '{pinned.room_name}'."
                )
            return [pinned], None
        return lab_rooms, None

    if pinned:
        return [pinned], None
    return all_rooms, None


def diagnose_infeasibility(
    entries: List[TimetableEntry],
    days: List[str],
    max_labs_per_day: int,
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
) -> List[str]:
    """
    Performs structural bottleneck analysis over teachers, rooms, and batches
    to provide actionable diagnostics when scheduling is infeasible.
    """
    issues: List[str] = []
    num_days = len(days)
    slots_per_week = num_days * len(TEACHING_SLOTS)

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

        teacher_hours[entry.teacher_id] += hours
        teacher_objs[entry.teacher_id] = entry.teacher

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

    seen_sec_lab = set()
    for (sec_key, _sub), lab_cnt in section_labs.items():
        if lab_cnt > num_days * max_labs_per_day and sec_key not in seen_sec_lab:
            seen_sec_lab.add(sec_key)
            br, sem, sec = sec_key
            issues.append(
                f"Lab limit conflict: {br} Sem {sem} Sec {sec} has {lab_cnt} lab sessions, "
                f"exceeding max {num_days * max_labs_per_day} ({max_labs_per_day}/day × {num_days} days)."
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
            "Combinatorial contention across shared faculty/rooms/lab blocks prevented a zero-clash assignment. "
            f"Highest teacher loads: {', '.join(f'{n} ({h}h)' for h, n in top_teachers)}. "
            f"Highest section loads: {', '.join(f'{s} ({h}h)' for h, s in top_sections)}. "
            "Try enabling Saturday in Schedule Settings or balancing teacher/pinned-room assignments."
        )

    return issues


def audit_schedule(slots=None) -> Dict:
    """
    Post-generation Clash Auditor.
    Verifies zero teacher clashes, zero room clashes, zero section clashes,
    room type matching, lunch isolation, lab continuity, and daily lab limit.
    """
    if slots is None:
        slots = list(
            ScheduleSlot.objects.select_related(
                "requirement",
                "requirement__subject",
                "requirement__teacher",
                "requirement__room",
                "assigned_room",
            ).all()
        )

    max_labs_per_day = ScheduleSettings.get_solo().max_labs_per_day

    by_teacher = defaultdict(list)
    by_room = defaultdict(list)
    by_section = defaultdict(list)
    section_day_labs = defaultdict(set)

    teacher_clashes = []
    room_clashes = []
    section_clashes = []
    room_type_violations = []
    lunch_violations = []
    lab_continuity_violations = []
    daily_lab_limit_violations = []
    mid_day_gaps = []

    lab_slots_by_req_day = defaultdict(list)
    section_day_busy = defaultdict(set)  # (sec_key, sub_batch, day) -> {slot_idx}

    for slot in slots:
        req = slot.requirement
        room = slot.room_obj
        day = slot.day
        ts = slot.time_slot

        if ts == LUNCH_SLOT or ts not in TEACHING_SLOTS:
            lunch_violations.append(f"{req} scheduled in invalid/lunch slot {day} {ts}")

        by_teacher[(req.teacher_id, day, ts)].append(slot)
        if room:
            by_room[(room.id, day, ts)].append(slot)
            if req.subject.type == "THEORY" and room.room_type != "THEORY":
                room_type_violations.append(
                    f"THEORY '{req.subject.name}' in LAB room '{room.room_name}' on {day} {ts}"
                )
            elif req.subject.type == "LAB" and room.room_type != "LAB":
                room_type_violations.append(
                    f"LAB '{req.subject.name}' in THEORY room '{room.room_name}' on {day} {ts}"
                )
        else:
            room_type_violations.append(f"Missing room assignment for {req} on {day} {ts}")

        sec_key = (req.branch, req.semester, req.section)
        if req.batch in ("ALL", "A"):
            by_section[(sec_key, "A", day, ts)].append(slot)
            if ts in TEACHING_SLOTS:
                section_day_busy[(sec_key, "A", day)].add(TEACHING_SLOTS.index(ts))
        if req.batch in ("ALL", "B"):
            by_section[(sec_key, "B", day, ts)].append(slot)
            if ts in TEACHING_SLOTS:
                section_day_busy[(sec_key, "B", day)].add(TEACHING_SLOTS.index(ts))

        if req.subject.type == "LAB" and ts in TEACHING_SLOTS:
            lab_slots_by_req_day[(req.id, day)].append(
                (TEACHING_SLOTS.index(ts), room.id if room else None)
            )
            if req.batch in ("ALL", "A"):
                section_day_labs[(sec_key, "A", day)].add(req.id)
            if req.batch in ("ALL", "B"):
                section_day_labs[(sec_key, "B", day)].add(req.id)

    for (_tid, day, ts), group in by_teacher.items():
        if len(group) > 1:
            tname = group[0].requirement.teacher.name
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

    for (req_id, day), idx_rooms in lab_slots_by_req_day.items():
        indices = sorted(i for i, _ in idx_rooms)
        rooms_used = {r for _, r in idx_rooms}
        if len(indices) % 2 != 0:
            lab_continuity_violations.append(
                f"Lab req #{req_id} on {day} does not have 2 slots."
            )
        elif len(rooms_used) > 1:
            lab_continuity_violations.append(
                f"Lab req #{req_id} on {day} changed rooms mid-lab."
            )
        else:
            for j in range(0, len(indices), 2):
                p1, p2 = indices[j], indices[j + 1]
                if p2 != p1 + 1 or p1 not in LAB_START_INDICES:
                    lab_continuity_violations.append(
                        f"Lab req #{req_id} on {day} spans non-contiguous or lunch-crossing slots ({p1}, {p2})."
                    )

    seen_daily_lab = set()
    for (sec_key, _sub, day), req_ids in section_day_labs.items():
        if len(req_ids) > max_labs_per_day and (sec_key, day) not in seen_daily_lab:
            seen_daily_lab.add((sec_key, day))
            br, sem, sec = sec_key
            daily_lab_limit_violations.append(
                f"{br}-{sem}{sec} has {len(req_ids)} labs on {day} (max {max_labs_per_day})."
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

    total_clashes = (
        len(teacher_clashes)
        + len(room_clashes)
        + len(section_clashes)
        + len(room_type_violations)
        + len(lunch_violations)
        + len(lab_continuity_violations)
        + len(daily_lab_limit_violations)
        + len(mid_day_gaps)
    )

    return {
        "is_valid": total_clashes == 0,
        "total_clashes": total_clashes,
        "total_slots": len(slots),
        "teacher_clashes": teacher_clashes,
        "room_clashes": room_clashes,
        "section_clashes": section_clashes,
        "room_type_violations": room_type_violations,
        "lunch_violations": lunch_violations,
        "lab_continuity_violations": lab_continuity_violations,
        "daily_lab_limit_violations": daily_lab_limit_violations,
        "mid_day_gaps": mid_day_gaps,
    }


def _assign_rooms_stage2(
    scheduled_sessions: List[Dict],
    days: List[str],
    theory_rooms: List[Room],
    lab_rooms: List[Room],
    all_rooms: List[Room],
    locked_room_busy: set,
) -> Optional[List[Tuple[int, int, int, int]]]:
    """
    Stage 2 CP-SAT Room Assignment:
    Given clash-free time slots for every session (where total demand <= room pool),
    assigns exact rooms with zero clashes, preserving same-room continuity for
    2-hour labs and prioritizing Subject.preferred_room (e.g., DCD-LAB).

    Returns list of (entry_id, day_idx, slot_idx, room_id), or None if infeasible.
    """
    model = cp_model.CpModel()
    room_occ = defaultdict(list)  # (room_id, d_idx, s_idx) -> [vars]
    session_room_vars = []
    obj_terms = []

    for idx, sess in enumerate(scheduled_sessions):
        entry = sess["entry"]
        d_idx = sess["d_idx"]
        slots_tuple = sess["slots"]  # (s,) for 1h, (p, p+1) for 2h lab

        elig_rooms, _ = _eligible_rooms_for_entry(entry, theory_rooms, lab_rooms, all_rooms)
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
            elif entry.subject.type == "PROJECT_WORKSHOP" and rm.room_type == "THEORY":
                score += 5
            if score:
                obj_terms.append(score * v)

        if not cand_vars:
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
        chosen_room_id = next(rid for rid, v in cand_vars if solver.Value(v) == 1)
        for s_occ in sess["slots"]:
            output.append((sess["entry"].id, sess["d_idx"], s_occ, chosen_room_id))
    return output


def solve_global_timetable(
    branch: Optional[str] = None,
    semester: Optional[int] = None,
    section: Optional[str] = None,
    include_saturday: Optional[bool] = None,
    time_limit_seconds: float = 8.0,
) -> SolveResult:
    """
    Two-Stage Symmetry-Free Google OR-Tools CP-SAT Timetable Solver.

    Stage 1 optimizes clash-free (day, time_slot) assignments across all active
    sections simultaneously while tracking exact room-pool capacities.
    Stage 2 assigns optimal rooms (LT2..CC-LAB), enforcing room-type matching,
    same-room 2-hour lab continuity, and DCD-LAB preference.
    """
    settings_obj = ScheduleSettings.get_solo()
    days = get_active_days(include_saturday)
    max_labs_per_day = settings_obj.max_labs_per_day

    all_rooms = list(Room.objects.all())
    theory_rooms = [r for r in all_rooms if r.room_type == "THEORY"]
    lab_rooms = [r for r in all_rooms if r.room_type == "LAB"]

    if not theory_rooms or not lab_rooms:
        return SolveResult(
            success=False,
            status_name="INVALID_INFRASTRUCTURE",
            message="Both Lecture Classrooms (THEORY) and Laboratories (LAB) must exist before generating.",
            diagnostics=["Missing THEORY or LAB rooms in database."],
        )

    is_partial = all(v is not None for v in (branch, semester, section))

    entries_qs = TimetableEntry.objects.select_related(
        "subject", "teacher", "room", "subject__preferred_room"
    )
    if is_partial:
        entries = list(
            entries_qs.filter(branch=branch, semester=int(semester), section=section)
        )
        locked_slots = list(
            ScheduleSlot.objects.select_related(
                "requirement", "requirement__teacher", "assigned_room", "requirement__room"
            ).exclude(
                requirement__branch=branch,
                requirement__semester=int(semester),
                requirement__section=section,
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

    # Pre-validate room-type compatibility
    pre_issues = []
    for entry in entries:
        _, err = _eligible_rooms_for_entry(entry, theory_rooms, lab_rooms, all_rooms)
        if err:
            pre_issues.append(err)
    if pre_issues:
        return SolveResult(
            success=False,
            status_name="VALIDATION_ERROR",
            message="Invalid room/subject configuration detected.",
            diagnostics=pre_issues,
        )

    # Locked occupancy tables (used when solving a single section against existing schedules)
    locked_teacher_busy = set()
    locked_room_busy = set()
    locked_theory_used = defaultdict(int)
    locked_lab_used = defaultdict(int)
    locked_total_used = defaultdict(int)

    day_to_idx = {d: i for i, d in enumerate(days)}
    slot_to_idx = {s: i for i, s in enumerate(TEACHING_SLOTS)}

    for ls in locked_slots:
        d_idx = day_to_idx.get(ls.day)
        s_idx = slot_to_idx.get(ls.time_slot)
        if d_idx is None or s_idx is None:
            continue
        locked_teacher_busy.add((ls.requirement.teacher_id, d_idx, s_idx))
        rm = ls.room_obj
        if rm:
            locked_room_busy.add((rm.id, d_idx, s_idx))
            locked_total_used[(d_idx, s_idx)] += 1
            if rm.room_type == "THEORY":
                locked_theory_used[(d_idx, s_idx)] += 1
            elif rm.room_type == "LAB":
                locked_lab_used[(d_idx, s_idx)] += 1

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

    theory_pool_occ = defaultdict(list)
    lab_pool_occ = defaultdict(list)
    total_pool_occ = defaultdict(list)

    objective_terms = []
    entry_lookup = {e.id: e for e in entries}

    for entry in entries:
        t_blocked = _teacher_unavailable_set(entry.teacher)
        sec_key = (entry.branch, entry.semester, entry.section)
        hours = entry.effective_hours
        pinned = entry.room

        if entry.subject.type == "LAB":
            num_lab_sessions = max(1, hours // 2)
            entry_vars = []
            for d_idx, day_name in enumerate(days):
                day_vars = []
                for p_idx in LAB_START_INDICES:
                    s1_name = TEACHING_SLOTS[p_idx]
                    s2_name = TEACHING_SLOTS[p_idx + 1]
                    if (day_name, s1_name) in t_blocked or (day_name, s2_name) in t_blocked:
                        continue
                    if (entry.teacher_id, d_idx, p_idx) in locked_teacher_busy or (
                        entry.teacher_id,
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

                    for s_occ in (p_idx, p_idx + 1):
                        teacher_occ[(entry.teacher_id, d_idx, s_occ)].append(var)
                        teacher_day_occ[(entry.teacher_id, d_idx)].append(var)
                        if pinned:
                            pinned_room_occ[(pinned.id, d_idx, s_occ)].append(var)
                        if entry.batch in ("ALL", "A"):
                            sec_batch_occ[(sec_key, "A", d_idx, s_occ)].append(var)
                        if entry.batch in ("ALL", "B"):
                            sec_batch_occ[(sec_key, "B", d_idx, s_occ)].append(var)
                        lab_pool_occ[(d_idx, s_occ)].append(var)
                        total_pool_occ[(d_idx, s_occ)].append(var)

                    if entry.batch in ("ALL", "A"):
                        sec_day_labs[(sec_key, "A", d_idx)].append(var)
                    if entry.batch in ("ALL", "B"):
                        sec_day_labs[(sec_key, "B", d_idx)].append(var)

                    objective_terms.append(SLOT_WEIGHTS.get(p_idx, 0) * var)

                if day_vars:
                    model.Add(sum(day_vars) <= 1)

            if len(entry_vars) < num_lab_sessions:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"Insufficient valid slots for lab '{entry.subject.name}' ({entry.branch}-{entry.semester}{entry.section}).",
                    diagnostics=diagnose_infeasibility(
                        entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms
                    ),
                )
            model.Add(sum(entry_vars) == num_lab_sessions)

        else:
            entry_vars = []
            max_per_day = 1 if hours <= num_days else ((hours + num_days - 1) // num_days)
            for d_idx, day_name in enumerate(days):
                day_vars = []
                for s_idx, slot_name in enumerate(TEACHING_SLOTS):
                    if (day_name, slot_name) in t_blocked:
                        continue
                    if (entry.teacher_id, d_idx, s_idx) in locked_teacher_busy:
                        continue
                    if pinned and (pinned.id, d_idx, s_idx) in locked_room_busy:
                        continue

                    var = model.NewBoolVar(f"x_{entry.id}_{d_idx}_{s_idx}")
                    x_vars[(entry.id, d_idx, s_idx)] = var
                    entry_vars.append(var)
                    day_vars.append(var)

                    teacher_occ[(entry.teacher_id, d_idx, s_idx)].append(var)
                    teacher_day_occ[(entry.teacher_id, d_idx)].append(var)
                    if pinned:
                        pinned_room_occ[(pinned.id, d_idx, s_idx)].append(var)
                    if entry.batch in ("ALL", "A"):
                        sec_batch_occ[(sec_key, "A", d_idx, s_idx)].append(var)
                    if entry.batch in ("ALL", "B"):
                        sec_batch_occ[(sec_key, "B", d_idx, s_idx)].append(var)

                    if entry.subject.type == "THEORY" or (
                        pinned and pinned.room_type == "THEORY"
                    ):
                        theory_pool_occ[(d_idx, s_idx)].append(var)
                    elif pinned and pinned.room_type == "LAB":
                        lab_pool_occ[(d_idx, s_idx)].append(var)
                    total_pool_occ[(d_idx, s_idx)].append(var)

                    objective_terms.append(SLOT_WEIGHTS.get(s_idx, 0) * var)

                if day_vars:
                    model.Add(sum(day_vars) <= max_per_day)

            if len(entry_vars) < hours:
                return SolveResult(
                    success=False,
                    status_name="PRECHECK_INFEASIBLE",
                    message=f"Insufficient valid slots for '{entry.subject.name}' ({entry.branch}-{entry.semester}{entry.section}).",
                    diagnostics=diagnose_infeasibility(
                        entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms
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

    for lab_list in sec_day_labs.values():
        if len(lab_list) > max_labs_per_day:
            model.Add(sum(lab_list) <= max_labs_per_day)

    # HARD CONSTRAINT 7: Zero Mid-Day Student Gaps (Contiguous Daily Schedule)
    # Free periods are only allowed at the start or end of a day, never between two busy slots.
    active_sections = sorted({(e.branch, e.semester, e.section) for e in entries})
    section_uses_split = {
        sec_key: any(
            (e.branch, e.semester, e.section) == sec_key and e.batch != "ALL"
            for e in entries
        )
        for sec_key in active_sections
    }

    for sec_key in active_sections:
        sub_batches = ("A", "B") if section_uses_split[sec_key] else ("A",)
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

                # Soft objective: prefer morning starts (t=0 busy) so students finish earlier
                objective_terms.append(6 * is_busy[0])

    # Exact room-pool capacity per (day, slot)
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

    # Soft teacher daily load cap
    teacher_map = {e.teacher_id: e.teacher for e in entries}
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
            entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms
        )
        return SolveResult(
            success=False,
            status_name=status_name,
            message="No clash-free timetable exists under the current constraints.",
            diagnostics=diag,
            solver_wall_time=solver.WallTime(),
        )

    # Extract Stage 1 sessions for Stage 2 Room Assignment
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
        days=days,
        theory_rooms=theory_rooms,
        lab_rooms=lab_rooms,
        all_rooms=all_rooms,
        locked_room_busy=locked_room_busy,
    )

    if room_assignments is None:
        return SolveResult(
            success=False,
            status_name="ROOM_ASSIGNMENT_CONFLICT",
            message="Time slots were valid, but room-type/pinned-room constraints conflicted.",
            diagnostics=diagnose_infeasibility(
                entries, days, max_labs_per_day, theory_rooms, lab_rooms, all_rooms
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

    with transaction.atomic():
        if is_partial:
            ScheduleSlot.objects.filter(
                requirement__branch=branch,
                requirement__semester=int(semester),
                requirement__section=section,
            ).delete()
        else:
            ScheduleSlot.objects.all().delete()
        ScheduleSlot.objects.bulk_create(new_slots)

    audit = audit_schedule()
    return SolveResult(
        success=audit["is_valid"],
        status_name=status_name,
        message=(
            f"OR-Tools CP-SAT ({status_name}) generated {len(new_slots)} slots "
            f"in {solver.WallTime():.2f}s with {audit['total_clashes']} clashes."
        ),
        scheduled_count=len(new_slots),
        audit=audit,
        solver_wall_time=solver.WallTime(),
    )
