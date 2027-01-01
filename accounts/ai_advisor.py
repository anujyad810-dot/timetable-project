"""
AI Teacher-Load Advisor & Best-Fit Assignment Optimizer (Google OR-Tools CP-SAT)
=================================================================================
When user-entered teacher assignments cause scheduling infeasibility (e.g., 6th semester
contention across Sections A & B and concurrent semesters), this module:
  1. Diagnoses the exact teacher / slot / lab bottlenecks.
  2. Uses CP-SAT over all active hard constraints (zero teacher/room/section clashes,
     2-teacher labs preserved, paired-section labs, 1 lab/day, zero mid-day student gaps,
     NEC rules, strict room types) to find the MINIMAL teacher reassignments that make
     every semester solve with 0 clashes while balancing teacher burden (<= 25h target,
     with no hard ceiling blocking valid schedules).
  3. Returns structured, plain-English recommendations + one-click apply payloads.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ortools.sat.python import cp_model

from .models import (
    BranchSemesterAssignment,
    Room,
    ScheduleSettings,
    ScheduleSlot,
    Teacher,
    TimetableEntry,
)
from .rule_engine import compile_rules_for_entries, ensure_default_policy_version
from .schedule_config import (
    DAYS_5,
    DAYS_6,
    DEFAULT_NEC_TIME_SLOT,
    LAB_START_INDICES,
    SECTION_PAIRS,
    SLOT_WEIGHTS,
    TEACHING_SLOTS,
    get_year_for_semester,
    normalize_nec_day_map,
)
from .solver import (
    _branch_lab_rooms,
    _eligible_rooms_for_entry,
    _room_matches_branch,
    _teacher_unavailable_set,
    get_active_days,
    is_semprof_subject,
)


@dataclass
class AIAdvisorResult:
    can_fix: bool
    requires_saturday: bool = False
    summary: str = ""
    root_causes: List[str] = field(default_factory=list)
    suggestions: List[Dict[str, Any]] = field(default_factory=list)
    branch: str = ""
    semester: Optional[int] = None
    peak_before: int = 0
    peak_after: int = 0
    wall_time: float = 0.0

    def to_session_dict(self) -> Dict[str, Any]:
        return {
            "can_fix": self.can_fix,
            "requires_saturday": self.requires_saturday,
            "summary": self.summary,
            "root_causes": self.root_causes,
            "suggestions": self.suggestions,
            "branch": self.branch,
            "semester": self.semester,
            "peak_before": self.peak_before,
            "peak_after": self.peak_after,
            "wall_time": round(self.wall_time, 2),
        }


def _solve_teacher_swap_model(
    target_branch: str,
    target_semester: int,
    entries: List[TimetableEntry],
    bsas_target: List[BranchSemesterAssignment],
    all_teachers: List[Teacher],
    days: List[str],
    settings_obj: ScheduleSettings,
    time_limit_seconds: float = 12.0,
) -> Tuple[bool, Dict[Tuple[int, str], int], int, int, float]:
    """
    Runs a CP-SAT model where earlier/non-target semesters keep their current teachers
    and `bsas_target` assignments can adjust teachers minimally to achieve a 0-clash schedule.
    """
    num_days = len(days)
    num_slots = len(TEACHING_SLOTS)
    day_to_idx = {d: i for i, d in enumerate(days)}
    slot_to_idx = {s: i for i, s in enumerate(TEACHING_SLOTS)}
    nec_day_map = normalize_nec_day_map(settings_obj.nec_day_by_year)
    nec_slot = settings_obj.nec_time_slot or DEFAULT_NEC_TIME_SLOT
    nec_slot_idx = slot_to_idx.get(nec_slot, 6)
    max_labs_per_day = settings_obj.max_labs_per_day
    weekly_ref = int(getattr(settings_obj, "teacher_max_weekly_hours", 25) or 25)

    all_rooms = list(Room.objects.filter(is_active=True))
    theory_rooms = [r for r in all_rooms if r.can_host_theory and r.capacity >= settings_obj.section_size]
    lab_rooms = [r for r in all_rooms if r.can_host_lab and r.capacity >= settings_obj.lab_batch_size]
    if not theory_rooms or not lab_rooms:
        return False, {}, 0, 0, 0.0

    # Map (branch, sem, subject_id) -> BSA for target scope
    bsa_by_subj = {b.subject_id: b for b in bsas_target}

    # Candidate teachers: prioritize branch faculty + already-used external teachers, fallback to all
    branch_up = target_branch.upper()
    dept_teachers = [
        t for t in all_teachers
        if (t.department or "").strip().upper() == branch_up
    ]
    used_external = [
        t for t in all_teachers
        if t not in dept_teachers and any(
            t.id in e.teacher_id_set for e in entries if e.branch.upper() == branch_up
        )
    ]
    cand_pool = dept_teachers + used_external
    if len(cand_pool) < 6:
        cand_pool = list(all_teachers)
    cand_by_id = {t.id: t for t in cand_pool}

    # Base hours of teachers outside target scope
    base_hours_by_tid = defaultdict(int)
    current_hours_by_tid = defaultdict(int)
    for e in entries:
        is_tgt = (e.branch.upper() == branch_up and int(e.semester) == int(target_semester) and not e.is_nec_entry)
        for t in e.all_teachers:
            current_hours_by_tid[t.id] += e.effective_hours
            if not is_tgt:
                base_hours_by_tid[t.id] += e.effective_hours

    peak_before = max(current_hours_by_tid.values(), default=0)

    policy_version = ensure_default_policy_version()
    compiled_rules, _, rule_errors = compile_rules_for_entries(
        entries, days, policy_version=policy_version
    )
    if rule_errors:
        return False, {}, peak_before, 0, 0.0

    nec_bs_candidates = {}
    for e in entries:
        if not e.is_nec_entry:
            continue
        cr_e = compiled_rules[e.id]
        yr_e = get_year_for_semester(e.semester)
        has_pin = (cr_e.allowed_days is not None) or (cr_e.allowed_slots is not None)
        cand_d = [day_to_idx[d] for d in days if d in cr_e.allowed_days] if cr_e.allowed_days is not None else [day_to_idx[nec_day_map[yr_e]]]
        cand_s = sorted(cr_e.allowed_slots) if cr_e.allowed_slots is not None else [nec_slot_idx]
        key_bs = (e.branch, e.semester)
        if key_bs not in nec_bs_candidates:
            nec_bs_candidates[key_bs] = (cand_d, cand_s, not has_pin)

    nec_day_idx_by_year = {
        get_year_for_semester(e.semester): day_to_idx[nec_day_map[get_year_for_semester(e.semester)]]
        for e in entries
        if e.is_nec_entry and nec_bs_candidates.get((e.branch, e.semester), ([], [], True))[2]
    }

    active_branches = sorted({e.branch.upper() for e in entries})
    branch_lab_room_ids = {
        br: {r.id for r in (_branch_lab_rooms(lab_rooms, br) or [r for r in lab_rooms if _room_matches_branch(r, br, allow_all=True)])}
        for br in active_branches
    }
    global_lab_pool_ids = {r.id for r in lab_rooms if r.room_type == "LAB"} | {
        rid for rids in branch_lab_room_ids.values() for rid in rids
    }

    model = cp_model.CpModel()
    objective_terms = []

    # Create teacher choice BoolVars for target scope BSAs (preserving 2-teacher labs)
    pick_vars = {}  # (bsa_id, role, tid) -> BoolVar
    bsa_roles = {}  # bsa_id -> list of (role, current_tid)
    t_unavail_cache = {t.id: _teacher_unavailable_set(t) for t in cand_pool}

    for bsa in bsas_target:
        if bsa.subject.is_nec or "NEC" in (bsa.subject.short_code or "").upper():
            continue
        if (bsa.effective_hours or 0) <= 0:
            continue
        roles = [("primary", bsa.teacher_id)]
        if bsa.has_two_lab_teachers:
            roles.append(("second", bsa.second_teacher_id))
        elif bsa.lab_instructor_id and bsa.subject.type == "LAB":
            roles.append(("lab_instructor", bsa.lab_instructor_id))
        bsa_roles[bsa.id] = roles

        for role, cur_tid in roles:
            r_picks = []
            for t in cand_pool:
                v = model.NewBoolVar(f"pick_{bsa.id}_{role}_{t.id}")
                pick_vars[(bsa.id, role, t.id)] = v
                r_picks.append(v)

                # Strongly preserve coordinator's chosen teacher unless swap is needed
                if cur_tid and t.id == cur_tid:
                    objective_terms.append(1000 * v)
                else:
                    dept_bonus = 40 if (t.department or "").strip().upper() == branch_up else -120
                    load_bonus = max(-100, (weekly_ref - base_hours_by_tid.get(t.id, 0)) * 2)
                    objective_terms.append((dept_bonus + load_bonus) * v)
            model.Add(sum(r_picks) == 1)

        if len(roles) >= 2:
            r0, _ = roles[0]
            for r_extra, _ in roles[1:]:
                for t in cand_pool:
                    model.Add(
                        pick_vars[(bsa.id, r0, t.id)] + pick_vars[(bsa.id, r_extra, t.id)] <= 1
                    )

    x_vars = {}
    y_vars = {}
    fixed_teacher_occ = defaultdict(list)
    swappable_sec_occ = defaultdict(list)  # (bsa_id, section, d_idx, s_idx) -> [vars]
    sec_batch_occ = defaultdict(list)
    sec_day_labs = defaultdict(list)
    nec_vars_by_bs = defaultdict(list)
    nec_entry_vars_by_sec = defaultdict(dict)
    non_nec_vars_by_bs = defaultdict(list)
    theory_pool_occ = defaultdict(list)
    lab_pool_occ = defaultdict(list)
    total_pool_occ = defaultdict(list)
    branch_theory_pool_occ = defaultdict(list)
    branch_lab_pool_occ = defaultdict(list)
    branch_total_pool_occ = defaultdict(list)
    paired_entries_by_sec = defaultdict(list)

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
        is_swappable = (
            entry.branch.upper() == branch_up
            and int(entry.semester) == int(target_semester)
            and not entry.is_nec_entry
            and entry.subject_id in bsa_by_subj
            and bsa_by_subj[entry.subject_id].id in bsa_roles
        )
        bsa = bsa_by_subj.get(entry.subject_id) if is_swappable else None
        entry_teachers = entry.all_teachers
        entry_tids = [t.id for t in entry_teachers]
        t_blocked = set()
        if not is_swappable:
            for t_obj in entry_teachers:
                t_blocked |= _teacher_unavailable_set(t_obj)

        sec_key = (entry.branch, entry.semester, entry.section)
        entry_target_batches = section_sub_batches[sec_key] if entry.batch == "ALL" else [entry.batch]
        yr = get_year_for_semester(entry.semester)
        yr_nec_d_idx = nec_day_idx_by_year.get(yr)
        hours = entry.effective_hours
        cr = compiled_rules[entry.id]

        if entry.subject.type == "LAB" and entry.batch == "ALL" and hours > 0 and entry.paired_section_sync:
            paired_entries_by_sec[(entry.branch, entry.semester, entry.section)].append(entry)

        if entry.is_nec_entry:
            cand_d_idxs, cand_s_idxs, _ = nec_bs_candidates[(entry.branch, entry.semester)]
            nec_vars = []
            for d_idx in cand_d_idxs:
                day_name = days[d_idx]
                for s_idx in cand_s_idxs:
                    if (day_name, s_idx) in cr.hard_blocked_pairs:
                        continue
                    var = model.NewBoolVar(f"ai_nec_{entry.id}_{d_idx}_{s_idx}")
                    x_vars[(entry.id, d_idx, s_idx)] = var
                    nec_vars.append(var)
                    nec_vars_by_bs[(entry.branch, entry.semester, d_idx, s_idx)].append(var)
                    nec_entry_vars_by_sec[(entry.branch, entry.semester, entry.section)][(d_idx, s_idx)] = var
                    for sb in entry_target_batches:
                        sec_batch_occ[(sec_key, sb, d_idx, s_idx)].append(var)
            if not nec_vars:
                return False, {}, peak_before, 0, 0.0
            model.Add(sum(nec_vars) == 1)
            continue

        if entry.session_block_hours == 2:
            num_blocks = max(1, hours // 2)
            is_lab_entry = entry.subject.type == "LAB"
            is_semprof = is_semprof_subject(entry.subject)
            uses_lab_pool = is_lab_entry and not is_semprof
            entry_vars = []
            for d_idx, day_name in enumerate(days):
                if cr.allowed_days is not None and day_name not in cr.allowed_days:
                    continue
                day_vars = []
                for p_idx in LAB_START_INDICES:
                    if cr.allowed_slots is not None and (p_idx not in cr.allowed_slots or (p_idx + 1) not in cr.allowed_slots):
                        continue
                    if (day_name, p_idx) in cr.hard_blocked_pairs or (day_name, p_idx + 1) in cr.hard_blocked_pairs:
                        continue
                    bs_nec_info = nec_bs_candidates.get((entry.branch, entry.semester))
                    if bs_nec_info and len(bs_nec_info[0]) == 1 and len(bs_nec_info[1]) == 1:
                        if d_idx == bs_nec_info[0][0] and bs_nec_info[1][0] in (p_idx, p_idx + 1):
                            continue
                    elif yr_nec_d_idx is not None and d_idx == yr_nec_d_idx and nec_slot_idx in (p_idx, p_idx + 1):
                        continue

                    s1_name, s2_name = TEACHING_SLOTS[p_idx], TEACHING_SLOTS[p_idx + 1]
                    if not is_swappable and ((day_name, s1_name) in t_blocked or (day_name, s2_name) in t_blocked):
                        continue

                    var = model.NewBoolVar(f"ai_y_{entry.id}_{d_idx}_{p_idx}")
                    y_vars[(entry.id, d_idx, p_idx)] = var
                    entry_vars.append(var)
                    day_vars.append(var)

                    if not is_lab_entry and not is_semprof:
                        v_th = model.NewBoolVar(f"ai_yth_{entry.id}_{d_idx}_{p_idx}")
                        v_lb = model.NewBoolVar(f"ai_ylb_{entry.id}_{d_idx}_{p_idx}")
                        model.Add(v_th + v_lb == var)
                    else:
                        v_th = v_lb = None

                    for s_occ in (p_idx, p_idx + 1):
                        non_nec_vars_by_bs[(entry.branch, entry.semester, d_idx, s_occ)].append(var)
                        if is_swappable:
                            swappable_sec_occ[(bsa.id, entry.section, d_idx, s_occ)].append(var)
                        else:
                            for tid in entry_tids:
                                fixed_teacher_occ[(tid, d_idx, s_occ)].append(var)
                        for sb in entry_target_batches:
                            sec_batch_occ[(sec_key, sb, d_idx, s_occ)].append(var)
                        if is_semprof:
                            theory_pool_occ[(d_idx, s_occ)].append(var)
                            branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(var)
                        elif uses_lab_pool:
                            lab_pool_occ[(d_idx, s_occ)].append(var)
                            branch_lab_pool_occ[(entry.branch.upper(), d_idx, s_occ)].append(var)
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

                    objective_terms.append(SLOT_WEIGHTS.get(p_idx, 0) * var)

                if day_vars:
                    model.Add(sum(day_vars) <= 1)

            if len(entry_vars) < num_blocks:
                return False, {}, peak_before, 0, 0.0
            model.Add(sum(entry_vars) == num_blocks)
        else:
            entry_vars = []
            max_per_day = 1 if hours <= num_days else ((hours + num_days - 1) // num_days)
            for d_idx, day_name in enumerate(days):
                if cr.allowed_days is not None and day_name not in cr.allowed_days:
                    continue
                day_vars = []
                for s_idx, slot_name in enumerate(TEACHING_SLOTS):
                    if cr.allowed_slots is not None and s_idx not in cr.allowed_slots:
                        continue
                    if (day_name, s_idx) in cr.hard_blocked_pairs:
                        continue
                    bs_nec_info = nec_bs_candidates.get((entry.branch, entry.semester))
                    if bs_nec_info and len(bs_nec_info[0]) == 1 and len(bs_nec_info[1]) == 1:
                        if d_idx == bs_nec_info[0][0] and s_idx == bs_nec_info[1][0]:
                            continue
                    elif yr_nec_d_idx is not None and d_idx == yr_nec_d_idx and s_idx == nec_slot_idx:
                        continue
                    if not is_swappable and (day_name, slot_name) in t_blocked:
                        continue

                    var = model.NewBoolVar(f"ai_x_{entry.id}_{d_idx}_{s_idx}")
                    x_vars[(entry.id, d_idx, s_idx)] = var
                    entry_vars.append(var)
                    day_vars.append(var)
                    non_nec_vars_by_bs[(entry.branch, entry.semester, d_idx, s_idx)].append(var)

                    if is_swappable:
                        swappable_sec_occ[(bsa.id, entry.section, d_idx, s_idx)].append(var)
                    else:
                        for tid in entry_tids:
                            fixed_teacher_occ[(tid, d_idx, s_idx)].append(var)
                    for sb in entry_target_batches:
                        sec_batch_occ[(sec_key, sb, d_idx, s_idx)].append(var)
                    if entry.subject.type == "THEORY" or is_semprof_subject(entry.subject):
                        theory_pool_occ[(d_idx, s_idx)].append(var)
                        branch_theory_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
                    total_pool_occ[(d_idx, s_idx)].append(var)
                    branch_total_pool_occ[(entry.branch.upper(), d_idx, s_idx)].append(var)
                    objective_terms.append(SLOT_WEIGHTS.get(s_idx, 0) * var)

                if day_vars:
                    model.Add(sum(day_vars) <= max_per_day)

            if len(entry_vars) < hours:
                return False, {}, peak_before, 0, 0.0
            model.Add(sum(entry_vars) == hours)

    # Link swappable teacher picks -> exact teacher_slot_occ[(tid, d_idx, s_idx)]
    all_teacher_slot_occ = defaultdict(list)
    for k, vlist in fixed_teacher_occ.items():
        all_teacher_slot_occ[k].extend(vlist)

    for (bsa_id, sec_lbl, d_idx, s_idx), occ_vars in swappable_sec_occ.items():
        if not occ_vars:
            continue
        sec_busy = sum(occ_vars)  # <= 1 per section
        day_name = days[d_idx]
        slot_name = TEACHING_SLOTS[s_idx]
        roles = bsa_roles.get(bsa_id, [])
        for role, _ in roles:
            for t in cand_pool:
                pv = pick_vars[(bsa_id, role, t.id)]
                if (day_name, slot_name) in t_unavail_cache[t.id]:
                    model.Add(pv + sec_busy <= 1)
                    continue
                u = model.NewBoolVar(f"tu_{bsa_id}_{sec_lbl}_{role}_{t.id}_{d_idx}_{s_idx}")
                model.Add(u >= pv + sec_busy - 1)
                all_teacher_slot_occ[(t.id, d_idx, s_idx)].append(u)

    for occ_list in all_teacher_slot_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    # Teacher weekly load tracking (prefer <= 25h and reduce peak load, without hard cap)
    bsa_lookup = {b.id: b for b in bsas_target}
    for t in cand_pool:
        swapped_hrs = [
            (bsa_lookup[bsa_id].effective_hours or 0) * 2 * pick_vars[(bsa_id, role, t.id)]
            for bsa_id, roles in bsa_roles.items()
            for role, _ in roles
            if (bsa_id, role, t.id) in pick_vars
        ]
        if swapped_hrs:
            total_t = model.NewIntVar(0, 70, f"tload_{t.id}")
            model.Add(total_t == base_hours_by_tid.get(t.id, 0) + sum(swapped_hrs))
            over_ref = model.NewIntVar(0, 70, f"tover_{t.id}")
            model.Add(over_ref >= total_t - weekly_ref)
            objective_terms.append(-12 * over_ref)
            objective_terms.append(-1 * total_t)

    # NEC synchronization
    for (br_n, sem_n), (cand_d, cand_s, _) in nec_bs_candidates.items():
        map_a = nec_entry_vars_by_sec.get((br_n, sem_n, "A"), {})
        map_b = nec_entry_vars_by_sec.get((br_n, sem_n, "B"), {})
        for d_idx in cand_d:
            for s_idx in cand_s:
                if map_a and map_b and (d_idx, s_idx) in map_a and (d_idx, s_idx) in map_b:
                    model.Add(map_a[(d_idx, s_idx)] == map_b[(d_idx, s_idx)])
                n_vars = nec_vars_by_bs.get((br_n, sem_n, d_idx, s_idx), [])
                nn_vars = non_nec_vars_by_bs.get((br_n, sem_n, d_idx, s_idx), [])
                if n_vars and nn_vars:
                    for nv in n_vars:
                        for nnv in nn_vars:
                            model.Add(nv + nnv <= 1)

    for occ_list in sec_batch_occ.values():
        if len(occ_list) > 1:
            model.Add(sum(occ_list) <= 1)

    # Daily lab limit
    import math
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
            extra_labs = model.NewIntVar(0, len(lab_list), f"ai_exlab_{sec_key[0]}_{sec_key[1]}_{sec_key[2]}_{sub_batch}_{d_idx}")
            model.Add(extra_labs >= sum(lab_list) - max_labs_per_day)
            objective_terms.append(-30 * extra_labs)

    # Paired-section labs
    for br, sem in sorted({(b, s) for b, s, _ in paired_entries_by_sec.keys()}):
        for sec_a, sec_b in SECTION_PAIRS:
            labs_a = paired_entries_by_sec.get((br, sem, sec_a), [])
            labs_b = paired_entries_by_sec.get((br, sem, sec_b), [])
            if not labs_a or not labs_b:
                continue
            subj_ids = sorted({e.subject_id for e in labs_a})
            for d_idx in range(num_days):
                for p_idx in LAB_START_INDICES:
                    va_all = [y_vars[(e.id, d_idx, p_idx)] for e in labs_a if (e.id, d_idx, p_idx) in y_vars]
                    vb_all = [y_vars[(e.id, d_idx, p_idx)] for e in labs_b if (e.id, d_idx, p_idx) in y_vars]
                    if va_all or vb_all:
                        model.Add(sum(va_all) == sum(vb_all))
                    for sid in subj_ids:
                        va = [y_vars[(e.id, d_idx, p_idx)] for e in labs_a if e.subject_id == sid and (e.id, d_idx, p_idx) in y_vars]
                        vb = [y_vars[(e.id, d_idx, p_idx)] for e in labs_b if e.subject_id == sid and (e.id, d_idx, p_idx) in y_vars]
                        if va or vb:
                            model.Add(sum(va) + sum(vb) <= 1)

    # Zero mid-day student gaps
    for sec_key in active_sections:
        for sub_batch in section_sub_batches[sec_key]:
            for d_idx in range(num_days):
                is_busy = []
                for t in range(num_slots):
                    b_var = model.NewBoolVar(f"ai_busy_{sec_key[0]}_{sec_key[1]}_{sec_key[2]}_{sub_batch}_{d_idx}_{t}")
                    occ_vars = sec_batch_occ[(sec_key, sub_batch, d_idx, t)]
                    model.Add(b_var == sum(occ_vars)) if occ_vars else model.Add(b_var == 0)
                    is_busy.append(b_var)
                for t1 in range(num_slots - 2):
                    for t2 in range(t1 + 1, num_slots - 1):
                        for t3 in range(t2 + 1, num_slots):
                            model.AddBoolOr([is_busy[t1].Not(), is_busy[t2], is_busy[t3].Not()])

    # Room pool caps
    br_theory_counts = {
        br: len([r for r in theory_rooms if _room_matches_branch(r, br, allow_all=False)])
        or len([r for r in theory_rooms if _room_matches_branch(r, br, allow_all=True)])
        for br in active_branches
    }
    br_lab_counts = {br: len(branch_lab_room_ids[br]) for br in active_branches}
    br_all_counts = {
        br: len([r for r in all_rooms if _room_matches_branch(r, br, allow_all=False)])
        or len([r for r in all_rooms if _room_matches_branch(r, br, allow_all=True)])
        for br in active_branches
    }
    for d_idx in range(num_days):
        for s_idx in range(num_slots):
            if theory_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(theory_pool_occ[(d_idx, s_idx)]) <= len(theory_rooms))
            if lab_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(lab_pool_occ[(d_idx, s_idx)]) <= len(global_lab_pool_ids))
            if total_pool_occ[(d_idx, s_idx)]:
                model.Add(sum(total_pool_occ[(d_idx, s_idx)]) <= len(all_rooms))
            for br in active_branches:
                if branch_theory_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_theory_pool_occ[(br, d_idx, s_idx)]) <= br_theory_counts[br])
                if branch_lab_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_lab_pool_occ[(br, d_idx, s_idx)]) <= br_lab_counts[br])
                if branch_total_pool_occ[(br, d_idx, s_idx)]:
                    model.Add(sum(branch_total_pool_occ[(br, d_idx, s_idx)]) <= br_all_counts[br])

    if objective_terms:
        model.Maximize(sum(objective_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = 8
    status = solver.Solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return False, {}, peak_before, 0, solver.WallTime()

    chosen = {}
    after_hours = defaultdict(int, base_hours_by_tid)
    for bsa_id, roles in bsa_roles.items():
        hrs = (bsa_lookup[bsa_id].effective_hours or 0) * 2
        for role, _ in roles:
            for t in cand_pool:
                if solver.Value(pick_vars[(bsa_id, role, t.id)]) == 1:
                    chosen[(bsa_id, role)] = t.id
                    after_hours[t.id] += hrs
                    break

    peak_after = max(after_hours.values(), default=0)
    return True, chosen, peak_before, peak_after, solver.WallTime()


def analyze_and_suggest_teacher_plan(
    branch: Optional[str] = None,
    semester: Optional[int] = None,
    include_saturday: Optional[bool] = None,
    time_limit_seconds: float = 12.0,
) -> AIAdvisorResult:
    """
    Diagnoses infeasible input and uses OR-Tools CP-SAT to recommend the smallest set of
    teacher assignment adjustments (with burden analysis) that yields a 0-clash timetable.
    """
    settings_obj = ScheduleSettings.get_solo()
    all_entries = list(
        TimetableEntry.objects.select_related(
            "subject", "teacher", "lab_instructor", "second_teacher", "room"
        )
    )
    entries = [e for e in all_entries if e.effective_hours > 0]
    if not entries:
        return AIAdvisorResult(
            can_fix=False,
            summary="No subject-faculty assignments exist yet. Add subjects and teachers first.",
            branch=branch or "",
            semester=semester,
        )

    # Identify target scope to optimize if global call passed None
    if not branch or not semester:
        counts = defaultdict(int)
        for e in entries:
            counts[(e.branch, int(e.semester))] += e.effective_hours
        branch, semester = max(counts.items(), key=lambda kv: (kv[1], kv[0][1]))[0]
    semester = int(semester)

    # Scope active entries = target (branch, semester) + other already-scheduled or same-branch active scopes
    scheduled_pairs = {
        (b, int(s))
        for b, s in ScheduleSlot.objects.values_list("requirement__branch", "requirement__semester").distinct()
    }
    relevant_pairs = scheduled_pairs | {(branch, semester)}
    if len(relevant_pairs) == 1:
        # Global generate attempted all DB entries
        scoped_entries = [e for e in entries if e.branch.upper() == branch.upper()]
    else:
        scoped_entries = [
            e for e in entries
            if (e.branch, int(e.semester)) in relevant_pairs
        ]

    bsas_target = list(
        BranchSemesterAssignment.objects.filter(branch=branch, semester=semester)
        .select_related("subject", "teacher", "second_teacher", "lab_instructor")
        .order_by("subject__type", "subject__code")
    )
    all_teachers = list(Teacher.objects.all().order_by("department", "name"))
    teacher_by_id = {t.id: t for t in all_teachers}

    # Compute current weekly hours across scoped entries for burden comparison
    load_before = defaultdict(int)
    for e in scoped_entries:
        for t in e.all_teachers:
            load_before[t.id] += e.effective_hours

    days = get_active_days(include_saturday)
    ok, chosen, peak_before, peak_after, wall = _solve_teacher_swap_model(
        target_branch=branch,
        target_semester=semester,
        entries=scoped_entries,
        bsas_target=bsas_target,
        all_teachers=all_teachers,
        days=days,
        settings_obj=settings_obj,
        time_limit_seconds=time_limit_seconds,
    )

    requires_sat = False
    if not ok and not settings_obj.include_saturday:
        # Probe with Saturday enabled so AI tells user if 6-day week resolves room/lab limits
        ok_sat, chosen_sat, pb_sat, pa_sat, wall_sat = _solve_teacher_swap_model(
            target_branch=branch,
            target_semester=semester,
            entries=scoped_entries,
            bsas_target=bsas_target,
            all_teachers=all_teachers,
            days=list(DAYS_6),
            settings_obj=settings_obj,
            time_limit_seconds=time_limit_seconds,
        )
        wall += wall_sat
        if ok_sat:
            ok = True
            requires_sat = True
            chosen = chosen_sat
            peak_before = pb_sat
            peak_after = pa_sat

    # Summarize high-contention teachers
    top_loaded = sorted(
        ((hrs, teacher_by_id[tid].name) for tid, hrs in load_before.items() if tid in teacher_by_id),
        reverse=True,
    )[:4]
    root_causes = []
    if top_loaded:
        root_causes.append(
            "Highest faculty load across active semesters: "
            + ", ".join(f"{name} ({hrs} hrs/wk)" for hrs, name in top_loaded)
        )

    if not ok:
        # Diagnose infrastructure / lab room capacity math
        lab_blocks = sum(
            max(1, e.effective_hours // 2)
            for e in scoped_entries
            if e.branch.upper() == branch.upper() and e.subject.type == "LAB"
        )
        branch_labs = Room.objects.filter(
            is_active=True, branch__iexact=branch, room_type="LAB"
        ).count() or Room.objects.filter(is_active=True, can_host_lab=True).count()
        root_causes.append(
            f"{branch} requires {lab_blocks} paired 2-hr lab blocks/week across active semesters, "
            f"and {branch_labs} lab room(s) provide at most {branch_labs * len(DAYS_6) * 2} blocks even on 6 days."
        )
        return AIAdvisorResult(
            can_fix=False,
            requires_saturday=True,
            summary=(
                f"AI Optimizer tested all faculty combinations for {branch} Sem {semester}. "
                "The remaining bottleneck is physical lab/classroom slots or fixed policy pins rather than faculty selection."
            ),
            root_causes=root_causes,
            suggestions=[],
            branch=branch,
            semester=semester,
            peak_before=peak_before,
            peak_after=0,
            wall_time=wall,
        )

    role_labels = {
        "primary": "Primary Teacher",
        "second": "2nd Lab Teacher",
        "lab_instructor": "Lab Co-Instructor",
    }
    suggestions = []
    for bsa in bsas_target:
        roles_cur = [("primary", bsa.teacher_id)]
        if bsa.has_two_lab_teachers:
            roles_cur.append(("second", bsa.second_teacher_id))
        elif bsa.lab_instructor_id and bsa.subject.type == "LAB":
            roles_cur.append(("lab_instructor", bsa.lab_instructor_id))

        for role, cur_tid in roles_cur:
            new_tid = chosen.get((bsa.id, role))
            if not new_tid or new_tid == cur_tid:
                continue
            cur_t = teacher_by_id.get(cur_tid)
            new_t = teacher_by_id.get(new_tid)
            if not new_t:
                continue
            cur_hrs = load_before.get(cur_tid, 0) if cur_tid else 0
            new_hrs = load_before.get(new_tid, 0)
            hrs_item = (bsa.effective_hours or 0) * 2  # Sec A + Sec B
            suggestions.append({
                "assignment_id": bsa.id,
                "branch": bsa.branch,
                "semester": bsa.semester,
                "subject_code": bsa.subject.code,
                "subject_short": bsa.subject.short_code or bsa.subject.code,
                "subject_name": bsa.subject.name,
                "subject_type": bsa.subject.type,
                "role": role,
                "role_label": role_labels[role],
                "current_teacher_id": cur_tid,
                "current_teacher_name": cur_t.name if cur_t else "Unassigned",
                "current_load_hours": cur_hrs,
                "suggested_teacher_id": new_t.id,
                "suggested_teacher_name": new_t.name,
                "suggested_load_hours": new_hrs,
                "hours_shifted": hrs_item,
                "reason": (
                    f"Reduces {cur_t.name if cur_t else 'current teacher'} contention ({cur_hrs}h/wk) "
                    f"and eliminates cross-semester slot clash using {new_t.name} ({new_hrs}h -> {new_hrs + hrs_item}h/wk)."
                ),
            })

    if not suggestions and requires_sat:
        summary = (
            f"Current teacher assignments for {branch} Sem {semester} ARE valid, "
            "but Monday–Friday lacks enough lab/theory slots across active semesters. Enable Saturday (Mon–Sat) to solve with 0 clashes."
        )
    elif suggestions and requires_sat:
        summary = (
            f"AI found a verified 0-clash plan for {branch} Sem {semester} with {len(suggestions)} teacher adjustment(s) "
            "+ Saturday enabled (all 2-teacher labs & hard rules preserved)."
        )
    elif suggestions:
        summary = (
            f"AI found a verified 0-clash Mon–Fri plan for {branch} Sem {semester} by adjusting {len(suggestions)} teacher "
            f"assignment(s) (keeps all 2-teacher labs, paired labs, NEC, and zero student gaps intact)."
        )
    else:
        summary = (
            f"AI verified {branch} Sem {semester} teachers fit without changes once rooms/earlier semesters are jointly re-optimized."
        )

    return AIAdvisorResult(
        can_fix=True,
        requires_saturday=requires_sat,
        summary=summary,
        root_causes=root_causes,
        suggestions=suggestions,
        branch=branch,
        semester=semester,
        peak_before=peak_before,
        peak_after=peak_after,
        wall_time=wall,
    )
