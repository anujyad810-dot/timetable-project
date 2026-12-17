from collections import defaultdict
from typing import Optional, Tuple

from django.db import transaction

from .models import BranchSemesterAssignment, ScheduleSlot, TimetableEntry
from .schedule_config import SECTION_PAIRS


@transaction.atomic
def backfill_legacy_assignments() -> int:
    """
    Reconciles any legacy per-section TimetableEntry rows (from earlier deploys)
    into canonical BranchSemesterAssignment records, syncs Sections A & B, and
    removes orphaned pre-upgrade ScheduleSlots that lack a paired section.
    """
    promoted = 0
    existing_bsa = {
        (a.branch, a.semester, a.subject_id)
        for a in BranchSemesterAssignment.objects.all()
    }

    legacy_by_bs = defaultdict(list)
    for entry in TimetableEntry.objects.select_related("subject", "teacher", "lab_instructor", "room"):
        if (entry.branch, entry.semester, entry.subject_id) not in existing_bsa:
            legacy_by_bs[(entry.branch, entry.semester, entry.subject_id)].append(entry)

    for (br, sem, _sid), group in legacy_by_bs.items():
        # Prefer Section A as primary, Section B for room_sec_b / co-instructor
        sec_a = next((e for e in group if e.section == "A"), group[0])
        sec_b = next((e for e in group if e.section == "B"), None)
        BranchSemesterAssignment.objects.update_or_create(
            branch=br,
            semester=sem,
            subject=sec_a.subject,
            defaults={
                "teacher": sec_a.teacher,
                "lab_instructor": sec_b.lab_instructor if sec_b else sec_a.lab_instructor,
                "room": sec_a.room,
                "room_sec_b": (sec_b.room if (sec_b and sec_a.subject.type != "LAB") else None),
                "weekly_hours": sec_a.weekly_hours,
            },
        )
        promoted += 1

    if promoted:
        sync_branch_semester_to_sections()

    # Clean up any stale unpaired ScheduleSlots left over from pre-sync runs
    slots_by_bs = defaultdict(set)
    for sl in ScheduleSlot.objects.select_related("requirement").filter(requirement__subject__type="LAB"):
        slots_by_bs[(sl.requirement.branch, sl.requirement.semester)].add(sl.requirement.section)
    for (br, sem), secs in slots_by_bs.items():
        if secs != {"A", "B"}:
            ScheduleSlot.objects.filter(
                requirement__branch=br, requirement__semester=sem
            ).delete()

    return promoted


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
