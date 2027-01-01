from collections import defaultdict
from functools import wraps

from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.db import IntegrityError, transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Table, TableStyle

from .ai_advisor import analyze_and_suggest_teacher_plan

from .batch_rotation import apply_and_solve_batch_rotation
from .importer import (
    build_error_report_xlsx,
    build_preview_workspace_from_db,
    build_sample_template_xlsx,
    build_template_01_allocations,
    build_template_02_constraints,
    build_template_03_teachers_availability,
    build_template_04_rooms,
    commit_import_payload,
    commit_preview_workspace,
    dry_run_import,
    validate_four_templates,
    validate_preview_workspace,
)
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
    ensure_default_policy_version,
    parse_days_input,
    parse_time_range_to_slot_indices,
)
from .sync import backfill_legacy_assignments, sync_branch_semester_to_sections
from .solver import (
    DISPLAY_SLOTS,
    LUNCH_SLOT,
    TEACHING_SLOTS,
    _is_true_lab_room,
    audit_schedule,
    get_active_days,
    is_semprof_subject,
    solve_global_timetable,
    solve_with_smart_fallback,
)
from .schedule_config import (
    DAYS_5,
    DAYS_6,
    DEFAULT_NEC_TIME_SLOT,
    normalize_nec_day_map,
    supports_second_lab_teacher,
    validate_nec_config,
)


def _store_ai_advice_on_failure(request, branch=None, semester=None):
    """Computes CP-SAT AI teacher-swap suggestions and stores them in session."""
    advice = analyze_and_suggest_teacher_plan(
        branch=branch,
        semester=int(semester) if semester is not None else None,
    )
    request.session["ai_teacher_advice"] = advice.to_session_dict()
    return advice


def _apply_ai_suggestions_and_solve(request, fallback_branch=None, fallback_semester=None):
    """Applies session AI teacher suggestions (and optional Saturday toggle) and runs CP-SAT."""
    advice = request.session.get("ai_teacher_advice") or {}
    suggestions = advice.get("suggestions") or []
    target_branch = advice.get("branch") or fallback_branch
    target_sem = advice.get("semester") or fallback_semester
    if not suggestions and not advice.get("requires_saturday"):
        return None, "No pending AI teacher suggestions found to apply."

    with transaction.atomic():
        for sug in suggestions:
            bsa = BranchSemesterAssignment.objects.filter(pk=sug.get("assignment_id")).first()
            if not bsa:
                continue
            role = sug.get("role")
            new_tid = sug.get("suggested_teacher_id")
            if role == "primary":
                bsa.teacher_id = new_tid
            elif role == "second":
                bsa.second_teacher_id = new_tid
            elif role == "lab_instructor":
                bsa.lab_instructor_id = new_tid
            bsa.save()
        if advice.get("requires_saturday"):
            cfg = ScheduleSettings.get_solo()
            cfg.include_saturday = True
            cfg.save()

    if target_branch and target_sem:
        sync_branch_semester_to_sections(branch=target_branch, semester=int(target_sem))
        res = solve_with_smart_fallback(
            branch=target_branch, semester=int(target_sem), section="A"
        )
    else:
        sync_branch_semester_to_sections()
        res = solve_with_smart_fallback()

    if res.success:
        request.session.pop("ai_teacher_advice", None)
        request.session.pop("teacher_workspace", None)
    return res, None


# --- RBAC Helpers ---

def is_teacher_user(user) -> bool:
    return bool(
        user.is_authenticated
        and (user.is_superuser or user.groups.filter(name="teacher_role").exists())
    )


def teacher_required(view_func):
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            messages.error(request, "Please log in with a Teacher / Coordinator account.")
            return redirect("teacher_login")
        if not is_teacher_user(request.user):
            messages.error(request, "Access denied. Teacher / Coordinator role required.")
            return redirect("program_select")
        if request.session.get("role") == "student":
            messages.error(
                request,
                "You are currently in Student view mode. Log in as Teacher to edit or generate.",
            )
            return redirect("teacher_login")
        return view_func(request, *args, **kwargs)

    return _wrapped


# --- Account & Role Management ---

def splash_page(request):
    return render(request, "accounts/splash_page.html")


def role_select_page(request):
    return render(request, "accounts/role_select.html")


def select_role(request, role):
    if role == "teacher":
        request.session["role"] = "teacher"
        if is_teacher_user(request.user):
            return redirect("program_select")
        return redirect("teacher_login")
    request.session["role"] = "student"
    return redirect("program_select")


def teacher_login(request):
    if request.method == "POST":
        username = (request.POST.get("username") or "").strip()
        password = request.POST.get("password") or ""
        user = authenticate(request, username=username, password=password)
        if user and (user.is_superuser or user.groups.filter(name="teacher_role").exists()):
            login(request, user)
            request.session["role"] = "teacher"
            return redirect("program_select")
        messages.error(request, "Invalid credentials or account lacks Teacher / Coordinator access.")
    return render(request, "accounts/teacher_login.html")


def teacher_logout(request):
    logout(request)
    request.session.pop("role", None)
    messages.success(request, "Logged out successfully.")
    return redirect("role_select_page")


def program_select(request):
    can_manage = is_teacher_user(request.user) and request.session.get("role") == "teacher"

    if request.method == "POST":
        program = request.POST.get("program") or "B.Tech"
        branch = request.POST.get("branch")
        semester = request.POST.get("semester")
        section = request.POST.get("section") or ("A" if can_manage else None)

        if branch and semester and section:
            request.session["program"] = program
            request.session["branch"] = branch
            request.session["semester"] = int(semester)
            request.session["section"] = section

            if request.POST.get("action") == "view_history":
                return redirect("timetable_view")

            if can_manage:
                return redirect("teacher_input")
            return redirect("timetable_view")

        messages.error(request, "Please select Department, Semester, and Section.")

    # Query actually published timetables from ScheduleSlot
    generated_timetables = (
        ScheduleSlot.objects.filter(is_published=True)
        .values(
            "requirement__branch",
            "requirement__semester",
            "requirement__section",
        )
        .distinct()
        .order_by(
            "requirement__branch",
            "requirement__semester",
            "requirement__section",
        )
    )

    programs = Program.objects.all()
    branches = Branch.objects.all()
    db_semesters = sorted(
        set(Subject.objects.values_list("semester_id", flat=True))
        | {1, 3, 5, 7}
    )
    sections = sorted(
        set(TimetableEntry.objects.values_list("section", flat=True)) | {"A", "B"}
    )

    return render(
        request,
        "accounts/program_select.html",
        {
            "generated_timetables": generated_timetables,
            "programs": programs,
            "branches": branches,
            "semesters": db_semesters,
            "sections": sections,
            "can_manage": can_manage,
            "schedule_settings": ScheduleSettings.get_solo(),
        },
    )


def _format_slot_entry(item, pdf_mode: bool = False) -> str:
    req = item.requirement
    rm = item.room_obj
    room_name = rm.room_name if rm else ("Activity Hall" if req.is_nec_entry else "TBA")
    short_lbl = req.subject.short_code or req.subject.code

    # Compact comma format for sub-batches (B1..B8):
    # e.g. "B1, CP-15261106, YR+LA, PL1-LAB"
    if req.batch and req.batch != "ALL":
        t_parts = []
        if req.teacher:
            t_parts.append(req.teacher.display_initials)
        if req.lab_instructor and req.lab_instructor_id != req.teacher_id:
            t_parts.append(req.lab_instructor.display_initials)
        if req.second_teacher and req.second_teacher_id not in (req.teacher_id, req.lab_instructor_id):
            t_parts.append(req.second_teacher.display_initials)
        fac_init = "+".join(t_parts) if t_parts else "TBA"
        subj_part = (
            f"{short_lbl}-{req.subject.code}"
            if (req.subject.code and req.subject.code not in short_lbl)
            else short_lbl
        )
        line = f"{req.batch}, {subj_part}, {fac_init}, {room_name}"
        return f"<b>{line}</b>" if pdf_mode else line

    teacher_line = req.teacher_display
    if pdf_mode:
        return f"<b>{req.subject.name}</b> ({short_lbl})<br/>{teacher_line}<br/>({room_name})"
    return f"{req.subject.name} ({short_lbl})\n{teacher_line}\n({room_name})"


def _build_timetable_grid(branch: str, semester: int, section: str):
    days = get_active_days()
    time_slots = list(DISPLAY_SLOTS)
    timetable = {day: {slot: None for slot in time_slots} for day in days}
    for d in days:
        timetable[d][LUNCH_SLOT] = {"type": "LUNCH", "text": "LUNCH"}

    drafts = (
        ScheduleSlot.objects.filter(
            requirement__semester=int(semester),
            requirement__section=section,
            requirement__branch=branch,
            is_published=True,
        )
        .select_related(
            "requirement",
            "requirement__subject",
            "requirement__teacher",
            "requirement__lab_instructor",
            "requirement__second_teacher",
            "requirement__room",
            "assigned_room",
        )
        .order_by("requirement__batch")
    )

    grouped = defaultdict(list)
    for draft in drafts:
        if draft.day in timetable and draft.time_slot in timetable[draft.day]:
            grouped[(draft.day, draft.time_slot)].append(draft)

    for (day, slot), items in grouped.items():
        lines = []
        has_lab = False
        has_proj = False
        has_nec = False
        has_batch = False
        for item in items:
            req = item.requirement
            if req.batch and req.batch != "ALL":
                has_batch = True
            lines.append(_format_slot_entry(item, pdf_mode=False))
            if req.is_nec_entry:
                has_nec = True
            elif req.subject.type == "LAB":
                has_lab = True
            elif req.subject.type == "PROJECT_WORKSHOP":
                has_proj = True

        card_type = (
            "NEC"
            if has_nec
            else ("LAB" if has_lab else ("PROJECT" if has_proj else "THEORY"))
        )
        sep = "\n" if has_batch else "\n---\n"
        timetable[day][slot] = {
            "type": card_type,
            "text": sep.join(lines),
        }

    return {
        "timetable": timetable,
        "days": days,
        "time_slots": time_slots,
        "has_slots": drafts.exists(),
    }


def _collect_uploaded_four_files(request):
    file_map = {
        "allocations": request.FILES.get("allocations_file"),
        "constraints": request.FILES.get("constraints_file"),
        "teachers": request.FILES.get("teachers_file"),
        "rooms": request.FILES.get("rooms_file"),
    }
    parsed = {}
    for k, f in file_map.items():
        parsed[k] = (f.read(), f.name) if f else None
    return parsed


# --- Teacher Input Section (4-Template Excel Workflow + Single Input) ---

@teacher_required
def teacher_input(request):
    backfill_legacy_assignments()
    semester = request.session.get("semester")
    branch = request.session.get("branch")
    program = request.session.get("program") or "B.Tech"
    if not request.session.get("section"):
        request.session["section"] = "A"

    if not all([semester, branch]):
        messages.error(request, "Please select Program, Department, and Semester first.")
        return redirect("program_select")

    semester = int(semester)
    subjects = Subject.objects.filter(branch__name=branch, semester_id=semester).order_by(
        "type", "code"
    )
    if not subjects.exists():
        subjects = Subject.objects.filter(semester_id=semester).order_by("type", "code")

    teachers = Teacher.objects.all().order_by("department", "teacher_code", "name")
    rooms = Room.objects.filter(is_active=True, branch__iexact=branch).order_by("room_type", "room_name")
    is_third_year = semester in (5, 6)
    allow_second_lab_teacher = supports_second_lab_teacher(branch, semester)
    upload_errors = []

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "preview_upload":
            files_dict = _collect_uploaded_four_files(request)
            try:
                res = validate_four_templates(branch, semester, files_dict)
                if not res["is_valid"]:
                    upload_errors = res["errors"]
                    messages.error(
                        request,
                        f"Validation found {len(upload_errors)} error(s). Nothing was saved to the database.",
                    )
                else:
                    request.session["teacher_workspace"] = res["workspace"]
                    messages.success(
                        request,
                        "Uploaded sheets validated cleanly! Review or edit any item inline below before submitting.",
                    )
                    return redirect("teacher_preview")
            except Exception as exc:
                messages.error(request, f"Failed to parse uploaded Excel/CSV file: {exc}")

        elif action == "submit_four_sheets":
            files_dict = _collect_uploaded_four_files(request)
            missing_labels = [
                label
                for key, label in (
                    ("allocations", "01_allocations.xlsx"),
                    ("constraints", "02_constraints.xlsx"),
                    ("teachers", "03_teachers_availability.xlsx"),
                    ("rooms", "04_rooms.xlsx"),
                )
                if not files_dict.get(key)
            ]
            if missing_labels:
                messages.error(
                    request,
                    f"Please upload all 4 sheets together before submitting: missing {', '.join(missing_labels)}.",
                )
            else:
                try:
                    res = validate_four_templates(branch, semester, files_dict)
                    if not res["is_valid"]:
                        upload_errors = res["errors"]
                        messages.error(
                            request,
                            f"Validation failed with {len(upload_errors)} error(s). No partial data was saved.",
                        )
                    else:
                        counts = commit_preview_workspace(branch, semester, res["workspace"])
                        request.session["teacher_workspace"] = res["workspace"]
                        solve_res = solve_with_smart_fallback(branch=branch, semester=semester, section="A")
                        if solve_res.success:
                            request.session.pop("ai_teacher_advice", None)
                            messages.success(
                                request,
                                f"All 4 sheets saved (Allocations: {counts['allocations']}, Constraints: {counts['rules']}, "
                                f"Availability: {counts['teacher_availability']}, Rooms: {counts['rooms']}) — {solve_res.message}",
                            )
                            return redirect("teacher_input")
                        _store_ai_advice_on_failure(request, branch=branch, semester=semester)
                        messages.error(request, solve_res.message)
                        for diag in solve_res.diagnostics:
                            messages.error(request, diag)
                except Exception as exc:
                    messages.error(request, f"Submit failed: {exc}")

        elif action == "add":
            subject_id = request.POST.get("subject")
            teacher_id = request.POST.get("teacher_id") or None
            lab_instructor_id = request.POST.get("lab_instructor_id") or None
            raw_second_teacher_id = request.POST.get("second_teacher_id") or None
            room_id = request.POST.get("room_id") or None
            room_sec_b_id = request.POST.get("room_sec_b_id") or None
            duration = int(request.POST.get("duration") or 1)

            if not subject_id:
                messages.error(request, "Please select a subject.")
                return redirect("teacher_input")

            subj = get_object_or_404(Subject, pk=subject_id)
            is_nec_subj = bool(
                subj.is_nec
                or "NEC" in (subj.short_code or "").upper()
                or subj.code.upper().endswith("-NEC")
            )
            if not is_nec_subj and not teacher_id:
                messages.error(request, f"Primary teacher is required for '{subj.name}'.")
                return redirect("teacher_input")

            block_dur = 2 if subj.type == "LAB" else max(1, subj.session_duration)
            if block_dur == 2 and duration % 2 != 0:
                messages.error(
                    request,
                    f"'{subj.name}' runs in 2-hour contiguous blocks; weekly hours must be an even number (2, 4, or 6).",
                )
                return redirect("teacher_input")

            if is_third_year:
                # 3rd-year classes never ask for manual room input; rooms are auto-borrowed from free branch pool
                rm_a = None
                rm_b = None
            else:
                rm_a = get_object_or_404(Room, pk=room_id) if room_id else None
                allow_sec_b_room = subj.type != "LAB" or is_semprof_subject(subj)
                rm_b = (
                    get_object_or_404(Room, pk=room_sec_b_id)
                    if (room_sec_b_id and allow_sec_b_room)
                    else None
                )

                for sec_lbl, rm in (("Section A", rm_a), ("Section B", rm_b)):
                    if rm and rm.branch.upper() not in (branch.upper(), "ALL"):
                        messages.error(
                            request,
                            f"Branch mismatch for {sec_lbl}: room '{rm.display_label}' belongs to {rm.branch}, not {branch}.",
                        )
                        return redirect("teacher_input")
                    if rm and (subj.type == "THEORY" or is_semprof_subject(subj)) and (not rm.can_host_theory or _is_true_lab_room(rm)):
                        messages.error(
                            request,
                            f"Room type mismatch for {sec_lbl}: {subj.name} must be hosted in a Theory classroom, not LAB room {rm.room_name}.",
                        )
                        return redirect("teacher_input")
                    if rm and subj.type == "LAB" and not is_semprof_subject(subj):
                        ded_lab_count = Room.objects.filter(
                            is_active=True, branch__iexact=branch, room_type="LAB"
                        ).count()
                        if not rm.can_host_lab or (ded_lab_count >= 2 and not _is_true_lab_room(rm)):
                            messages.error(
                                request,
                                f"Room type mismatch for {sec_lbl}: {subj.name} (LAB) must be pinned to a LAB room, not {rm.room_name} ({rm.room_type}).",
                            )
                            return redirect("teacher_input")

            second_teacher_id = (
                raw_second_teacher_id
                if (allow_second_lab_teacher and subj.type == "LAB" and raw_second_teacher_id != teacher_id)
                else None
            )

            BranchSemesterAssignment.objects.update_or_create(
                branch=branch,
                semester=semester,
                subject=subj,
                defaults={
                    "teacher_id": teacher_id,
                    "lab_instructor_id": lab_instructor_id if (subj.type == "LAB" or is_nec_subj) else None,
                    "second_teacher_id": second_teacher_id,
                    "room": rm_a,
                    "room_sec_b": rm_b,
                    "weekly_hours": duration,
                },
            )
            sync_branch_semester_to_sections(branch=branch, semester=semester)
            messages.success(
                request,
                f"Saved {subj.name} ({duration} hrs/wk) for {branch} Sem {semester} and auto-synced to Section A & Section B.",
            )
            return redirect("teacher_input")

        elif action == "delete_entry":
            entry_id = request.POST.get("entry_id")
            BranchSemesterAssignment.objects.filter(
                pk=entry_id, branch=branch, semester=semester
            ).delete()
            sync_branch_semester_to_sections(branch=branch, semester=semester)
            ScheduleSlot.objects.filter(
                requirement__branch=branch, requirement__semester=semester
            ).delete()
            messages.success(request, "Removed subject assignment from both Section A and Section B.")
            return redirect("teacher_input")

        elif action == "reset":
            BranchSemesterAssignment.objects.filter(semester=semester, branch=branch).delete()
            TimetableEntry.objects.filter(semester=semester, branch=branch).delete()
            ScheduleSlot.objects.filter(
                requirement__semester=semester,
                requirement__branch=branch,
            ).delete()
            messages.success(request, f"Cleared all inputs and timetables for {branch} Sem {semester} (Sections A & B).")
            return redirect("teacher_input")

        elif action == "generate":
            sync_branch_semester_to_sections(branch=branch, semester=semester)
            if not TimetableEntry.objects.filter(semester=semester, branch=branch).exists():
                messages.error(request, "Please add subjects first!")
            else:
                return redirect("generate_timetable")

        elif action == "generate_global":
            sync_branch_semester_to_sections()
            res = solve_with_smart_fallback()
            if res.success:
                request.session.pop("ai_teacher_advice", None)
                messages.success(request, res.message)
                return redirect("timetable_view")
            _store_ai_advice_on_failure(request, branch=branch, semester=semester)
            for diag in res.diagnostics:
                messages.error(request, diag)
            messages.error(request, res.message)
            return redirect("teacher_input")

        elif action == "apply_ai_suggestions":
            res, err_msg = _apply_ai_suggestions_and_solve(
                request, fallback_branch=branch, fallback_semester=semester
            )
            if err_msg:
                messages.error(request, err_msg)
            elif res.success:
                messages.success(
                    request,
                    f"Applied AI teacher recommendations & generated 0-clash timetable: {res.message}",
                )
                return redirect("timetable_view")
            else:
                messages.error(request, res.message)
                for diag in res.diagnostics:
                    messages.error(request, diag)
            return redirect("teacher_input")

        elif action == "generate_batch_rotation":
            n_per_sec = max(1, min(4, int(request.POST.get("batches_per_section") or 4)))
            cfg = ScheduleSettings.get_solo()
            cfg.batches_per_section = n_per_sec
            cfg.save()
            rot_res = apply_and_solve_batch_rotation(
                branch=branch, semester=semester, batches_per_section=n_per_sec
            )
            if rot_res.success:
                request.session["batch_rotation_report"] = {
                    "branch": branch,
                    "semester": semester,
                    "leftover_notes": rot_res.leftover_notes,
                    "rounds": [
                        {
                            "section": r["section"],
                            "round_num": r["round_num"],
                            "day": r.get("day", ""),
                            "time_slot": r.get("time_slot", ""),
                            "assignments": [
                                f"{a['batch']}: {a['subject'].short_code or a['subject'].code} ({a['room'].room_name}, {a['teacher'].display_initials if a['teacher'] else 'TBA'})"
                                for a in r["assignments"]
                            ],
                        }
                        for r in rot_res.rotation_rounds
                    ],
                }
                messages.success(request, rot_res.message)
                for note in rot_res.leftover_notes:
                    messages.success(request, note)
            else:
                messages.error(request, rot_res.message)
                for diag in rot_res.diagnostics:
                    messages.error(request, diag)
            return redirect("teacher_input")

    entries = (
        BranchSemesterAssignment.objects.filter(semester=semester, branch=branch)
        .select_related(
            "subject", "teacher", "teacher_sec_b", "lab_instructor", "second_teacher", "room", "room_sec_b"
        )
        .order_by("subject__type", "subject__code")
    )

    tt_a = _build_timetable_grid(branch, semester, "A")
    tt_b = _build_timetable_grid(branch, semester, "B")
    rot_report = request.session.get("batch_rotation_report")
    if rot_report and (rot_report.get("branch") != branch or int(rot_report.get("semester", 0)) != semester):
        rot_report = None

    return render(
        request,
        "accounts/teacher_input.html",
        {
            "subjects": subjects,
            "teachers": teachers,
            "rooms": rooms,
            "entries": entries,
            "semester": semester,
            "branch": branch,
            "program": program,
            "is_third_year": is_third_year,
            "allow_second_lab_teacher": allow_second_lab_teacher,
            "upload_errors": upload_errors,
            "batch_rotation_report": rot_report,
            "ai_teacher_advice": request.session.get("ai_teacher_advice"),
            "schedule_settings": ScheduleSettings.get_solo(),
            "tt_a": tt_a,
            "tt_b": tt_b,
            "days": tt_a["days"],
            "time_slots": tt_a["time_slots"],
            "has_any_timetable": tt_a["has_slots"] or tt_b["has_slots"],
        },
    )


@teacher_required
def download_teacher_template(request, template_key):
    branch = request.session.get("branch")
    semester = request.session.get("semester")
    if not all([branch, semester]):
        messages.error(request, "Please select Program, Branch, and Semester first.")
        return redirect("program_select")
    sem = int(semester)

    if template_key == "01_allocations":
        data = build_template_01_allocations(branch, sem)
        fname = f"01_allocations_{branch}_Sem{sem}.xlsx"
    elif template_key == "02_constraints":
        data = build_template_02_constraints(branch, sem)
        fname = f"02_constraints_{branch}_Sem{sem}.xlsx"
    elif template_key == "03_teachers_availability":
        data = build_template_03_teachers_availability(branch, sem)
        fname = f"03_teachers_availability_{branch}_Sem{sem}.xlsx"
    elif template_key == "04_rooms":
        data = build_template_04_rooms()
        fname = "04_rooms.xlsx"
    else:
        messages.error(request, f"Unknown template '{template_key}'.")
        return redirect("teacher_input")

    resp = HttpResponse(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    return resp


def _parse_preview_post_into_workspace(request, current_ws: dict, branch: str, semester: int) -> dict:
    """Reads all inline-edited rows from teacher_preview POST into a clean workspace dict."""
    ws = dict(current_ws)
    ws["branch"] = branch
    ws["semester"] = int(semester)
    ws["policy_version"] = (request.POST.get("policy_version") or current_ws.get("policy_version") or "2026-ODD").strip()
    ws["section_size"] = max(1, int(request.POST.get("section_size") or current_ws.get("section_size") or 60))
    ws["lab_batch_size"] = max(1, int(request.POST.get("lab_batch_size") or current_ws.get("lab_batch_size") or 35))
    ws["max_labs_per_day"] = max(1, int(request.POST.get("max_labs_per_day") or current_ws.get("max_labs_per_day") or 1))
    ws["include_saturday"] = request.POST.get("include_saturday") == "on"

    teachers_by_code = {t.teacher_code.strip().upper(): t for t in Teacher.objects.all() if t.teacher_code}

    # Allocations
    allow_second_lab_teacher = supports_second_lab_teacher(branch, semester)
    allocs = []
    alloc_count = int(request.POST.get("alloc_count") or 0)
    for i in range(alloc_count):
        if request.POST.get(f"alloc_{i}_delete") == "on":
            continue
        scode = (request.POST.get(f"alloc_{i}_subject_code") or "").strip()
        if not scode:
            continue
        tid = (request.POST.get(f"alloc_{i}_teacher_id") or "").strip()
        t_obj = teachers_by_code.get(tid.upper())
        is_lab = request.POST.get(f"alloc_{i}_is_lab") == "TRUE"
        t2_id = (
            (request.POST.get(f"alloc_{i}_second_teacher_id") or "").strip()
            if (allow_second_lab_teacher and is_lab)
            else ""
        )
        if t2_id and tid and t2_id.upper() == tid.upper():
            t2_id = ""
        t2_obj = teachers_by_code.get(t2_id.upper()) if t2_id else None
        w_slots = int(request.POST.get(f"alloc_{i}_weekly_slots") or 1)
        d_slots = int(request.POST.get(f"alloc_{i}_duration_slots") or (2 if is_lab else 1))
        allocs.append({
            "row_num": len(allocs) + 1,
            "section": (request.POST.get(f"alloc_{i}_section") or "A").strip().upper(),
            "subject_code": scode,
            "subject_name": (request.POST.get(f"alloc_{i}_subject_name") or scode).strip(),
            "subject_type": "LAB" if is_lab else (request.POST.get(f"alloc_{i}_subject_type") or "THEORY"),
            "is_nec": request.POST.get(f"alloc_{i}_is_nec") == "TRUE",
            "teacher_id": tid,
            "teacher_name": t_obj.name if t_obj else (request.POST.get(f"alloc_{i}_teacher_name") or ""),
            "second_teacher_id": t2_id,
            "second_teacher_name": t2_obj.name if t2_obj else "",
            "weekly_slots": w_slots,
            "is_lab": is_lab,
            "duration_slots": d_slots,
            "preferred_room": (request.POST.get(f"alloc_{i}_preferred_room") or "").strip(),
            "paired_section_sync": request.POST.get(f"alloc_{i}_paired_section_sync") == "TRUE",
        })
    ws["allocations"] = allocs

    # Constraints (02_constraints + scoped policy rules)
    consts = []
    const_count = int(request.POST.get("const_count") or 0)
    for i in range(const_count):
        if request.POST.get(f"const_{i}_delete") == "on":
            continue
        rid = (request.POST.get(f"const_{i}_rule_id") or f"R{i+1}").strip()
        rtype = (request.POST.get(f"const_{i}_rule_type") or "AUTO").strip().upper()
        scode = (request.POST.get(f"const_{i}_subject_code") or "ALL").strip()
        consts.append({
            "row_num": len(consts) + 1,
            "rule_id": rid,
            "branch": "ALL" if scode.upper() == "ALL" else branch,
            "semester": None if scode.upper() == "ALL" else int(semester),
            "section": (request.POST.get(f"const_{i}_section") or "ALL").strip().upper(),
            "subject_code": scode,
            "rule_type": rtype,
            "allowed_days": (request.POST.get(f"const_{i}_allowed_days") or "").strip(),
            "time_range": (request.POST.get(f"const_{i}_time_range") or "").strip(),
            "strength": (request.POST.get(f"const_{i}_strength") or "HARD").strip().upper(),
            "notes": (request.POST.get(f"const_{i}_notes") or "").strip(),
            "is_active": request.POST.get(f"const_{i}_is_active") == "on",
        })
    ws["constraints"] = consts

    # Teacher Availability (03_teachers_availability)
    ta_rows = []
    ta_count = int(request.POST.get("ta_count") or 0)
    for i in range(ta_count):
        if request.POST.get(f"ta_{i}_delete") == "on":
            continue
        tid = (request.POST.get(f"ta_{i}_teacher_id") or "").strip()
        if not tid:
            continue
        t_obj = teachers_by_code.get(tid.upper())
        ta_rows.append({
            "row_num": len(ta_rows) + 1,
            "teacher_id": tid,
            "teacher_name": t_obj.name if t_obj else (request.POST.get(f"ta_{i}_teacher_name") or ""),
            "day": (request.POST.get(f"ta_{i}_day") or "").strip(),
            "blocked_time_range": (request.POST.get(f"ta_{i}_blocked_time_range") or "").strip(),
            "strength": (request.POST.get(f"ta_{i}_strength") or "HARD").strip().upper(),
            "reason": (request.POST.get(f"ta_{i}_reason") or "").strip(),
            "is_active": request.POST.get(f"ta_{i}_is_active") == "on",
        })
    ws["teacher_availability"] = ta_rows

    # Rooms (04_rooms) — preserve existing workspace/DB branch ownership when omitted
    existing_ws_branches = {
        (rm.get("room_code") or "").strip().upper(): (rm.get("branch") or "").strip().upper()
        for rm in ws.get("rooms", [])
    }
    existing_db_branches = {
        r.room_name.strip().upper(): (r.branch or "ALL").strip().upper()
        for r in Room.objects.all()
    }
    room_rows = []
    room_count = int(request.POST.get("room_count") or 0)
    for i in range(room_count):
        if request.POST.get(f"room_{i}_delete") == "on":
            continue
        rcode = (request.POST.get(f"room_{i}_room_code") or "").strip()
        if not rcode:
            continue
        resolved_branch = (
            request.POST.get(f"room_{i}_branch")
            or existing_ws_branches.get(rcode.upper())
            or existing_db_branches.get(rcode.upper())
            or "ALL"
        ).strip().upper()
        room_rows.append({
            "row_num": len(room_rows) + 1,
            "room_code": rcode,
            "branch": resolved_branch,
            "room_type": (request.POST.get(f"room_{i}_room_type") or "THEORY").strip().upper(),
            "can_host_theory": request.POST.get(f"room_{i}_can_host_theory") == "on",
            "can_host_lab": request.POST.get(f"room_{i}_can_host_lab") == "on",
            "capacity": int(request.POST.get(f"room_{i}_capacity") or 60),
            "active": request.POST.get(f"room_{i}_active") == "on",
        })
    ws["rooms"] = room_rows

    # Admin Panel Global / Other-Scope Policy Rules (inline editable too)
    other_rules = []
    other_count = int(request.POST.get("other_count") or 0)
    if "other_count" in request.POST:
        for i in range(other_count):
            if request.POST.get(f"other_{i}_delete") == "on":
                continue
            other_rules.append({
                "id": int(request.POST.get(f"other_{i}_id") or 0) or None,
                "rule_id": (request.POST.get(f"other_{i}_rule_id") or "").strip(),
                "branch": (request.POST.get(f"other_{i}_branch") or "ALL").strip().upper(),
                "semester": int(request.POST.get(f"other_{i}_semester")) if (request.POST.get(f"other_{i}_semester") or "").strip().isdigit() else None,
                "section": (request.POST.get(f"other_{i}_section") or "ALL").strip().upper(),
                "subject_code": (request.POST.get(f"other_{i}_subject_code") or "ALL").strip(),
                "rule_type": (request.POST.get(f"other_{i}_rule_type") or "PIN_DAYS").strip().upper(),
                "allowed_days": (request.POST.get(f"other_{i}_allowed_days") or "").strip(),
                "time_range": (request.POST.get(f"other_{i}_time_range") or "").strip(),
                "strength": (request.POST.get(f"other_{i}_strength") or "HARD").strip().upper(),
                "notes": (request.POST.get(f"other_{i}_notes") or "").strip(),
                "is_active": request.POST.get(f"other_{i}_is_active") == "on",
            })
        ws["other_policy_rules"] = other_rules

    return ws


@teacher_required
def teacher_preview(request):
    semester = request.session.get("semester")
    branch = request.session.get("branch")
    program = request.session.get("program") or "B.Tech"
    if not all([semester, branch]):
        messages.error(request, "Please select Program, Branch, and Semester first.")
        return redirect("program_select")
    semester = int(semester)

    ws = request.session.get("teacher_workspace")
    if not ws or ws.get("branch") != branch or int(ws.get("semester", 0)) != semester:
        ws = build_preview_workspace_from_db(branch, semester)
        request.session["teacher_workspace"] = ws

    validation_errors = []

    if request.method == "POST":
        action = request.POST.get("action") or "save_preview"
        if action == "apply_ai_suggestions":
            res, err_msg = _apply_ai_suggestions_and_solve(
                request, fallback_branch=branch, fallback_semester=semester
            )
            if err_msg:
                messages.error(request, err_msg)
                return redirect("teacher_preview")
            if res.success:
                messages.success(
                    request,
                    f"Applied AI teacher recommendations & generated 0-clash timetable: {res.message}",
                )
                return redirect("timetable_view")
            messages.error(request, res.message)
            for diag in res.diagnostics:
                messages.error(request, diag)
            return redirect("teacher_preview")
        if action == "reload_db":
            ws = build_preview_workspace_from_db(branch, semester)
            request.session["teacher_workspace"] = ws
            messages.success(request, "Reloaded preview workspace from database.")
            return redirect("teacher_preview")

        ws = _parse_preview_post_into_workspace(request, ws, branch, semester)

        # Inline row additions
        if action == "add_alloc":
            scode = (request.POST.get("new_alloc_subject_code") or "").strip()
            subj = Subject.objects.filter(branch__name=branch, semester_id=semester, code__iexact=scode).first() or Subject.objects.filter(semester_id=semester, code__iexact=scode).first()
            is_lab = bool(subj and subj.type == "LAB")
            ws["allocations"].append({
                "row_num": len(ws["allocations"]) + 1,
                "section": (request.POST.get("new_alloc_section") or "A").strip().upper(),
                "subject_code": scode,
                "subject_name": subj.name if subj else scode,
                "subject_type": subj.type if subj else "THEORY",
                "is_nec": bool(subj and subj.is_nec),
                "teacher_id": (request.POST.get("new_alloc_teacher_id") or "").strip(),
                "teacher_name": "",
                "second_teacher_id": (request.POST.get("new_alloc_second_teacher_id") or "").strip() if (supports_second_lab_teacher(branch, semester) and is_lab) else "",
                "second_teacher_name": "",
                "weekly_slots": int(request.POST.get("new_alloc_weekly_slots") or (subj.weekly_lectures if subj else 3)),
                "is_lab": is_lab,
                "duration_slots": 2 if is_lab else 1,
                "preferred_room": (request.POST.get("new_alloc_preferred_room") or "").strip(),
                "paired_section_sync": is_lab,
            })
        elif action == "add_const":
            ws["constraints"].append({
                "row_num": len(ws["constraints"]) + 1,
                "rule_id": (request.POST.get("new_const_rule_id") or f"R{len(ws['constraints'])+1}").strip(),
                "branch": branch,
                "semester": semester,
                "section": (request.POST.get("new_const_section") or "ALL").strip().upper(),
                "subject_code": (request.POST.get("new_const_subject_code") or "ALL").strip(),
                "rule_type": (request.POST.get("new_const_rule_type") or "PIN_DAYS").strip().upper(),
                "allowed_days": (request.POST.get("new_const_allowed_days") or "").strip(),
                "time_range": (request.POST.get("new_const_time_range") or "").strip(),
                "strength": (request.POST.get("new_const_strength") or "HARD").strip().upper(),
                "notes": (request.POST.get("new_const_notes") or "").strip(),
                "is_active": True,
            })
        elif action == "add_ta":
            ws["teacher_availability"].append({
                "row_num": len(ws["teacher_availability"]) + 1,
                "teacher_id": (request.POST.get("new_ta_teacher_id") or "").strip(),
                "teacher_name": "",
                "day": (request.POST.get("new_ta_day") or "").strip(),
                "blocked_time_range": (request.POST.get("new_ta_time_range") or "").strip(),
                "strength": (request.POST.get("new_ta_strength") or "HARD").strip().upper(),
                "reason": (request.POST.get("new_ta_reason") or "").strip(),
                "is_active": True,
            })
        elif action == "add_room":
            rtype = (request.POST.get("new_room_type") or "THEORY").strip().upper()
            ws["rooms"].append({
                "row_num": len(ws["rooms"]) + 1,
                "room_code": (request.POST.get("new_room_code") or "").strip(),
                "branch": (request.POST.get("new_room_branch") or branch).strip().upper(),
                "room_type": rtype,
                "can_host_theory": rtype in ("THEORY", "CLASSROOM", "LECTURE", "BOTH"),
                "can_host_lab": rtype in ("LAB", "BOTH"),
                "capacity": int(request.POST.get("new_room_capacity") or 60),
                "active": True,
            })

        request.session["teacher_workspace"] = ws
        validation_errors = validate_preview_workspace(branch, semester, ws)
        if validation_errors:
            messages.error(
                request,
                f"Validation found {len(validation_errors)} error(s). Please fix the highlighted items; nothing was saved.",
            )
        else:
            counts = commit_preview_workspace(branch, semester, ws)
            ws = build_preview_workspace_from_db(branch, semester)
            request.session["teacher_workspace"] = ws
            if action == "submit_generate":
                solve_res = solve_with_smart_fallback(branch=branch, semester=semester, section="A")
                if solve_res.success:
                    request.session.pop("ai_teacher_advice", None)
                    messages.success(request, solve_res.message)
                    return redirect("timetable_view")
                _store_ai_advice_on_failure(request, branch=branch, semester=semester)
                messages.error(request, solve_res.message)
                for diag in solve_res.diagnostics:
                    messages.error(request, diag)
            else:
                messages.success(
                    request,
                    f"Saved & validated inline changes (Allocations: {counts['allocations']}, Rules: {counts['rules']}, "
                    f"Availability: {counts['teacher_availability']}, Rooms: {counts['rooms']}).",
                )

    teachers = Teacher.objects.all().order_by("teacher_code", "name")
    subjects = Subject.objects.filter(branch__name=branch, semester_id=semester).order_by("type", "code")
    policy_versions = PolicyVersion.objects.all()

    return render(
        request,
        "accounts/teacher_preview.html",
        {
            "program": program,
            "branch": branch,
            "semester": semester,
            "is_third_year": semester in (5, 6),
            "allow_second_lab_teacher": supports_second_lab_teacher(branch, semester),
            "ws": ws,
            "branch_rooms": [
                r for r in ws["rooms"]
                if (r.get("branch") or "ALL").upper() == branch.upper()
            ],
            "branches": Branch.objects.all(),
            "teachers": teachers,
            "subjects": subjects,
            "policy_versions": policy_versions,
            "validation_errors": validation_errors,
            "ai_teacher_advice": request.session.get("ai_teacher_advice"),
            "rule_types": ["AUTO", "PIN_DAYS", "PIN_TIME", "PIN_DAY_AND_TIME", "BLOCK_SLOTS"],
            "room_types": ["THEORY", "CLASSROOM", "LECTURE", "LAB", "BOTH"],
        },
    )


# --- OR-Tools CP-SAT Timetable Generator ---

@teacher_required
def generate_timetable(request):
    scope = request.GET.get("scope", "section")

    if scope == "all":
        res = solve_with_smart_fallback()
        if res.success:
            request.session.pop("ai_teacher_advice", None)
            messages.success(request, res.message)
        else:
            _store_ai_advice_on_failure(request)
            messages.error(request, res.message)
            for diag in res.diagnostics:
                messages.error(request, diag)
        return redirect("admin_panel")

    sem = request.session.get("semester")
    sec = request.session.get("section")
    br = request.session.get("branch")

    if not all([sem, sec, br]):
        messages.error(request, "Please select Department, Semester, and Section first.")
        return redirect("program_select")

    res = solve_with_smart_fallback(branch=br, semester=int(sem), section=sec)
    if res.success:
        request.session.pop("ai_teacher_advice", None)
        messages.success(request, res.message)
        return redirect("timetable_view")

    _store_ai_advice_on_failure(request, branch=br, semester=int(sem))
    messages.error(request, res.message)
    for diag in res.diagnostics:
        messages.error(request, diag)
    return redirect("teacher_input")


# --- Read-Only Timetable Output & PDF Views ---

def timetable_view(request):
    if request.GET.get("section") in ("A", "B"):
        request.session["section"] = request.GET["section"]
    if request.GET.get("branch"):
        request.session["branch"] = request.GET["branch"]
    if request.GET.get("semester"):
        request.session["semester"] = int(request.GET["semester"])

    sem = request.session.get("semester")
    sec = request.session.get("section") or "A"
    br = request.session.get("branch")

    if not all([sem, sec, br]):
        messages.error(request, "Please select your Department, Semester, and Section first.")
        return redirect("program_select")

    sem = int(sem)
    grid = _build_timetable_grid(br, sem, sec)

    can_manage = is_teacher_user(request.user) and request.session.get("role") == "teacher"
    return render(
        request,
        "accounts/timetable_view.html",
        {
            "timetable": grid["timetable"],
            "days": grid["days"],
            "time_slots": grid["time_slots"],
            "branch": br,
            "semester": sem,
            "section": sec,
            "can_manage": can_manage,
            "has_slots": grid["has_slots"],
        },
    )


def download_timetable_pdf(request):
    sem = request.session.get("semester")
    sec = request.session.get("section")
    br = request.session.get("branch")

    if not all([sem, sec, br]):
        return HttpResponse("Please select Department/Semester/Section first.")

    sem = int(sem)
    response = HttpResponse(content_type="application/pdf")
    response["Content-Disposition"] = (
        f'attachment; filename="{br}_Sem{sem}_{sec}_Timetable.pdf"'
    )

    doc = SimpleDocTemplate(
        response,
        pagesize=landscape(letter),
        leftMargin=24,
        rightMargin=24,
        topMargin=24,
        bottomMargin=24,
    )
    elements = []
    styles = getSampleStyleSheet()

    cell_style = ParagraphStyle(
        "TableCell",
        parent=styles["Normal"],
        fontSize=7.5,
        leading=9.5,
        alignment=TA_CENTER,
    )

    elements.append(
        Paragraph("MADHAV INSTITUTE OF TECHNOLOGY & SCIENCE, GWALIOR", styles["Title"])
    )
    elements.append(
        Paragraph(
            f"Class Timetable: {br} | Semester: {sem} | Section: {sec} | {ScheduleSettings.get_solo().session_name}",
            styles["Heading3"],
        )
    )
    elements.append(Paragraph("<br/>", styles["Normal"]))

    days = get_active_days()
    time_slots = list(DISPLAY_SLOTS)

    data = [
        [Paragraph("<b>Day / Time</b>", cell_style)]
        + [Paragraph(f"<b>{slot}</b>", cell_style) for slot in time_slots]
    ]

    drafts = list(
        ScheduleSlot.objects.filter(
            requirement__semester=sem,
            requirement__section=sec,
            requirement__branch=br,
            is_published=True,
        ).select_related(
            "requirement",
            "requirement__subject",
            "requirement__teacher",
            "requirement__lab_instructor",
            "requirement__second_teacher",
            "requirement__room",
            "assigned_room",
        ).order_by("requirement__batch")
    )
    by_cell = defaultdict(list)
    for d in drafts:
        by_cell[(d.day, d.time_slot)].append(d)

    for day in days:
        row = [Paragraph(f"<b>{day}</b>", cell_style)]
        for slot in time_slots:
            if slot == LUNCH_SLOT:
                row.append(Paragraph("<b>LUNCH</b>", cell_style))
                continue

            items = by_cell.get((day, slot), [])
            if items:
                has_batch = any(it.requirement.batch and it.requirement.batch != "ALL" for it in items)
                parts = [_format_slot_entry(item, pdf_mode=True) for item in items]
                sep = "<br/>" if has_batch else "<br/>---<br/>"
                row.append(Paragraph(sep.join(parts), cell_style))
            else:
                row.append(Paragraph("Free", cell_style))
        data.append(row)

    # Total width = 792 - 48 = 744pt -> 64 + 8*85 = 744pt
    table = Table(data, colWidths=[64] + [85] * len(time_slots))
    style = TableStyle(
        [
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("ALIGN", (0, 0), (-1, -1), "CENTER"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#0f4c75")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 6),
        ]
    )

    for row_idx, row_data in enumerate(data):
        for col_idx, cell_value in enumerate(row_data):
            if hasattr(cell_value, "text") and "LUNCH" in cell_value.text:
                style.add(
                    "BACKGROUND",
                    (col_idx, row_idx),
                    (col_idx, row_idx),
                    colors.HexColor("#fff3cd"),
                )

    table.setStyle(style)
    elements.append(table)
    doc.build(elements)
    return response


# --- Faculty / Coordinator Admin Management Panel ---

def _build_admin_schedule_lookups(
    published_slots,
    teachers,
    rooms,
    active_days,
    selected_teacher_id=None,
    selected_room_id=None,
    check_day=None,
    check_slot=None,
):
    """
    Builds day-by-day Teacher Timetable and Room Busy/Free Timetable lookups
    directly from the published generated ScheduleSlot records.
    """
    display_slots = list(DISPLAY_SLOTS)
    total_teach_slots = len(active_days) * len(TEACHING_SLOTS)

    teacher_hours_map = defaultdict(int)
    room_hours_map = defaultdict(int)
    slots_by_teacher = defaultdict(list)
    slots_by_room = defaultdict(list)
    slots_by_room_day_ts = defaultdict(list)

    for sl in published_slots:
        req = sl.requirement
        rm = sl.room_obj
        for t_obj in req.all_teachers:
            teacher_hours_map[t_obj.id] += 1
            slots_by_teacher[t_obj.id].append(sl)
        if rm:
            room_hours_map[rm.id] += 1
            slots_by_room[rm.id].append(sl)
            slots_by_room_day_ts[(rm.id, sl.day, sl.time_slot)].append(sl)

    # Pick default teacher (first with generated slots, else first in list)
    selected_teacher = None
    if selected_teacher_id and str(selected_teacher_id).isdigit():
        tid_int = int(selected_teacher_id)
        selected_teacher = next((t for t in teachers if t.id == tid_int), None)
    if selected_teacher is None and teachers:
        selected_teacher = next((t for t in teachers if teacher_hours_map.get(t.id, 0) > 0), teachers[0])

    teacher_grid = []
    teacher_stats = {"total_hours": 0, "theory_hours": 0, "lab_hours": 0, "project_hours": 0, "free_slots": total_teach_slots}
    if selected_teacher:
        t_cell_map = defaultdict(list)
        for sl in slots_by_teacher.get(selected_teacher.id, []):
            req = sl.requirement
            rm = sl.room_obj
            stype = "NEC" if req.is_nec_entry else ("LAB" if req.subject.type == "LAB" else ("PROJECT" if req.subject.type == "PROJECT_WORKSHOP" else "THEORY"))
            teacher_stats["total_hours"] += 1
            if req.subject.type == "THEORY":
                teacher_stats["theory_hours"] += 1
            elif req.subject.type == "LAB":
                teacher_stats["lab_hours"] += 1
            else:
                teacher_stats["project_hours"] += 1
            co_names = [t.name for t in req.all_teachers if t.id != selected_teacher.id]
            t_cell_map[(sl.day, sl.time_slot)].append({
                "type": stype,
                "batch_label": f"{req.branch}-{req.semester}{req.section}",
                "subject": req.subject.name,
                "short": req.subject.short_code or req.subject.code,
                "room": rm.room_name if rm else ("Activity Hall" if req.is_nec_entry else "TBA"),
                "co_teachers": ", ".join(co_names),
            })
        teacher_stats["free_slots"] = max(0, total_teach_slots - teacher_stats["total_hours"])

        for d in active_days:
            row_cells = []
            for ts in display_slots:
                if ts == LUNCH_SLOT:
                    row_cells.append({"slot": ts, "is_lunch": True, "items": []})
                else:
                    row_cells.append({"slot": ts, "is_lunch": False, "items": t_cell_map.get((d, ts), [])})
            teacher_grid.append({"day": d, "cells": row_cells})

    # Pick default room (first with generated slots, else first in list)
    selected_room = None
    if selected_room_id and str(selected_room_id).isdigit():
        rid_int = int(selected_room_id)
        selected_room = next((r for r in rooms if r.id == rid_int), None)
    if selected_room is None and rooms:
        selected_room = next((r for r in rooms if room_hours_map.get(r.id, 0) > 0), rooms[0])

    room_grid = []
    room_stats = {"busy_hours": 0, "free_hours": total_teach_slots, "util_pct": 0}
    if selected_room:
        r_cell_map = defaultdict(list)
        for sl in slots_by_room.get(selected_room.id, []):
            req = sl.requirement
            stype = "NEC" if req.is_nec_entry else ("LAB" if req.subject.type == "LAB" else ("PROJECT" if req.subject.type == "PROJECT_WORKSHOP" else "THEORY"))
            room_stats["busy_hours"] += 1
            r_cell_map[(sl.day, sl.time_slot)].append({
                "type": stype,
                "batch_label": f"{req.branch}-{req.semester}{req.section}",
                "subject": req.subject.name,
                "short": req.subject.short_code or req.subject.code,
                "faculty": req.teacher_display,
            })
        room_stats["free_hours"] = max(0, total_teach_slots - room_stats["busy_hours"])
        room_stats["util_pct"] = int(round((room_stats["busy_hours"] / max(1, total_teach_slots)) * 100))

        for d in active_days:
            row_cells = []
            for ts in display_slots:
                if ts == LUNCH_SLOT:
                    row_cells.append({"slot": ts, "is_lunch": True, "items": []})
                else:
                    row_cells.append({"slot": ts, "is_lunch": False, "items": r_cell_map.get((d, ts), [])})
            room_grid.append({"day": d, "cells": row_cells})

    # Live Free vs. Busy Room Snapshot for a chosen (check_day, check_slot)
    eff_day = check_day if check_day in active_days else (active_days[0] if active_days else "Monday")
    eff_slot = check_slot if check_slot in TEACHING_SLOTS else TEACHING_SLOTS[0]
    free_rooms_now = []
    busy_rooms_now = []
    for r in rooms:
        if not r.is_active:
            continue
        occupants = slots_by_room_day_ts.get((r.id, eff_day, eff_slot), [])
        if occupants:
            occ_desc = ", ".join(
                f"{o.requirement.branch}-{o.requirement.semester}{o.requirement.section} ({o.requirement.subject.short_code or o.requirement.subject.name} — {o.requirement.teacher_display})"
                for o in occupants
            )
            busy_rooms_now.append({"room": r, "details": occ_desc})
        else:
            free_rooms_now.append(r)

    return {
        "has_published": bool(published_slots),
        "teacher_options": [
            {"teacher": t, "hours": teacher_hours_map.get(t.id, 0)} for t in teachers
        ],
        "selected_teacher": selected_teacher,
        "teacher_grid": teacher_grid,
        "teacher_stats": teacher_stats,
        "room_options": [
            {"room": r, "busy_hours": room_hours_map.get(r.id, 0), "total_slots": total_teach_slots}
            for r in rooms
        ],
        "selected_room": selected_room,
        "room_grid": room_grid,
        "room_stats": room_stats,
        "check_day": eff_day,
        "check_slot": eff_slot,
        "free_rooms_now": free_rooms_now,
        "busy_rooms_now": busy_rooms_now,
    }


@teacher_required
def admin_panel(request):
    backfill_legacy_assignments()
    tab = request.GET.get("tab", "overview")
    settings_obj = ScheduleSettings.get_solo()

    if request.method == "POST":
        action = request.POST.get("action")

        if action == "save_settings":
            include_sat = request.POST.get("include_saturday") == "on"
            active_days_next = list(DAYS_6 if include_sat else DAYS_5)
            nec_slot = (
                request.POST.get("nec_time_slot") or DEFAULT_NEC_TIME_SLOT
            ).strip()
            nec_map = {
                1: (request.POST.get("nec_day_1") or "Monday").strip(),
                2: (request.POST.get("nec_day_2") or "Tuesday").strip(),
                3: (request.POST.get("nec_day_3") or "Wednesday").strip(),
                4: (request.POST.get("nec_day_4") or "Thursday").strip(),
            }
            nec_errs = validate_nec_config(nec_map, nec_slot, active_days_next)
            if nec_errs:
                for err in nec_errs:
                    messages.error(request, err)
                return redirect("/admin-panel/?tab=overview")

            settings_obj.session_name = (
                request.POST.get("session_name") or settings_obj.session_name
            ).strip()
            settings_obj.include_saturday = include_sat
            settings_obj.max_labs_per_day = max(
                1, int(request.POST.get("max_labs_per_day") or 1)
            )
            settings_obj.teacher_max_weekly_hours = max(
                1, int(request.POST.get("teacher_max_weekly_hours") or settings_obj.teacher_max_weekly_hours or 25)
            )
            settings_obj.section_size = max(
                1, int(request.POST.get("section_size") or settings_obj.section_size or 60)
            )
            settings_obj.lab_batch_size = max(
                1, int(request.POST.get("lab_batch_size") or settings_obj.lab_batch_size or 35)
            )
            settings_obj.batches_per_section = max(
                1, min(4, int(request.POST.get("batches_per_section") or settings_obj.batches_per_section or 4))
            )
            settings_obj.nec_day_by_year = {str(k): v for k, v in nec_map.items()}
            settings_obj.nec_time_slot = nec_slot
            settings_obj.save()
            messages.success(request, "Schedule & NEC settings updated.")
            return redirect("/admin-panel/?tab=overview")

        if action == "generate_all":
            res = solve_with_smart_fallback()
            if res.success:
                request.session.pop("ai_teacher_advice", None)
                messages.success(request, res.message)
            else:
                _store_ai_advice_on_failure(request)
                messages.error(request, res.message)
                for diag in res.diagnostics:
                    messages.error(request, diag)
            return redirect("/admin-panel/?tab=audit")

        if action == "apply_ai_suggestions":
            res, err_msg = _apply_ai_suggestions_and_solve(request)
            if err_msg:
                messages.error(request, err_msg)
            elif res.success:
                messages.success(
                    request,
                    f"Applied AI teacher recommendations & generated 0-clash timetable: {res.message}",
                )
            else:
                messages.error(request, res.message)
                for diag in res.diagnostics:
                    messages.error(request, diag)
            return redirect("/admin-panel/?tab=audit")

        if action == "clear_schedules":
            deleted_count, _ = ScheduleSlot.objects.all().delete()
            messages.success(request, f"Cleared {deleted_count} published schedule slots.")
            return redirect("/admin-panel/?tab=overview")

        if action == "load_default_mappings":
            from seed_data import seed_recommended_mappings

            created = seed_recommended_mappings()
            messages.success(
                request,
                f"Loaded recommended faculty-subject mappings across 16 CSE & CSD batches ({created} new mappings). Click 'Generate Timetable' to publish.",
            )
            return redirect("/admin-panel/?tab=assignments")

        if action == "view_section":
            request.session["program"] = "B.Tech"
            request.session["branch"] = request.POST.get("branch")
            request.session["semester"] = int(request.POST.get("semester"))
            request.session["section"] = request.POST.get("section")
            return redirect("timetable_view")

    # Filters for subjects & assignments tabs
    filter_branch = request.GET.get("branch", "")
    filter_sem = request.GET.get("semester", "")
    filter_sec = request.GET.get("section", "")

    teachers = Teacher.objects.all().order_by("department", "name")
    rooms = Room.objects.all().order_by("room_type", "room_name")
    branches = Branch.objects.all().order_by("name")

    subjects_qs = Subject.objects.select_related("branch", "preferred_room").all()
    if filter_branch:
        subjects_qs = subjects_qs.filter(branch__name=filter_branch)
    if filter_sem:
        subjects_qs = subjects_qs.filter(semester_id=int(filter_sem))

    assignments_qs = BranchSemesterAssignment.objects.select_related(
        "subject", "teacher", "lab_instructor", "room", "room_sec_b"
    ).all()
    if filter_branch:
        assignments_qs = assignments_qs.filter(branch=filter_branch)
    if filter_sem:
        assignments_qs = assignments_qs.filter(semester=int(filter_sem))

    audit = audit_schedule()

    # One-week teacher workload summary (including both primary and second lab teachers)
    active_days_count = max(1, len(get_active_days()))
    assigned_hours_by_tid = defaultdict(int)
    for entry in TimetableEntry.objects.select_related("subject", "teacher", "lab_instructor", "second_teacher"):
        for t_obj in entry.all_teachers:
            assigned_hours_by_tid[t_obj.id] += entry.effective_hours

    sched_hours_by_tid = defaultdict(int)
    sched_theory_by_tid = defaultdict(int)
    sched_lab_by_tid = defaultdict(int)
    sched_proj_by_tid = defaultdict(int)
    sched_sessions_by_tid = defaultdict(set)
    published_slots = list(
        ScheduleSlot.objects.filter(is_published=True).select_related(
            "requirement",
            "requirement__subject",
            "requirement__teacher",
            "requirement__lab_instructor",
            "requirement__second_teacher",
            "requirement__room",
            "assigned_room",
        )
    )
    has_published_slots = bool(published_slots)
    for sl in published_slots:
        req = sl.requirement
        stype = req.subject.type
        for t_obj in req.all_teachers:
            sched_hours_by_tid[t_obj.id] += 1
            sched_sessions_by_tid[t_obj.id].add((req.id, sl.day))
            if stype == "THEORY":
                sched_theory_by_tid[t_obj.id] += 1
            elif stype == "LAB":
                sched_lab_by_tid[t_obj.id] += 1
            else:
                sched_proj_by_tid[t_obj.id] += 1

    raw_loads = [
        (sched_hours_by_tid.get(t.id, 0) if has_published_slots else assigned_hours_by_tid.get(t.id, 0))
        for t in teachers
    ]
    max_weekly_load = int(getattr(settings_obj, "teacher_max_weekly_hours", 25) or 25)
    peak_load = max(raw_loads) if raw_loads else 0
    avg_load = round(sum(raw_loads) / max(1, len([h for h in raw_loads if h > 0])), 1) if any(raw_loads) else 0.0

    teacher_workload = []
    for t in teachers:
        s_hrs = sched_hours_by_tid.get(t.id, 0)
        a_hrs = assigned_hours_by_tid.get(t.id, 0)
        disp_hrs = s_hrs if has_published_slots else a_hrs
        max_weekly = max_weekly_load
        bar_scale = max(peak_load, max_weekly_load)
        bar_pct = int(round((disp_hrs / bar_scale) * 100)) if bar_scale > 0 else 0
        if disp_hrs == 0:
            status_label = "Unassigned"
        elif disp_hrs > max_weekly_load:
            status_label = f"Over {max_weekly_load}h"
        elif disp_hrs >= max(18, max_weekly_load - 4):
            status_label = "High Load"
        elif disp_hrs <= max(4, int(avg_load - 4)):
            status_label = "Light Load"
        else:
            status_label = "Balanced"
        teacher_workload.append({
            "teacher": t,
            "hours": disp_hrs,
            "scheduled_hours": s_hrs,
            "assigned_hours": a_hrs,
            "sessions": len(sched_sessions_by_tid.get(t.id, set())),
            "theory_hours": sched_theory_by_tid.get(t.id, 0),
            "lab_hours": sched_lab_by_tid.get(t.id, 0),
            "project_hours": sched_proj_by_tid.get(t.id, 0),
            "max_weekly": max_weekly,
            "bar_pct": bar_pct,
            "status_label": status_label,
        })

    teacher_workload.sort(key=lambda r: (-r["hours"], -r["assigned_hours"], r["teacher"].name))
    active_loads = [r["hours"] for r in teacher_workload if r["hours"] > 0]
    workload_summary = {
        "has_published": has_published_slots,
        "peak_hours": max(active_loads) if active_loads else 0,
        "min_active_hours": min(active_loads) if active_loads else 0,
        "avg_hours": avg_load,
        "max_weekly_load": max_weekly_load,
        "active_faculty_count": len(active_loads),
        "unassigned_count": len(teacher_workload) - len(active_loads),
    }

    # Active generated sections
    generated_sections = (
        ScheduleSlot.objects.values(
            "requirement__branch", "requirement__semester", "requirement__section"
        )
        .distinct()
        .order_by("requirement__branch", "requirement__semester", "requirement__section")
    )

    nec_day_map = normalize_nec_day_map(settings_obj.nec_day_by_year)
    nec_year_rows = [
        {"year": yr, "day": nec_day_map.get(yr, "")} for yr in (1, 2, 3, 4)
    ]

    active_pv = ensure_default_policy_version()
    policy_versions = PolicyVersion.objects.all()
    rules = SchedulingRule.objects.select_related("teacher").filter(
        policy_version=active_pv
    )
    import_preview = request.session.get("import_dry_run")
    active_days_list = get_active_days()
    sched_lookups = _build_admin_schedule_lookups(
        published_slots=published_slots,
        teachers=list(teachers),
        rooms=list(rooms),
        active_days=active_days_list,
        selected_teacher_id=request.GET.get("teacher_id"),
        selected_room_id=request.GET.get("room_id"),
        check_day=request.GET.get("check_day"),
        check_slot=request.GET.get("check_slot"),
    )

    return render(
        request,
        "accounts/admin_panel.html",
        {
            "tab": tab,
            "settings_obj": settings_obj,
            "nec_year_rows": nec_year_rows,
            "days_choices": list(DAYS_6),
            "teachers": teachers,
            "rooms": rooms,
            "branches": branches,
            "programs": Program.objects.all(),
            "subjects": subjects_qs.order_by("branch__name", "semester_id", "type", "code"),
            "assignments": assignments_qs.order_by(
                "branch", "semester", "subject__type", "subject__code"
            ),
            "policy_versions": policy_versions,
            "active_policy_version": active_pv,
            "rules": rules,
            "rule_type_choices": SchedulingRule.RULE_TYPE_CHOICES,
            "import_preview": import_preview,
            "audit": audit,
            "ai_teacher_advice": request.session.get("ai_teacher_advice"),
            "teacher_workload": teacher_workload,
            "workload_summary": workload_summary,
            "sched_lookups": sched_lookups,
            "display_slots": list(DISPLAY_SLOTS),
            "generated_sections": generated_sections,
            "all_semesters": [1, 2, 3, 4, 5, 6, 7, 8],
            "teaching_slots": TEACHING_SLOTS,
            "active_days": active_days_list,
            "filter_branch": filter_branch,
            "filter_sem": filter_sem,
            "filter_sec": filter_sec,
            "stats": {
                "teachers": teachers.count(),
                "rooms": rooms.count(),
                "subjects": Subject.objects.count(),
                "assignments": BranchSemesterAssignment.objects.count(),
                "rules": rules.filter(is_active=True).count(),
                "slots": ScheduleSlot.objects.count(),
                "batches": TimetableEntry.objects.values(
                    "branch", "semester", "section"
                )
                .distinct()
                .count(),
            },
        },
    )


@teacher_required
def admin_teacher_save(request):
    if request.method == "POST":
        pk = request.POST.get("teacher_id")
        teacher_code = (request.POST.get("teacher_code") or "").strip().upper()
        name = (request.POST.get("name") or "").strip()
        designation = (request.POST.get("designation") or "").strip() or None
        department = (request.POST.get("department") or "").strip() or None
        phone = (request.POST.get("phone") or "").strip() or None
        email = (request.POST.get("email") or "").strip() or None
        max_hours = max(1, int(request.POST.get("max_hours_per_day") or 7))
        raw_unavail = (request.POST.get("unavailable_slots") or "").strip()
        unavail_list = [
            line.strip() for line in raw_unavail.splitlines() if "|" in line.strip()
        ]

        if not name:
            messages.error(request, "Faculty name is required.")
        elif pk:
            t = get_object_or_404(Teacher, pk=pk)
            t.teacher_code = teacher_code
            t.name = name
            t.designation = designation
            t.department = department
            t.phone = phone
            t.email = email
            t.max_hours_per_day = max_hours
            t.unavailable_slots = unavail_list
            t.save()
            messages.success(request, f"Updated faculty '{name}'.")
        else:
            Teacher.objects.create(
                teacher_code=teacher_code,
                name=name,
                designation=designation,
                department=department,
                phone=phone,
                email=email,
                max_hours_per_day=max_hours,
                unavailable_slots=unavail_list,
            )
            messages.success(request, f"Added faculty '{name}'.")
    return redirect("/admin-panel/?tab=teachers")


@teacher_required
def admin_teacher_delete(request, pk):
    if request.method == "POST":
        t = get_object_or_404(Teacher, pk=pk)
        name = t.name
        t.delete()
        messages.success(request, f"Deleted faculty '{name}' and associated mappings.")
    return redirect("/admin-panel/?tab=teachers")


@teacher_required
def admin_room_save(request):
    if request.method == "POST":
        pk = request.POST.get("room_id")
        room_name = (request.POST.get("room_name") or "").strip()
        room_branch = (request.POST.get("branch") or "ALL").strip().upper()
        room_type = request.POST.get("room_type") or "THEORY"
        capacity = max(1, int(request.POST.get("capacity") or 60))

        if not room_name:
            messages.error(request, "Room name is required.")
        else:
            try:
                if pk:
                    r = get_object_or_404(Room, pk=pk)
                    r.room_name = room_name
                    r.branch = room_branch
                    r.room_type = room_type
                    r.capacity = capacity
                    r.save()
                    messages.success(request, f"Updated room '{room_name}' ({room_branch}).")
                else:
                    Room.objects.create(
                        room_name=room_name, branch=room_branch, room_type=room_type, capacity=capacity
                    )
                    messages.success(request, f"Added room '{room_name}' ({room_branch}).")
            except IntegrityError:
                messages.error(request, f"Room '{room_name}' already exists.")
    return redirect("/admin-panel/?tab=rooms")


@teacher_required
def admin_room_delete(request, pk):
    if request.method == "POST":
        r = get_object_or_404(Room, pk=pk)
        rname = r.room_name
        r.delete()
        messages.success(request, f"Deleted room '{rname}'.")
    return redirect("/admin-panel/?tab=rooms")


@teacher_required
def admin_branch_save(request):
    if request.method == "POST":
        name = (request.POST.get("branch_name") or "").strip().upper()
        full_name = (request.POST.get("full_name") or "").strip()
        program_id = request.POST.get("program_id")
        if not name:
            messages.error(request, "Branch code is required (e.g. CSE, CSD, IT).")
        else:
            prog = (
                Program.objects.filter(pk=program_id).first()
                if program_id
                else Program.objects.first()
            )
            if not prog:
                prog, _ = Program.objects.get_or_create(name="B.Tech")
            try:
                Branch.objects.update_or_create(
                    name=name,
                    defaults={"full_name": full_name or name, "program": prog},
                )
                messages.success(request, f"Saved branch '{name}'.")
            except IntegrityError:
                messages.error(request, f"Branch '{name}' already exists.")
    return redirect("/admin-panel/?tab=rooms")


@teacher_required
def admin_branch_delete(request, pk):
    if request.method == "POST":
        b = get_object_or_404(Branch, pk=pk)
        bname = b.name
        b.delete()
        messages.success(request, f"Deleted branch '{bname}'.")
    return redirect("/admin-panel/?tab=rooms")


@teacher_required
def admin_subject_save(request):
    if request.method == "POST":
        pk = request.POST.get("subject_id")
        branch_id = request.POST.get("branch_id")
        semester_id = int(request.POST.get("semester_id") or 1)
        code = (request.POST.get("code") or "").strip()
        name = (request.POST.get("name") or "").strip()
        short_code = (request.POST.get("short_code") or "").strip()
        stype = request.POST.get("type") or "THEORY"
        weekly_lectures = max(1, int(request.POST.get("weekly_lectures") or 3))
        default_dur = 2 if stype == "LAB" else 1
        session_duration = max(1, int(request.POST.get("session_duration") or default_dur))
        is_nec = request.POST.get("is_nec") == "on"
        pref_room_id = request.POST.get("preferred_room_id") or None

        if not (code and name and branch_id):
            messages.error(request, "Department, Subject Code, and Name are required.")
        else:
            defaults = {
                "branch_id": branch_id,
                "semester_id": semester_id,
                "code": code,
                "name": name,
                "short_code": short_code,
                "type": stype,
                "weekly_lectures": weekly_lectures,
                "session_duration": session_duration,
                "is_nec": is_nec,
                "preferred_room_id": pref_room_id,
            }
            if pk:
                Subject.objects.filter(pk=pk).update(**defaults)
                messages.success(request, f"Updated subject '{name}'.")
            else:
                Subject.objects.create(**defaults)
                messages.success(request, f"Added subject '{name}'.")
    return redirect("/admin-panel/?tab=subjects")


@teacher_required
def admin_subject_delete(request, pk):
    if request.method == "POST":
        s = get_object_or_404(Subject, pk=pk)
        sname = s.name
        s.delete()
        messages.success(request, f"Deleted subject '{sname}'.")
    return redirect("/admin-panel/?tab=subjects")


@teacher_required
def admin_assignment_save(request):
    if request.method == "POST":
        pk = request.POST.get("assignment_id")
        branch = request.POST.get("branch")
        semester = int(request.POST.get("semester") or 1)
        subject_id = request.POST.get("subject_id")
        teacher_id = request.POST.get("teacher_id") or None
        lab_instructor_id = request.POST.get("lab_instructor_id") or None
        room_id = request.POST.get("room_id") or None
        room_sec_b_id = request.POST.get("room_sec_b_id") or None
        weekly_hours = request.POST.get("weekly_hours")
        weekly_hours_val = int(weekly_hours) if weekly_hours else None

        if not all([branch, subject_id]):
            messages.error(request, "Department and Subject are required.")
        else:
            subj = get_object_or_404(Subject, pk=subject_id)
            is_nec_subj = bool(
                subj.is_nec
                or "NEC" in (subj.short_code or "").upper()
                or subj.code.upper().endswith("-NEC")
            )
            if not is_nec_subj and not teacher_id:
                messages.error(request, f"Primary Faculty is required for '{subj.name}'.")
                return redirect("/admin-panel/?tab=assignments")

            block_dur = 2 if subj.type == "LAB" else max(1, subj.session_duration)
            eff_hrs = weekly_hours_val if weekly_hours_val is not None else subj.weekly_lectures
            if block_dur == 2 and eff_hrs % 2 != 0:
                messages.error(
                    request,
                    f"'{subj.name}' runs in 2-hour contiguous blocks; weekly hours must be an even number (2, 4, or 6).",
                )
                return redirect("/admin-panel/?tab=assignments")

            rm_a = get_object_or_404(Room, pk=room_id) if room_id else None
            allow_sec_b_room = subj.type != "LAB" or is_semprof_subject(subj)
            rm_b = (
                get_object_or_404(Room, pk=room_sec_b_id)
                if (room_sec_b_id and allow_sec_b_room)
                else None
            )
            eff_lab_inst = lab_instructor_id if (subj.type == "LAB" or is_nec_subj) else None
            for sec_lbl, rm in (("Section A", rm_a), ("Section B", rm_b)):
                if rm and (subj.type == "THEORY" or is_semprof_subject(subj)) and (not rm.can_host_theory or _is_true_lab_room(rm)):
                    messages.error(
                        request,
                        f"Room type mismatch for {sec_lbl}: {subj.name} must be assigned to a Theory classroom, not {rm.room_name} ({rm.room_type}).",
                    )
                    return redirect("/admin-panel/?tab=assignments")
                if rm and subj.type == "LAB" and not is_semprof_subject(subj):
                    ded_lab_count = Room.objects.filter(
                        is_active=True, branch__iexact=branch, room_type="LAB"
                    ).count()
                    if not rm.can_host_lab or (ded_lab_count >= 2 and not _is_true_lab_room(rm)):
                        messages.error(
                            request,
                            f"Room type mismatch for {sec_lbl}: {subj.name} (LAB) must be pinned to a LAB room, not {rm.room_name} ({rm.room_type}).",
                        )
                        return redirect("/admin-panel/?tab=assignments")

            if pk:
                bsa = get_object_or_404(BranchSemesterAssignment, pk=pk)
                bsa.branch = branch
                bsa.semester = semester
                bsa.subject = subj
                bsa.teacher_id = teacher_id
                bsa.lab_instructor_id = eff_lab_inst
                bsa.room = rm_a
                bsa.room_sec_b = rm_b
                bsa.weekly_hours = weekly_hours_val
                bsa.save()
                sync_branch_semester_to_sections(branch=branch, semester=semester)
                messages.success(
                    request,
                    f"Updated {branch} Sem {semester} mapping and auto-synced to Sections A & B.",
                )
            else:
                BranchSemesterAssignment.objects.update_or_create(
                    branch=branch,
                    semester=semester,
                    subject=subj,
                    defaults={
                        "teacher_id": teacher_id,
                        "lab_instructor_id": eff_lab_inst,
                        "room": rm_a,
                        "room_sec_b": rm_b,
                        "weekly_hours": weekly_hours_val,
                    },
                )
                sync_branch_semester_to_sections(branch=branch, semester=semester)
                messages.success(
                    request,
                    f"Saved {branch} Sem {semester} mapping and auto-synced to Sections A & B.",
                )
    return redirect("/admin-panel/?tab=assignments")


@teacher_required
def admin_assignment_delete(request, pk):
    if request.method == "POST":
        bsa = BranchSemesterAssignment.objects.filter(pk=pk).first()
        if bsa:
            br, sem = bsa.branch, bsa.semester
            bsa.delete()
            sync_branch_semester_to_sections(branch=br, semester=sem)
            ScheduleSlot.objects.filter(
                requirement__branch=br, requirement__semester=sem
            ).delete()
        messages.success(request, "Deleted mapping from both Section A and Section B.")
    return redirect("/admin-panel/?tab=assignments")


# --- Versioned Rule Engine Views ---

@teacher_required
def admin_policy_save(request):
    if request.method == "POST":
        code = (request.POST.get("policy_code") or "").strip().upper()
        name = (request.POST.get("policy_name") or code).strip()
        if not code:
            messages.error(request, "Policy version code is required (e.g. 2026-ODD).")
        else:
            PolicyVersion.objects.update_or_create(
                code=code, defaults={"name": name, "is_active": True}
            )
            settings_obj = ScheduleSettings.get_solo()
            settings_obj.active_policy_version = code
            settings_obj.save()
            messages.success(request, f"Active policy version set to '{code}'.")
    return redirect("/admin-panel/?tab=rules")


@teacher_required
def admin_rule_save(request):
    if request.method == "POST":
        pk = request.POST.get("rule_id")
        pv = (request.POST.get("policy_version") or ensure_default_policy_version()).strip()
        rule_code = (request.POST.get("rule_code") or "").strip().upper()
        rule_type = request.POST.get("rule_type") or "PIN_DAYS"
        branch = (request.POST.get("branch") or "ALL").strip().upper()
        sem_raw = (request.POST.get("semester") or "").strip()
        semester = int(sem_raw) if sem_raw and sem_raw.upper() != "ALL" else None
        section = (request.POST.get("section") or "ALL").strip().upper()
        subject_code = (request.POST.get("subject_code") or "ALL").strip()
        teacher_id = request.POST.get("teacher_id") or None
        days_raw = request.POST.get("allowed_days") or ""
        time_range = (request.POST.get("time_range") or "").strip()
        max_per_day_raw = (request.POST.get("max_per_day") or "").strip()
        max_per_day = int(max_per_day_raw) if max_per_day_raw else None
        strength = request.POST.get("strength") or "HARD"
        penalty_weight = max(1, int(request.POST.get("penalty_weight") or 25))
        is_active = request.POST.get("is_active") == "on"
        notes = (request.POST.get("notes") or "").strip()

        try:
            allowed_days = parse_days_input(days_raw)
            slots, touches_lunch = parse_time_range_to_slot_indices(time_range)
            if (
                rule_type in ("PIN_TIME", "PIN_DAY_AND_TIME")
                and strength == "HARD"
                and touches_lunch
                and not slots
            ):
                raise ValueError("Pinned time range overlaps Lunch Break (13:00–14:00).")
        except ValueError as exc:
            messages.error(request, f"Invalid rule: {exc}")
            return redirect("/admin-panel/?tab=rules")

        defaults = {
            "policy_version": pv,
            "rule_code": rule_code or f"R{SchedulingRule.objects.count() + 1}",
            "rule_type": rule_type,
            "branch": branch,
            "semester": semester,
            "section": section,
            "subject_code": subject_code,
            "teacher_id": teacher_id,
            "allowed_days": allowed_days,
            "time_range": time_range,
            "max_per_day": max_per_day,
            "strength": strength,
            "penalty_weight": penalty_weight,
            "is_active": is_active,
            "notes": notes,
        }
        if pk:
            SchedulingRule.objects.filter(pk=pk).update(**defaults)
            messages.success(request, f"Updated policy rule '{defaults['rule_code']}'.")
        else:
            SchedulingRule.objects.create(**defaults)
            messages.success(request, f"Added policy rule '{defaults['rule_code']}'.")
    return redirect("/admin-panel/?tab=rules")


@teacher_required
def admin_rule_delete(request, pk):
    if request.method == "POST":
        SchedulingRule.objects.filter(pk=pk).delete()
        messages.success(request, "Deleted policy rule.")
    return redirect("/admin-panel/?tab=rules")


# --- Bulk Excel / CSV Dry-Run Import Views ---

@teacher_required
def admin_import_excel(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "commit":
            dry_run = request.session.get("import_dry_run")
            if not dry_run or not dry_run.get("can_commit"):
                messages.error(
                    request,
                    "Cannot import: run a dry-run validation first and resolve all errors.",
                )
                return redirect("/admin-panel/?tab=import")
            counts = commit_import_payload(dry_run["payload"])
            request.session.pop("import_dry_run", None)
            messages.success(
                request,
                f"Import committed cleanly (Rooms: {counts['rooms']}, Teachers: {counts['teachers']}, "
                f"Allocations: {counts['allocations']}, Rules: {counts['rules']}). Click 'Generate Timetable' when ready.",
            )
            return redirect("/admin-panel/?tab=import")

        if action == "clear_preview":
            request.session.pop("import_dry_run", None)
            return redirect("/admin-panel/?tab=import")

        upload = request.FILES.get("import_file")
        if not upload:
            messages.error(request, "Please select an .xlsx or .csv file to validate.")
            return redirect("/admin-panel/?tab=import")
        try:
            result = dry_run_import(upload.read(), upload.name)
            request.session["import_dry_run"] = result
            if result["can_commit"]:
                messages.success(
                    request,
                    "Dry-run validation PASSED (0 errors). Review the preview below and click 'Confirm & Import to Database'.",
                )
            else:
                messages.error(
                    request,
                    f"Dry-run found {result['total_errors']} error(s). Nothing was saved to the database. Download the highlighted Error Report (.xlsx) to fix rows.",
                )
        except Exception as exc:
            messages.error(request, f"Failed to parse uploaded file: {exc}")
    return redirect("/admin-panel/?tab=import")


@teacher_required
def admin_download_template(request):
    data = build_sample_template_xlsx()
    resp = HttpResponse(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = 'attachment; filename="MITS_Timetable_Import_Template.xlsx"'
    return resp


@teacher_required
def admin_download_import_errors(request):
    dry_run = request.session.get("import_dry_run")
    if not dry_run:
        messages.error(request, "No dry-run validation report found in session.")
        return redirect("/admin-panel/?tab=import")
    data = build_error_report_xlsx(dry_run)
    resp = HttpResponse(
        data,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    resp["Content-Disposition"] = 'attachment; filename="Timetable_Validation_Report.xlsx"'
    return resp
