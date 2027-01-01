"""
Centralized Timetable Configuration (MITS Gwalior).
All day mappings, time slots, lunch break, NEC rules, and section-pairing rules
are defined here so the CP-SAT solver remains data-driven rather than hard-coded.
"""

from typing import Dict, List, Optional, Tuple

DAYS_5: List[str] = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
DAYS_6: List[str] = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]

SLOT_1 = "10:00 AM – 11:00 AM"
SLOT_2 = "11:00 AM – 12:00 PM"
SLOT_3 = "12:00 PM – 01:00 PM"
LUNCH_SLOT = "01:00 PM – 02:00 PM"
SLOT_4 = "02:00 PM – 03:00 PM"
SLOT_5 = "03:00 PM – 04:00 PM"
SLOT_6 = "04:00 PM – 05:00 PM"
SLOT_7 = "05:00 PM – 06:00 PM"

# 7 teachable 1-hour slots (LUNCH_SLOT is hard-blocked)
TEACHING_SLOTS: List[str] = [SLOT_1, SLOT_2, SLOT_3, SLOT_4, SLOT_5, SLOT_6, SLOT_7]

# 8 columns shown in Timetable View & PDF
DISPLAY_SLOTS: List[str] = [
    SLOT_1,
    SLOT_2,
    SLOT_3,
    LUNCH_SLOT,
    SLOT_4,
    SLOT_5,
    SLOT_6,
    SLOT_7,
]

# Valid 2-hour contiguous lab start indices in TEACHING_SLOTS:
# 0 -> [10-12], 1 -> [11-1], 3 -> [2-4], 4 -> [3-5], 5 -> [4-6]
# Index 2 (12-1 -> 2-3) is excluded so labs never span the 1-2 PM lunch break.
LAB_START_INDICES: List[int] = [0, 1, 3, 4, 5]

# Configurable NEC (Novel Engaging Course) schedule:
# One fixed day per academic year (distinct across years), targeting 5 PM - 6 PM.
DEFAULT_NEC_DAY_BY_YEAR: Dict[str, str] = {
    "1": "Monday",
    "2": "Tuesday",
    "3": "Wednesday",
    "4": "Thursday",
}
DEFAULT_NEC_TIME_SLOT: str = SLOT_7  # 05:00 PM – 06:00 PM

# Paired sections within each (branch, semester)
SECTION_PAIRS: List[Tuple[str, str]] = [("A", "B")]

# Earlier slots receive higher preference weight to keep student schedules compact
SLOT_WEIGHTS: Dict[int, int] = {
    0: 12,  # 10-11 AM
    1: 12,  # 11-12 PM
    2: 10,  # 12-1 PM
    3: 10,  # 2-3 PM
    4: 8,   # 3-4 PM
    5: 4,   # 4-5 PM
    6: 0,   # 5-6 PM
}


def default_nec_day_by_year() -> Dict[str, str]:
    return dict(DEFAULT_NEC_DAY_BY_YEAR)


def get_year_for_semester(semester: int) -> int:
    """Maps semesters 1-2 -> Year 1, 3-4 -> Year 2, 5-6 -> Year 3, 7-8 -> Year 4."""
    return (int(semester) + 1) // 2


def normalize_nec_day_map(raw_map: Optional[Dict]) -> Dict[int, str]:
    merged = {int(k): v for k, v in DEFAULT_NEC_DAY_BY_YEAR.items()}
    if raw_map:
        for k, v in raw_map.items():
            if v:
                merged[int(k)] = str(v).strip()
    return merged


def validate_nec_config(
    nec_day_by_year: Dict[int, str],
    nec_time_slot: str,
    active_days: List[str],
    active_years: Optional[List[int]] = None,
) -> List[str]:
    """
    Validates that:
      - nec_time_slot is a valid teaching slot (not the lunch break),
      - every active year has exactly one configured NEC day in active_days,
      - NEC days are strictly distinct across different years.
    """
    errors: List[str] = []
    if nec_time_slot not in TEACHING_SLOTS:
        errors.append(
            f"Invalid NEC time slot '{nec_time_slot}'. Must be one of {TEACHING_SLOTS} (cannot be lunch break)."
        )

    years_to_check = sorted(active_years) if active_years is not None else sorted(nec_day_by_year.keys())
    used_days: Dict[str, int] = {}
    for yr in years_to_check:
        day = nec_day_by_year.get(yr)
        if not day:
            errors.append(f"Year {yr} is missing a configured NEC day.")
            continue
        if day not in active_days:
            errors.append(
                f"Year {yr} NEC day '{day}' is not in active working days ({', '.join(active_days)})."
            )
            continue
        if day in used_days:
            errors.append(
                f"NEC day conflict: Year {used_days[day]} and Year {yr} are both assigned '{day}'. "
                "Each year must have a distinct fixed NEC day."
            )
        else:
            used_days[day] = yr
    return errors


def supports_second_lab_teacher(branch: Optional[str], semester: Optional[int]) -> bool:
    """
    Returns True for CSE Semester 3 and CSE even semesters (2, 4, 6),
    where labs support an optional second teacher assigned to both Sec A and Sec B.
    """
    if not branch or semester is None:
        return False
    return str(branch).strip().upper() == "CSE" and int(semester) in (2, 3, 4, 6)

