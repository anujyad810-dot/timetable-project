from typing import Optional, Tuple

from django.db import transaction

from .models import BranchSemesterAssignment, TimetableEntry
from .schedule_config import SECTION_PAIRS


@transaction.atomic
def sync_branch_semester_to_sections(
    branch: Optional[str] = None,
    semester: Optional[int] = None,
) -> Tuple[int, int]:
    """
    Mirrors canonical single-input BranchSemesterAssignment rows into paired
    Section A and Section B TimetableEntry rows so coordinators never enter
    section-wise duplicate data, while allowing separate Theory classrooms
    for Section A (room) and Section B (room_sec_b).
    """
    qs = BranchSemesterAssignment.objects.select_related(
        "subject", "teacher", "lab_instructor", "room", "room_sec_b"
    )
    if branch is not None:
        qs = qs.filter(branch=branch)
    if semester is not None:
        qs = qs.filter(semester=int(semester))

    assignments = list(qs)
    target_pairs = sorted({(a.branch, a.semester) for a in assignments})
    if branch is not None and semester is not None and (branch, int(semester)) not in target_pairs:
        target_pairs.append((branch, int(semester)))

    sections = [sec for pair in SECTION_PAIRS for sec in pair]
    keep_keys = set()
    synced = 0

    for a in assignments:
        for sec in sections:
            co_instructor = a.lab_instructor if sec == sections[1] else None
            if sec == sections[0]:
                sec_room = a.room
            else:
                # Labs are shared (auto-assigned or shared lab), whereas Theory/Project classrooms differ by section
                sec_room = None if a.subject.type == "LAB" else a.room_sec_b

            TimetableEntry.objects.update_or_create(
                branch=a.branch,
                semester=a.semester,
                section=sec,
                subject=a.subject,
                batch="ALL",
                defaults={
                    "teacher": a.teacher,
                    "lab_instructor": co_instructor,
                    "room": sec_room,
                    "weekly_hours": a.weekly_hours,
                },
            )
            keep_keys.add((a.branch, a.semester, sec, a.subject_id))
            synced += 1

    deleted = 0
    for br, sem in target_pairs:
        for entry in TimetableEntry.objects.filter(branch=br, semester=sem, batch="ALL"):
            if (entry.branch, entry.semester, entry.section, entry.subject_id) not in keep_keys:
                entry.delete()
                deleted += 1

    return synced, deleted
