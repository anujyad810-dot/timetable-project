import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .models import PolicyVersion, ScheduleSettings, SchedulingRule, TimetableEntry
from .schedule_config import DAYS_6, TEACHING_SLOTS

DAY_ALIASES: Dict[str, str] = {
    "MON": "Monday",
    "MONDAY": "Monday",
    "TUE": "Tuesday",
    "TUES": "Tuesday",
    "TUESDAY": "Tuesday",
    "WED": "Wednesday",
    "WEDNESDAY": "Wednesday",
    "THU": "Thursday",
    "THUR": "Thursday",
    "THURS": "Thursday",
    "THURSDAY": "Thursday",
    "FRI": "Friday",
    "FRIDAY": "Friday",
    "SAT": "Saturday",
    "SATURDAY": "Saturday",
}

SHORT_DAY_MAP: Dict[str, str] = {
    "Monday": "Mon",
    "Tuesday": "Tue",
    "Wednesday": "Wed",
    "Thursday": "Thu",
    "Friday": "Fri",
    "Saturday": "Sat",
}

# Slot index -> (start_24h, end_24h)
SLOT_HOUR_BOUNDS: List[Tuple[int, int]] = [
    (10, 11),  # 0: 10:00 AM - 11:00 AM
    (11, 12),  # 1: 11:00 AM - 12:00 PM
    (12, 13),  # 2: 12:00 PM - 01:00 PM
    (14, 15),  # 3: 02:00 PM - 03:00 PM
    (15, 16),  # 4: 03:00 PM - 04:00 PM
    (16, 17),  # 5: 04:00 PM - 05:00 PM
    (17, 18),  # 6: 05:00 PM - 06:00 PM
]


def parse_days_input(raw) -> List[str]:
    """Parses 'MON/THU/FRI', 'MON,THU', or list into canonical day names."""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        tokens = [str(x).strip() for x in raw if str(x).strip()]
    else:
        txt = str(raw).strip()
        if not txt or txt.upper() in ("NONE", "NULL", "NAN", "-"):
            return []
        if txt.upper() == "ALL":
            return list(DAYS_6)
        tokens = [t.strip() for t in re.split(r"[,/|;\s]+", txt) if t.strip()]

    days: List[str] = []
    for tok in tokens:
        canon = DAY_ALIASES.get(tok.upper())
        if not canon:
            raise ValueError(f"Unknown day token '{tok}'. Expected MON/TUE/WED/THU/FRI/SAT.")
        if canon not in days:
            days.append(canon)
    return days


def _to_24h(hour: int, ampm: Optional[str]) -> int:
    if ampm:
        ap = ampm.upper()
        if ap == "PM" and hour < 12:
            return hour + 12
        if ap == "AM" and hour == 12:
            return 0
    return hour


def parse_time_range_to_slot_indices(raw: str) -> Tuple[List[int], bool]:
    """
    Parses a time range string ('10:00-12:00', '14:00-16:00', '10:00 AM - 11:00 AM',
    'MORNING', 'AFTERNOON') into (matching TEACHING_SLOTS indices, overlaps_lunch).
    """
    if not raw:
        return [], False
    txt = str(raw).strip()
    if not txt or txt.upper() in ("NONE", "NULL", "NAN", "-"):
        return [], False
    upper = txt.upper()
    if upper == "MORNING":
        return [0, 1, 2], False
    if upper == "AFTERNOON":
        return [3, 4, 5, 6], False

    if txt in TEACHING_SLOTS:
        return [TEACHING_SLOTS.index(txt)], False

    m = re.match(
        r"^\s*(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?\s*(?:[-–]+|\bto\b)\s*(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?\s*$",
        txt,
        re.IGNORECASE,
    )
    if not m:
        raise ValueError(
            f"Invalid time range '{raw}'. Use 24-hr format like '10:00-12:00' or '14:00-16:00'."
        )

    h1 = _to_24h(int(m.group(1)), m.group(3))
    h2 = _to_24h(int(m.group(4)), m.group(6))
    # Handle 12-hr college notation without AM/PM (e.g. '2:00-4:00' -> 14:00-16:00)
    if not m.group(3) and 1 <= h1 <= 6:
        h1 += 12
    if not m.group(6) and 1 <= h2 <= 6:
        h2 += 12

    if h2 <= h1:
        raise ValueError(f"Time range end must be after start in '{raw}'.")

    indices = [
        idx
        for idx, (s_h, e_h) in enumerate(SLOT_HOUR_BOUNDS)
        if s_h >= h1 and e_h <= h2
    ]
    touches_lunch = (h1 < 14) and (h2 > 13)
    if not indices and not touches_lunch:
        raise ValueError(
            f"Time range '{raw}' falls outside college hours (10:00-18:00)."
        )
    return indices, touches_lunch


def ensure_default_policy_version() -> str:
    settings_obj = ScheduleSettings.get_solo()
    code = settings_obj.active_policy_version or "2026-ODD"
    PolicyVersion.objects.get_or_create(
        code=code,
        defaults={"name": settings_obj.session_name or code, "is_active": True},
    )
    return code


def rule_matches_entry(rule: SchedulingRule, entry: TimetableEntry) -> bool:
    if rule.branch and rule.branch.upper() != "ALL":
        if entry.branch.upper() != rule.branch.upper():
            return False
    if rule.semester is not None and int(entry.semester) != int(rule.semester):
        return False
    if rule.section and rule.section.upper() != "ALL":
        if entry.section.upper() != rule.section.upper():
            return False
    if rule.subject_code and rule.subject_code.upper() != "ALL":
        target = rule.subject_code.strip().upper()
        if entry.subject.code.strip().upper() != target and (entry.subject.short_code or "").strip().upper() != target:
            return False
    return True


@dataclass
class CompiledEntryRules:
    allowed_days: Optional[Set[str]] = None
    allowed_slots: Optional[Set[int]] = None
    hard_blocked_pairs: Set[Tuple[str, int]] = field(default_factory=set)
    soft_preferred_days: Dict[str, int] = field(default_factory=dict)
    soft_preferred_slots: Dict[int, int] = field(default_factory=dict)
    soft_blocked_pairs: Dict[Tuple[str, int], int] = field(default_factory=dict)
    max_per_day_override: Optional[int] = None
    pin_rule_labels: List[str] = field(default_factory=list)


def compile_rules_for_entries(
    entries: List[TimetableEntry],
    days: List[str],
    policy_version: Optional[str] = None,
) -> Tuple[Dict[int, CompiledEntryRules], List[SchedulingRule], List[str]]:
    """
    Loads active SchedulingRules for policy_version and compiles them per entry,
    detecting immediate rule contradictions with plain-language conflict messages.
    """
    pv = policy_version or ensure_default_policy_version()
    active_rules = list(
        SchedulingRule.objects.select_related("teacher")
        .filter(policy_version=pv, is_active=True)
        .order_by("-strength", "id")
    )

    compiled: Dict[int, CompiledEntryRules] = {e.id: CompiledEntryRules() for e in entries}
    errors: List[str] = []

    # Track hard pins per (teacher, day, slot) to detect direct cross-section pin collisions
    teacher_pin_claims = defaultdict(list)  # (teacher_id, day, s_idx) -> [(entry, rule_label)]
    teacher_hard_blocks = defaultdict(dict)  # (teacher_id, day, s_idx) -> rule_label

    for rule in active_rules:
        rtype = "PIN_DAYS" if (rule.rule_type or "").upper() == "PIN_DAY" else rule.rule_type
        if rtype == "AUTO":
            continue

        try:
            r_days = parse_days_input(rule.allowed_days) or list(days)
            r_slots, touches_lunch = parse_time_range_to_slot_indices(rule.time_range)
        except ValueError as exc:
            errors.append(f"Rule {rule.rule_code or rule.id}: {exc}")
            continue

        if rtype == "BLOCK_TEACHER" and rule.teacher_id:
            target_slots = r_slots if (r_slots or touches_lunch) else list(range(len(TEACHING_SLOTS)))
            for d in r_days:
                for s in target_slots:
                    if rule.strength == "HARD":
                        teacher_hard_blocks[(rule.teacher_id, d, s)] = rule.notes or rule.rule_code or "BLOCK_TEACHER"

        for entry in entries:
            cr = compiled[entry.id]

            # Teacher-targeted rules match by teacher_id regardless of subject_code
            if rtype in ("BLOCK_TEACHER", "TEACHER_TIME_PREFERENCE"):
                if rule.teacher_id and rule.teacher_id not in entry.teacher_id_set:
                    continue
                if not rule_matches_entry(rule, entry):
                    continue
            elif not rule_matches_entry(rule, entry):
                continue

            if rtype in ("PIN_DAYS", "PIN_TIME", "PIN_DAY_AND_TIME"):
                if rule.strength == "HARD":
                    if rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME"):
                        day_set = set(parse_days_input(rule.allowed_days))
                        if day_set:
                            cr.allowed_days = day_set if cr.allowed_days is None else (cr.allowed_days & day_set)
                    if rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and r_slots:
                        slot_set = set(r_slots)
                        cr.allowed_slots = slot_set if cr.allowed_slots is None else (cr.allowed_slots & slot_set)
                    elif rtype in ("PIN_TIME", "PIN_DAY_AND_TIME") and touches_lunch and not r_slots:
                        errors.append(
                            f"{entry.subject.short_code or entry.subject.code} ({entry.branch} Sem {entry.semester} Sec {entry.section}) "
                            f"cannot be pinned to {rule.time_range} because it falls inside Lunch Break (13:00–14:00)."
                        )
                    cr.pin_rule_labels.append(rule.rule_code or rule.notes or rtype)
                else:
                    if rtype in ("PIN_DAYS", "PIN_DAY_AND_TIME"):
                        for d in parse_days_input(rule.allowed_days):
                            cr.soft_preferred_days[d] = cr.soft_preferred_days.get(d, 0) + rule.penalty_weight
                    if rtype in ("PIN_TIME", "PIN_DAY_AND_TIME"):
                        for s in r_slots:
                            cr.soft_preferred_slots[s] = cr.soft_preferred_slots.get(s, 0) + rule.penalty_weight

            elif rtype == "BLOCK_SLOTS":
                for d in r_days:
                    for s in r_slots:
                        if rule.strength == "HARD":
                            cr.hard_blocked_pairs.add((d, s))
                        else:
                            cr.soft_blocked_pairs[(d, s)] = cr.soft_blocked_pairs.get((d, s), 0) + rule.penalty_weight

            elif rtype == "BLOCK_TEACHER":
                target_slots = r_slots if (r_slots or touches_lunch) else list(range(len(TEACHING_SLOTS)))
                for d in r_days:
                    for s in target_slots:
                        if rule.strength == "HARD":
                            cr.hard_blocked_pairs.add((d, s))
                        else:
                            cr.soft_blocked_pairs[(d, s)] = cr.soft_blocked_pairs.get((d, s), 0) + rule.penalty_weight

            elif rtype == "TEACHER_TIME_PREFERENCE":
                for s in r_slots:
                    cr.soft_preferred_slots[s] = cr.soft_preferred_slots.get(s, 0) + rule.penalty_weight

            elif rtype == "MAX_PER_DAY" and rule.max_per_day:
                if rule.strength == "HARD":
                    cr.max_per_day_override = (
                        rule.max_per_day
                        if cr.max_per_day_override is None
                        else min(cr.max_per_day_override, rule.max_per_day)
                    )

    # Check empty day/slot domains and direct pinned teacher collisions
    for entry in entries:
        cr = compiled[entry.id]
        subj_lbl = entry.subject.short_code or entry.subject.code
        eff_days = list(cr.allowed_days) if cr.allowed_days is not None else list(days)
        eff_slots = list(cr.allowed_slots) if cr.allowed_slots is not None else list(range(len(TEACHING_SLOTS)))

        if not eff_days:
            errors.append(
                f"{subj_lbl} ({entry.branch} Sem {entry.semester} Sec {entry.section}) has 0 allowed days after intersecting HARD PIN_DAYS rules."
            )
            continue
        if not eff_slots:
            errors.append(
                f"{subj_lbl} ({entry.branch} Sem {entry.semester} Sec {entry.section}) has 0 allowed time slots after intersecting HARD PIN_TIME rules."
            )
            continue

        # Count valid unblocked slots remaining
        valid_pairs = [
            (d, s)
            for d in eff_days
            for s in eff_slots
            if (d, s) not in cr.hard_blocked_pairs
        ]
        if len(valid_pairs) < entry.effective_hours and cr.pin_rule_labels:
            t_name = entry.effective_teacher.name if entry.effective_teacher else "Unassigned"
            reasons = []
            for d in eff_days:
                for s in eff_slots:
                    if (d, s) in cr.hard_blocked_pairs and entry.teacher_id_set:
                        for tid_chk in entry.teacher_id_set:
                            blk = teacher_hard_blocks.get((tid_chk, d, s))
                            if blk:
                                reasons.append(f"{SHORT_DAY_MAP.get(d, d)} {TEACHING_SLOTS[s]} blocked for {t_name} ({blk})")
                                break
            reason_txt = f" ({'; '.join(reasons[:2])})" if reasons else ""
            errors.append(
                f"{subj_lbl} ({entry.branch} Sem {entry.semester} Sec {entry.section}) requires {entry.effective_hours} hrs/week, "
                f"but pinned rules only leave {len(valid_pairs)} usable slot(s){reason_txt}."
            )

        # If pinned tightly to exact (day, slot) pairs, record teacher claims to explain clashes clearly
        if entry.effective_teacher_id and len(eff_days) * len(eff_slots) <= entry.effective_hours:
            for d in eff_days:
                for s in eff_slots:
                    teacher_pin_claims[(entry.effective_teacher_id, d, s)].append(
                        (entry, ", ".join(cr.pin_rule_labels) or "PIN")
                    )

    for (tid, d, s), claims in teacher_pin_claims.items():
        if len(claims) > 1:
            e1, _ = claims[0]
            e2, _ = claims[1]
            tname = e1.effective_teacher.name if e1.effective_teacher else "Teacher"
            s1 = e1.subject.short_code or e1.subject.code
            slot_lbl = TEACHING_SLOTS[s]
            errors.append(
                f"{s1} ({e1.branch} Sem {e1.semester} Sec {e1.section}) cannot fit on {SHORT_DAY_MAP.get(d, d)} {slot_lbl} "
                f"because {tname} is busy in {e2.branch} Sem {e2.semester} Sec {e2.section} ({e2.subject.short_code or e2.subject.code})."
            )

    return compiled, active_rules, errors
