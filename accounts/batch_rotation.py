"""
8-Batch Alternating Lab Rotation Engine & Independent Validator.

Supports splitting two sections (e.g. Section A = 40 students -> B1..B4,
Section B = 40 students -> B5..B8; 8 batches total) so every batch rotates
through all lab rooms alternately in turn while ensuring:
  - In any single slot, no two batches occupy the same lab room,
  - No faculty member is assigned to two rooms at once,
  - Every batch in a section is placed in a room during that section's lab slot
    (with explicit leftover/overflow room placement when batches > lab rooms),
  - Zero clashes with whole-section Theory, NEC, Lunch, or Zero-Gap rules.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from django.db import transaction
from ortools.sat.python import cp_model

from .models import (
    Branch,
    BranchSemesterAssignment,
    Room,
    ScheduleSettings,
    ScheduleSlot,
    Subject,
    Teacher,
    TimetableEntry,
)
from .schedule_config import LAB_START_INDICES, TEACHING_SLOTS, get_year_for_semester
from .solver import (
    ScheduleValidationError,
    _eligible_rooms_for_entry,
    _teacher_unavailable_set,
    audit_schedule,
    format_audit_report,
    get_active_days,
    normalize_nec_day_map,
    solve_global_timetable,
)
from .sync import sync_branch_semester_to_sections


@dataclass
class BatchRotationResult:
    success: bool
    message: str
    rotation_rounds: List[Dict[str, Any]] = field(default_factory=list)
    leftover_notes: List[str] = field(default_factory=list)
    diagnostics: List[str] = field(default_factory=list)
    audit: Dict[str, Any] = field(default_factory=dict)
    scheduled_count: int = 0


def build_batch_names(batches_per_section: int = 4) -> Tuple[List[str], List[str]]:
    """Returns (Sec A batches, Sec B batches), e.g. (['B1'..'B4'], ['B5'..'B8']) for 8 total."""
    n = max(1, min(4, int(batches_per_section or 4)))
    sec_a = [f"B{i}" for i in range(1, n + 1)]
    sec_b = [f"B{i}" for i in range(n + 1, 2 * n + 1)]
    return sec_a, sec_b


def _pick_distinct_faculty(
    used_tids: set,
    preferred_teacher: Optional[Teacher],
    co_teacher: Optional[Teacher],
    dept_teachers: List[Teacher],
    all_teachers: List[Teacher],
) -> Optional[Teacher]:
    if preferred_teacher and preferred_teacher.id not in used_tids:
        return preferred_teacher
    if co_teacher and co_teacher.id not in used_tids:
        return co_teacher
    for t in dept_teachers + all_teachers:
        if t.id not in used_tids:
            return t
    return None


def _build_section_stations(
    branch: str,
    semester: int,
    batches: List[str],
    lab_assignments: List[BranchSemesterAssignment],
    active_lab_rooms: List[Room],
    active_overflow_rooms: List[Room],
    dept_teachers: List[Teacher],
    all_teachers: List[Teacher],
) -> Tuple[List[Dict[str, Any]], List[str], List[str]]:
    """
    Constructs distinct (subject, lab_room, faculty) stations for a section's batches.
    When len(batches) > len(lab_assignments) (or uneven), creates explicit
    leftover/overflow room stations so no batch is ever dropped.
    """
    stations: List[Dict[str, Any]] = []
    leftover_notes: List[str] = []
    errors: List[str] = []

    used_rooms = set()
    used_teachers = set()

    for bsa in lab_assignments:
        rm = bsa.room or bsa.subject.preferred_room
        if rm and (not rm.is_active or not rm.can_host_lab or rm.id in used_rooms):
            rm = None
        if rm is None:
            rm = next((r for r in active_lab_rooms if r.id not in used_rooms), None)
        if rm is None:
            errors.append(
                f"Insufficient active lab rooms for {branch} Sem {semester}: need {len(lab_assignments)} distinct lab rooms simultaneously."
            )
            return [], leftover_notes, errors
        used_rooms.add(rm.id)

        t_pick = _pick_distinct_faculty(
            used_teachers, bsa.teacher, bsa.lab_instructor, dept_teachers, all_teachers
        )
        if t_pick is None:
            errors.append(
                f"Faculty conflict in {branch} Sem {semester} batch rotation: not enough distinct faculty to run {len(lab_assignments)} parallel lab rooms."
            )
            return [], leftover_notes, errors
        used_teachers.add(t_pick.id)

        stations.append({
            "subject": bsa.subject,
            "room": rm,
            "teacher": t_pick,
            "co_teacher": bsa.lab_instructor if (bsa.lab_instructor and bsa.lab_instructor_id != t_pick.id) else None,
            "is_leftover": False,
        })

    # Explicit leftover station(s) when number of batches exceeds lab subjects/rooms
    if len(batches) > len(stations):
        deficit = len(batches) - len(stations)
        br_obj = Branch.objects.filter(name=branch).first()
        leftover_subj, _ = Subject.objects.get_or_create(
            branch=br_obj,
            semester_id=int(semester),
            code=f"{branch}{semester}-ROT-ACT",
            defaults={
                "name": "Batch Project / Tutorial (Leftover Station)",
                "short_code": "LEFTOVER-ACT",
                "type": "PROJECT_WORKSHOP",
                "weekly_lectures": 2,
                "session_duration": 2,
                "is_nec": False,
            },
        )
        candidate_rooms = [
            r for r in (active_overflow_rooms + active_lab_rooms)
            if r.id not in used_rooms
        ]
        for idx_l in range(deficit):
            rm = candidate_rooms[idx_l] if idx_l < len(candidate_rooms) else None
            if rm is None:
                errors.append(
                    f"Leftover batch assignment error in {branch} Sem {semester}: "
                    f"{len(batches)} batches vs {len(stations)} labs leaves {deficit} extra batch(es), "
                    f"but no spare active room is available."
                )
                return [], leftover_notes, errors
            used_rooms.add(rm.id)
            t_pick = _pick_distinct_faculty(used_teachers, None, None, dept_teachers, all_teachers)
            if t_pick:
                used_teachers.add(t_pick.id)
            stations.append({
                "subject": leftover_subj,
                "room": rm,
                "teacher": t_pick,
                "co_teacher": None,
                "is_leftover": True,
            })
        leftover_notes.append(
            f"{branch} Sem {semester}: {len(batches)} batches do not divide evenly into {len(lab_assignments)} lab(s); "
            f"assigned {deficit} explicit leftover station(s) in {', '.join(s['room'].room_name for s in stations[len(lab_assignments):])} "
            f"so 0 batches are dropped."
        )

    return stations, leftover_notes, errors


def _generate_cyclic_rounds(
    section: str,
    batches: List[str],
    stations: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """
    Produces R = len(stations) alternating cyclic rotation rounds so every batch
    visits every lab station in turn with 0 room/faculty clashes per round.
    """
    rounds: List[Dict[str, Any]] = []
    leftover_details: List[str] = []
    r_count = len(stations)
    if r_count == 0 or not batches:
        return rounds, leftover_details

    for r_idx in range(r_count):
        assignments = []
        round_leftovers = []
        for b_idx, batch_id in enumerate(batches):
            st = stations[(b_idx + r_idx) % r_count]
            assignments.append({
                "batch": batch_id,
                "subject": st["subject"],
                "room": st["room"],
                "teacher": st["teacher"],
                "co_teacher": st.get("co_teacher"),
                "is_leftover": st["is_leftover"],
            })
            if st["is_leftover"]:
                round_leftovers.append(f"{batch_id} -> {st['room'].room_name}")
        if round_leftovers:
            leftover_details.append(
                f"Sec {section} Round {r_idx + 1}: {', '.join(round_leftovers)}"
            )
        rounds.append({
            "section": section,
            "round_num": r_idx + 1,
            "assignments": assignments,
        })
    return rounds, leftover_details


def validate_batch_rotation_schedule(
    branch: str,
    semester: int,
    expected_batches_by_sec: Dict[str, List[str]],
    expected_lab_subject_ids: set,
) -> List[str]:
    """
    Independent batch-rotation verifier:
      - Checks 0 room clashes, 0 faculty clashes, 0 batch clashes,
      - Checks every batch in each section was placed in every lab subject,
      - Checks that in every active sub-batch slot of a section, every batch of
        that section is placed in some distinct room (no dropped batch).
    """
    errors: List[str] = []
    slots = list(
        ScheduleSlot.objects.filter(
            requirement__branch=branch,
            requirement__semester=int(semester),
        )
        .exclude(requirement__batch="ALL")
        .select_related("requirement", "requirement__subject", "requirement__teacher", "requirement__lab_instructor", "assigned_room", "requirement__room")
    )

    by_slot_room = defaultdict(list)
    by_slot_teacher = defaultdict(list)
    by_sec_slot_batches = defaultdict(set)
    seen_subjects_by_batch = defaultdict(set)

    for sl in slots:
        req = sl.requirement
        rm = sl.room_obj
        key_dt = (sl.day, sl.time_slot)
        if rm:
            by_slot_room[(key_dt, rm.id)].append(req)
        if req.effective_teacher_id:
            by_slot_teacher[(key_dt, req.effective_teacher_id)].append(req)
        by_sec_slot_batches[(req.section, key_dt)].add(req.batch)
        seen_subjects_by_batch[(req.section, req.batch)].add(req.subject_id)

    for (key_dt, _rid), reqs in by_slot_room.items():
        if len(reqs) > 1:
            errors.append(
                f"Batch Rotation Room Clash on {key_dt[0]} {key_dt[1]}: {', '.join(f'{r.section}-{r.batch}' for r in reqs)}"
            )
    for (key_dt, _tid), reqs in by_slot_teacher.items():
        if len(reqs) > 1:
            errors.append(
                f"Batch Rotation Faculty Clash on {key_dt[0]} {key_dt[1]}: {', '.join(f'{r.section}-{r.batch}' for r in reqs)}"
            )

    for sec, batches in expected_batches_by_sec.items():
        for b in batches:
            missing_sids = expected_lab_subject_ids - seen_subjects_by_batch.get((sec, b), set())
            if missing_sids:
                errors.append(
                    f"Incomplete lab rotation for {branch} Sem {semester} Sec {sec} Batch {b}: missing {len(missing_sids)} lab(s)."
                )
        for (s_sec, key_dt), present_batches in by_sec_slot_batches.items():
            if s_sec == sec and set(batches) - present_batches:
                missing_b = sorted(set(batches) - present_batches)
                errors.append(
                    f"Unplaced batch(es) in {branch} Sem {semester} Sec {sec} on {key_dt[0]} {key_dt[1]}: {', '.join(missing_b)}"
                )

    return errors


def apply_and_solve_batch_rotation(
    branch: str,
    semester: int,
    batches_per_section: Optional[int] = None,
    time_limit_seconds: float = 15.0,
) -> BatchRotationResult:
    """
    Generates an alternating 8-batch lab rotation (4 batches Sec A, 4 batches Sec B)
    for (branch, semester), solves the full week alongside Theory/NEC via OR-Tools CP-SAT,
    and runs independent post-generation clash & coverage verification.
    """
    settings_obj = ScheduleSettings.get_solo()
    n_per_sec = batches_per_section or settings_obj.batches_per_section or 4
    sec_a_batches, sec_b_batches = build_batch_names(n_per_sec)

    # Ensure whole-section Theory/NEC entries are synced first
    sync_branch_semester_to_sections(branch=branch, semester=int(semester))

    lab_assignments = list(
        BranchSemesterAssignment.objects.filter(
            branch=branch, semester=int(semester), subject__type="LAB"
        )
        .select_related("subject", "teacher", "lab_instructor", "room", "subject__preferred_room")
        .order_by("subject__code")
    )
    if not lab_assignments:
        # Fallback: auto-discover LAB subjects for (branch, semester) from catalog
        lab_subjs = list(
            Subject.objects.filter(branch__name=branch, semester_id=int(semester), type="LAB")
            .select_related("preferred_room")
            .order_by("code")
        )
        if not lab_subjs:
            return BatchRotationResult(
                success=False,
                message=f"No LAB subjects found for {branch} Sem {semester}.",
                diagnostics=["Add at least one LAB subject before generating batch rotation."],
            )
        dept_ts = list(Teacher.objects.filter(department__iexact=branch).order_by("teacher_code", "id"))
        all_ts = list(Teacher.objects.order_by("teacher_code", "id"))
        pool_ts = dept_ts or all_ts
        for idx, subj in enumerate(lab_subjs):
            bsa, _ = BranchSemesterAssignment.objects.get_or_create(
                branch=branch,
                semester=int(semester),
                subject=subj,
                defaults={
                    "teacher": pool_ts[idx % len(pool_ts)] if pool_ts else None,
                    "weekly_hours": 2,
                },
            )
            lab_assignments.append(bsa)

    active_lab_rooms = list(
        Room.objects.filter(is_active=True, can_host_lab=True, branch__iexact=branch).order_by("room_type", "room_name")
    )
    active_overflow_rooms = list(
        Room.objects.filter(is_active=True, can_host_theory=True, branch__iexact=branch).order_by("room_name")
    )
    dept_teachers = list(Teacher.objects.filter(department__iexact=branch).order_by("teacher_code", "id"))
    all_teachers = list(Teacher.objects.order_by("teacher_code", "id"))

    stations_a, leftover_a, errs_a = _build_section_stations(
        branch, semester, sec_a_batches, lab_assignments, active_lab_rooms, active_overflow_rooms, dept_teachers, all_teachers
    )
    if errs_a:
        return BatchRotationResult(success=False, message=errs_a[0], diagnostics=errs_a)

    stations_b, leftover_b, errs_b = _build_section_stations(
        branch, semester, sec_b_batches, lab_assignments, active_lab_rooms, active_overflow_rooms, dept_teachers, all_teachers
    )
    if errs_b:
        return BatchRotationResult(success=False, message=errs_b[0], diagnostics=errs_b)

    rounds_a, lo_detail_a = _generate_cyclic_rounds("A", sec_a_batches, stations_a)
    rounds_b, lo_detail_b = _generate_cyclic_rounds("B", sec_b_batches, stations_b)
    all_rounds = rounds_a + rounds_b
    all_leftovers = leftover_a + lo_detail_a + lo_detail_b

    # Pick valid 2-hour block slots per round via CP-SAT (respecting existing Theory, NEC & locks)
    days = get_active_days(settings_obj.include_saturday)
    nec_day_map = normalize_nec_day_map(settings_obj.nec_day_by_year)
    nec_slot = settings_obj.nec_time_slot or TEACHING_SLOTS[-1]
    nec_slot_idx = TEACHING_SLOTS.index(nec_slot) if nec_slot in TEACHING_SLOTS else len(TEACHING_SLOTS) - 1
    yr = get_year_for_semester(int(semester))
    yr_nec_day = nec_day_map.get(yr)

    locked_slots = list(
        ScheduleSlot.objects.select_related("requirement", "requirement__teacher", "requirement__lab_instructor", "assigned_room", "requirement__room")
        .exclude(requirement__branch=branch, requirement__semester=int(semester))
    )
    locked_teacher_busy = set()
    locked_room_busy = set()
    for ls in locked_slots:
        if ls.day not in days or ls.time_slot not in TEACHING_SLOTS:
            continue
        d_i = days.index(ls.day)
        s_i = TEACHING_SLOTS.index(ls.time_slot)
        if ls.requirement.effective_teacher_id:
            locked_teacher_busy.add((ls.requirement.effective_teacher_id, d_i, s_i))
        if ls.room_obj:
            locked_room_busy.add((ls.room_obj.id, d_i, s_i))

    # Solve round -> (day, 2-hour block) assignment with OR-Tools CP-SAT
    rmodel = cp_model.CpModel()
    round_vars = {}
    occ_teacher = defaultdict(list)
    occ_room = defaultdict(list)
    sec_day_round = defaultdict(list)

    for r_idx, r_obj in enumerate(all_rounds):
        sec = r_obj["section"]
        cands = []
        for d_i, d_name in enumerate(days):
            for p_i in LAB_START_INDICES:
                if yr_nec_day == d_name and nec_slot_idx in (p_i, p_i + 1):
                    continue
                conflict = False
                for a in r_obj["assignments"]:
                    rm = a["room"]
                    tch = a["teacher"]
                    if (rm.id, d_i, p_i) in locked_room_busy or (rm.id, d_i, p_i + 1) in locked_room_busy:
                        conflict = True
                        break
                    if tch:
                        t_blk = _teacher_unavailable_set(tch)
                        if (d_name, TEACHING_SLOTS[p_i]) in t_blk or (d_name, TEACHING_SLOTS[p_i + 1]) in t_blk:
                            conflict = True
                            break
                        if (tch.id, d_i, p_i) in locked_teacher_busy or (tch.id, d_i, p_i + 1) in locked_teacher_busy:
                            conflict = True
                            break
                if conflict:
                    continue
                v = rmodel.NewBoolVar(f"rot_{r_idx}_{d_i}_{p_i}")
                round_vars[(r_idx, d_i, p_i)] = v
                cands.append(v)
                sec_day_round[(sec, d_i)].append(v)
                for a in r_obj["assignments"]:
                    occ_room[(a["room"].id, d_i, p_i)].append(v)
                    occ_room[(a["room"].id, d_i, p_i + 1)].append(v)
                    if a["teacher"]:
                        occ_teacher[(a["teacher"].id, d_i, p_i)].append(v)
                        occ_teacher[(a["teacher"].id, d_i, p_i + 1)].append(v)
        if not cands:
            return BatchRotationResult(
                success=False,
                message=f"No valid 2-hour slot available for {branch} Sem {semester} Sec {sec} Rotation Round {r_obj['round_num']}.",
                diagnostics=["Check locked room/faculty slots or enable Saturday in Schedule Settings."],
            )
        rmodel.Add(sum(cands) == 1)

    for lst in occ_room.values():
        if len(lst) > 1:
            rmodel.Add(sum(lst) <= 1)
    for lst in occ_teacher.values():
        if len(lst) > 1:
            rmodel.Add(sum(lst) <= 1)
    # Prefer at most 1 rotation round per day per section when rounds <= days
    for (sec, d_i), lst in sec_day_round.items():
        cap = 1 if len(rounds_a) <= len(days) else 2
        if len(lst) > cap:
            rmodel.Add(sum(lst) <= cap)

    rsolver = cp_model.CpSolver()
    rsolver.parameters.max_time_in_seconds = 8.0
    rstatus = rsolver.Solve(rmodel)
    if rstatus not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return BatchRotationResult(
            success=False,
            message=f"Unable to find clash-free rotation slots for all {len(sec_a_batches) + len(sec_b_batches)} batches.",
            diagnostics=["Room or faculty contention across rounds. Enable Saturday or add lab rooms/faculty."],
        )

    chosen_round_slots: Dict[int, Tuple[int, int]] = {}
    for (r_idx, d_i, p_i), v in round_vars.items():
        if rsolver.Value(v) == 1:
            chosen_round_slots[r_idx] = (d_i, p_i)
            all_rounds[r_idx]["day"] = days[d_i]
            all_rounds[r_idx]["time_slot"] = f"{TEACHING_SLOTS[p_i]} + {TEACHING_SLOTS[p_i + 1]}"

    # Persist sub-batch TimetableEntry rows (removing whole-section paired LAB entries for this branch-sem)
    # and temporarily pinning each rotation round via exact ScheduleSlots, then solve non-lab Theory/NEC!
    try:
        with transaction.atomic():
            # Remove old sub-batch entries & whole-section LAB entries for this (branch, semester)
            TimetableEntry.objects.filter(branch=branch, semester=int(semester)).exclude(batch="ALL").delete()
            TimetableEntry.objects.filter(branch=branch, semester=int(semester), batch="ALL", subject__type="LAB").delete()
            ScheduleSlot.objects.filter(requirement__branch=branch, requirement__semester=int(semester)).delete()

            created_batch_slots = []
            for r_idx, r_obj in enumerate(all_rounds):
                d_i, p_i = chosen_round_slots[r_idx]
                day_name = days[d_i]
                sec = r_obj["section"]
                for a in r_obj["assignments"]:
                    entry = TimetableEntry.objects.create(
                        branch=branch,
                        semester=int(semester),
                        section=sec,
                        subject=a["subject"],
                        teacher=a["teacher"],
                        lab_instructor=a.get("co_teacher"),
                        room=a["room"],
                        batch=a["batch"],
                        weekly_hours=2,
                        paired_section_sync=False,
                    )
                    for s_i in (p_i, p_i + 1):
                        created_batch_slots.append(
                            ScheduleSlot(
                                requirement=entry,
                                assigned_room=a["room"],
                                day=day_name,
                                time_slot=TEACHING_SLOTS[s_i],
                                is_published=True,
                            )
                        )
            ScheduleSlot.objects.bulk_create(created_batch_slots)

            # Now solve remaining whole-section Theory / Project / NEC entries around the rotation slots
            # using existing CP-SAT solver logic by locking batch slots
            # Wait: solve_global_timetable(branch, semester, section="A") clears all (branch, semester) slots,
            # so let's pin the batch entries directly via temporary locked ScheduleSlots or solve Theory first!
            # Cleanest approach: pin each batch TimetableEntry's exact (day, slot) in ScheduleSlot via our helper!
            theory_entries = list(
                TimetableEntry.objects.filter(branch=branch, semester=int(semester), batch="ALL")
                .select_related("subject", "teacher", "lab_instructor", "room", "subject__preferred_room")
            )
            if theory_entries:
                # Solve non-lab Theory/NEC while treating created_batch_slots as locked in Stage 1 & 2!
                from .solver import _assign_rooms_stage2, compile_rules_for_entries, ensure_default_policy_version
                all_rooms = list(Room.objects.filter(is_active=True, branch__in=[branch, "ALL"]))
                theory_rooms = [r for r in all_rooms if r.can_host_theory and r.capacity >= settings_obj.section_size and r.branch.upper() == branch.upper()]
                lab_rooms = [r for r in all_rooms if r.can_host_lab and r.capacity >= settings_obj.lab_batch_size and r.branch.upper() == branch.upper()]

                # Add created_batch_slots to locked sets
                for bsl in created_batch_slots:
                    bi = days.index(bsl.day)
                    si = TEACHING_SLOTS.index(bsl.time_slot)
                    if bsl.requirement.effective_teacher_id:
                        locked_teacher_busy.add((bsl.requirement.effective_teacher_id, bi, si))
                    if bsl.assigned_room_id:
                        locked_room_busy.add((bsl.assigned_room_id, bi, si))

                # Build Theory/NEC CP-SAT model honoring batch lab occupancy on each section's lab days
                tmodel = cp_model.CpModel()
                x_vars = {}
                y_vars = {}
                teacher_occ = defaultdict(list)
                pinned_room_occ = defaultdict(list)
                sec_occ = defaultdict(list)
                theory_pool_occ = defaultdict(list)
                all_pool_occ = defaultdict(list)
                obj_terms = []

                pv = ensure_default_policy_version()
                compiled_rules, _, rule_errs = compile_rules_for_entries(theory_entries, days, policy_version=pv)
                if rule_errs:
                    raise ScheduleValidationError("; ".join(rule_errs))

                batch_busy_by_sec_day = defaultdict(set)
                for bsl in created_batch_slots:
                    bi = days.index(bsl.day)
                    si = TEACHING_SLOTS.index(bsl.time_slot)
                    batch_busy_by_sec_day[(bsl.requirement.section, bi)].add(si)

                for e in theory_entries:
                    eff_t = e.effective_teacher
                    eff_tid = eff_t.id if eff_t else None
                    t_blk = _teacher_unavailable_set(eff_t) if eff_t else set()
                    pinned = e.room
                    cr = compiled_rules[e.id]
                    hrs = e.effective_hours

                    if e.is_nec_entry:
                        di = days.index(yr_nec_day)
                        si = nec_slot_idx
                        v = tmodel.NewBoolVar(f"tnec_{e.id}")
                        x_vars[(e.id, di, si)] = v
                        tmodel.Add(v == 1)
                        if eff_tid:
                            teacher_occ[(eff_tid, di, si)].append(v)
                        if pinned:
                            pinned_room_occ[(pinned.id, di, si)].append(v)
                        sec_occ[(e.section, di, si)].append(v)
                        continue

                    if e.session_block_hours == 2:
                        num_b = max(1, hrs // 2)
                        evars = []
                        for di, dname in enumerate(days):
                            if cr.allowed_days is not None and dname not in cr.allowed_days:
                                continue
                            dvars = []
                            for pi in LAB_START_INDICES:
                                if pi in batch_busy_by_sec_day[(e.section, di)] or (pi + 1) in batch_busy_by_sec_day[(e.section, di)]:
                                    continue
                                if yr_nec_day == dname and nec_slot_idx in (pi, pi + 1):
                                    continue
                                if (eff_tid, di, pi) in locked_teacher_busy or (eff_tid, di, pi + 1) in locked_teacher_busy:
                                    continue
                                if pinned and ((pinned.id, di, pi) in locked_room_busy or (pinned.id, di, pi + 1) in locked_room_busy):
                                    continue
                                v = tmodel.NewBoolVar(f"ty_{e.id}_{di}_{pi}")
                                y_vars[(e.id, di, pi)] = v
                                evars.append(v)
                                dvars.append(v)
                                for so in (pi, pi + 1):
                                    if eff_tid:
                                        teacher_occ[(eff_tid, di, so)].append(v)
                                    if pinned:
                                        pinned_room_occ[(pinned.id, di, so)].append(v)
                                    sec_occ[(e.section, di, so)].append(v)
                                    all_pool_occ[(di, so)].append(v)
                                obj_terms.append(8 * v)
                            if dvars:
                                tmodel.Add(sum(dvars) <= 1)
                        if len(evars) < num_b:
                            raise ScheduleValidationError(f"Insufficient slots for 2-hr {e.subject.name} ({e.section}).")
                        tmodel.Add(sum(evars) == num_b)
                    else:
                        evars = []
                        max_pd = 1 if hrs <= len(days) else ((hrs + len(days) - 1) // len(days))
                        for di, dname in enumerate(days):
                            if cr.allowed_days is not None and dname not in cr.allowed_days:
                                continue
                            dvars = []
                            for si, sname in enumerate(TEACHING_SLOTS):
                                if si in batch_busy_by_sec_day[(e.section, di)]:
                                    continue
                                if cr.allowed_slots is not None and si not in cr.allowed_slots:
                                    continue
                                if (dname, si) in cr.hard_blocked_pairs:
                                    continue
                                if yr_nec_day == dname and si == nec_slot_idx:
                                    continue
                                if (dname, sname) in t_blk:
                                    continue
                                if (eff_tid, di, si) in locked_teacher_busy:
                                    continue
                                if pinned and (pinned.id, di, si) in locked_room_busy:
                                    continue
                                v = tmodel.NewBoolVar(f"tx_{e.id}_{di}_{si}")
                                x_vars[(e.id, di, si)] = v
                                evars.append(v)
                                dvars.append(v)
                                if eff_tid:
                                    teacher_occ[(eff_tid, di, si)].append(v)
                                if pinned:
                                    pinned_room_occ[(pinned.id, di, si)].append(v)
                                sec_occ[(e.section, di, si)].append(v)
                                if e.subject.type == "THEORY":
                                    theory_pool_occ[(di, si)].append(v)
                                all_pool_occ[(di, si)].append(v)
                                obj_terms.append((12 - si) * v)
                            if dvars:
                                tmodel.Add(sum(dvars) <= max_pd)
                        if len(evars) < hrs:
                            raise ScheduleValidationError(f"Insufficient slots for {e.subject.name} ({e.section}).")
                        tmodel.Add(sum(evars) == hrs)

                for lst in list(teacher_occ.values()) + list(pinned_room_occ.values()) + list(sec_occ.values()):
                    if len(lst) > 1:
                        tmodel.Add(sum(lst) <= 1)

                for di in range(len(days)):
                    for si in range(len(TEACHING_SLOTS)):
                        th_used = sum(1 for (rm_id, d, s) in locked_room_busy if d == di and s == si and any(r.id == rm_id and r.can_host_theory and not r.can_host_lab for r in all_rooms))
                        all_used = sum(1 for (_rm_id, d, s) in locked_room_busy if d == di and s == si)
                        if theory_pool_occ[(di, si)]:
                            tmodel.Add(sum(theory_pool_occ[(di, si)]) <= max(0, len(theory_rooms) - th_used))
                        if all_pool_occ[(di, si)]:
                            tmodel.Add(sum(all_pool_occ[(di, si)]) <= max(0, len(all_rooms) - all_used))

                # Zero mid-day gaps combining fixed batch lab hours + Theory/NEC
                for sec in ("A", "B"):
                    for di in range(len(days)):
                        b_vars = []
                        for si in range(len(TEACHING_SLOTS)):
                            if si in batch_busy_by_sec_day[(sec, di)]:
                                bv = tmodel.NewConstant(1)
                            else:
                                occ = sec_occ.get((sec, di, si), [])
                                bv = tmodel.NewBoolVar(f"bs_{sec}_{di}_{si}")
                                if occ:
                                    tmodel.Add(bv == sum(occ))
                                else:
                                    tmodel.Add(bv == 0)
                            b_vars.append(bv)
                        for t1 in range(len(TEACHING_SLOTS) - 2):
                            for t2 in range(t1 + 1, len(TEACHING_SLOTS) - 1):
                                for t3 in range(t2 + 1, len(TEACHING_SLOTS)):
                                    tmodel.AddBoolOr([b_vars[t1].Not(), b_vars[t2], b_vars[t3].Not()])

                if obj_terms:
                    tmodel.Maximize(sum(obj_terms))
                tsolver = cp_model.CpSolver()
                tsolver.parameters.max_time_in_seconds = time_limit_seconds
                tstatus = tsolver.Solve(tmodel)
                if tstatus not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    raise ScheduleValidationError(
                        "Theory/NEC classes could not fit around the 8-batch lab rotation without gaps or teacher clashes."
                    )

                entry_lookup = {e.id: e for e in theory_entries}
                scheduled_sessions = []
                for (eid, di, si), v in x_vars.items():
                    if tsolver.Value(v) == 1:
                        scheduled_sessions.append({"entry": entry_lookup[eid], "d_idx": di, "slots": (si,)})
                for (eid, di, pi), v in y_vars.items():
                    if tsolver.Value(v) == 1:
                        scheduled_sessions.append({"entry": entry_lookup[eid], "d_idx": di, "slots": (pi, pi + 1)})

                room_assign = _assign_rooms_stage2(
                    scheduled_sessions, theory_rooms, lab_rooms, all_rooms, locked_room_busy, settings_obj=settings_obj
                )
                if room_assign is None:
                    raise ScheduleValidationError("Room assignment failed for Theory/NEC slots around batch rotation.")
                theory_slots = [
                    ScheduleSlot(
                        requirement_id=eid,
                        assigned_room_id=rid,
                        day=days[di],
                        time_slot=TEACHING_SLOTS[si],
                        is_published=True,
                    )
                    for eid, di, si, rid in room_assign
                ]
                ScheduleSlot.objects.bulk_create(theory_slots)

            # Independent validation: full audit_schedule + batch rotation verifier
            audit = audit_schedule()
            rot_errs = validate_batch_rotation_schedule(
                branch=branch,
                semester=int(semester),
                expected_batches_by_sec={"A": sec_a_batches, "B": sec_b_batches},
                expected_lab_subject_ids={bsa.subject_id for bsa in lab_assignments},
            )
            if not audit["is_valid"] or rot_errs:
                raise ScheduleValidationError(format_audit_report(audit) + ("\n" + "\n".join(rot_errs) if rot_errs else ""))

    except ScheduleValidationError as exc:
        return BatchRotationResult(
            success=False,
            message="Batch rotation validation failed; changes rolled back with 0 partial slots saved.",
            rotation_rounds=all_rounds,
            leftover_notes=all_leftovers,
            diagnostics=[str(exc)],
        )

    total_slots = ScheduleSlot.objects.filter(requirement__branch=branch, requirement__semester=int(semester)).count()
    return BatchRotationResult(
        success=True,
        message=(
            f"Generated 8-batch alternating lab rotation ({len(sec_a_batches)} Sec A + {len(sec_b_batches)} Sec B = "
            f"{len(sec_a_batches) + len(sec_b_batches)} batches, {len(all_rounds)} rounds, {total_slots} total slots) with 0 clashes."
        ),
        rotation_rounds=all_rounds,
        leftover_notes=all_leftovers,
        audit=audit,
        scheduled_count=total_slots,
    )
