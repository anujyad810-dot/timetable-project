from collections import defaultdict
import io

import openpyxl
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from accounts.importer import (
    build_error_report_xlsx,
    build_sample_template_xlsx,
    commit_import_payload,
    dry_run_import,
)
from accounts.models import (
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
from accounts.schedule_config import LUNCH_SLOT, TEACHING_SLOTS, get_year_for_semester
from accounts.solver import (
    ScheduleValidationError,
    audit_schedule,
    solve_global_timetable,
    solve_with_smart_fallback,
)
from accounts.sync import sync_branch_semester_to_sections
from seed_data import seed_all


class TimetableSystemTestCase(TestCase):
    def test_fresh_master_seed_has_no_published_timetable(self):
        seed_all(reset=True, include_mappings=False)

        self.assertEqual(Room.objects.filter(room_type="THEORY").count(), 8)
        self.assertEqual(Room.objects.filter(room_type="LAB").count(), 7)
        self.assertEqual(Teacher.objects.filter(department="CSD").count(), 11)
        self.assertEqual(Teacher.objects.filter(department="CSE").count(), 15)
        self.assertEqual(Subject.objects.filter(semester_id__in=(1, 3, 5, 7)).count(), 96)
        self.assertEqual(Subject.objects.filter(branch__name="CSE", semester_id=2).count(), 13)
        self.assertEqual(Subject.objects.filter(branch__name="CSE", semester_id=4).count(), 13)
        self.assertEqual(Subject.objects.filter(branch__name="CSE", semester_id=6).count(), 9)
        self.assertEqual(Subject.objects.count(), 131)
        self.assertEqual(TimetableEntry.objects.count(), 0)
        self.assertEqual(ScheduleSlot.objects.count(), 0)

        client = Client()
        client.get(reverse("select_role", args=["student"]))
        resp = client.post(
            reverse("program_select"),
            {"program": "B.Tech", "branch": "CSE", "semester": "3", "section": "A"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(
            resp,
            "Timetable for this semester has not been published by the faculty coordinator yet.",
        )
        self.assertNotContains(resp, "Download PDF Schedule")

    def test_teacher_initiated_global_solve_nec_paired_labs_and_zero_gaps(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()

        login_resp = client.post(
            reverse("teacher_login"),
            {"username": "teacher", "password": "mits@2026"},
        )
        self.assertEqual(login_resp.status_code, 302)

        client.post(reverse("admin_panel"), {"action": "load_default_mappings"})
        self.assertEqual(BranchSemesterAssignment.objects.count(), 96)
        self.assertEqual(TimetableEntry.objects.count(), 192)
        self.assertEqual(ScheduleSlot.objects.count(), 0)

        # Full 4-year global stress solve across CSD needs 5 CSD classrooms (170h > 3*35=105h)
        Room.objects.create(room_name="CSD-R4", branch="CSD", room_type="THEORY", capacity=70)
        Room.objects.create(room_name="CSD-R5", branch="CSD", room_type="THEORY", capacity=70)

        gen_resp = client.post(
            reverse("admin_panel"),
            {"action": "generate_all"},
            follow=True,
        )
        self.assertEqual(gen_resp.status_code, 200)
        self.assertContains(gen_resp, "VERIFIED: 0 Clashes")

        audit = audit_schedule(raise_on_error=True)
        self.assertTrue(audit["is_valid"])
        self.assertEqual(audit["total_clashes"], 0)
        self.assertFalse(ScheduleSlot.objects.filter(time_slot=LUNCH_SLOT).exists())

        # Verify NEC rule: fixed distinct day per year, 5-6 PM, identical across CSE & CSD
        expected_nec_days = {1: "Monday", 2: "Tuesday", 3: "Wednesday", 4: "Thursday"}
        nec_slots = list(
            ScheduleSlot.objects.select_related("requirement", "requirement__subject").filter(
                requirement__subject__is_nec=True
            )
        )
        self.assertEqual(len(nec_slots), 16)
        for s in nec_slots:
            yr = get_year_for_semester(s.requirement.semester)
            self.assertEqual(s.day, expected_nec_days[yr])
            self.assertEqual(s.time_slot, "05:00 PM – 06:00 PM")

        # Verify Paired-Section Lab rule across all 8 branch-semesters (16 sections)
        lab_slots = defaultdict(set)
        lab_subjs = defaultdict(set)
        for s in ScheduleSlot.objects.select_related("requirement", "requirement__subject").filter(
            requirement__subject__type="LAB"
        ):
            r = s.requirement
            lab_slots[(r.branch, r.semester, r.section)].add((s.day, s.time_slot))
            lab_subjs[(r.branch, r.semester, r.section, s.day, s.time_slot)].add(r.subject_id)

        for br in ("CSE", "CSD"):
            for sem in (1, 3, 5, 7):
                self.assertEqual(
                    lab_slots[(br, sem, "A")],
                    lab_slots[(br, sem, "B")],
                    msg=f"Paired labs did not occur at the exact same slots for {br} Sem {sem}",
                )
                for day, ts in lab_slots[(br, sem, "A")]:
                    self.assertNotEqual(
                        lab_subjs[(br, sem, "A", day, ts)],
                        lab_subjs[(br, sem, "B", day, ts)],
                        msg=f"Same lab scheduled simultaneously in {br} Sem {sem} on {day} {ts}",
                    )

        # Verify zero mid-day student gaps across all 16 sections
        sec_day_slots = defaultdict(set)
        for slot in ScheduleSlot.objects.select_related("requirement"):
            req = slot.requirement
            sec_day_slots[(req.branch, req.semester, req.section, slot.day)].add(
                TEACHING_SLOTS.index(slot.time_slot)
            )
        self.assertEqual(len({(b, s, sec) for (b, s, sec, _) in sec_day_slots}), 16)
        for key, idxs in sec_day_slots.items():
            self.assertEqual(sorted(idxs), list(range(min(idxs), max(idxs) + 1)), msg=key)

        # Verify Digital Electronics Lab prioritized DCD-LAB
        dig_elec_slots = ScheduleSlot.objects.filter(
            requirement__subject__code="15261107"
        ).select_related("assigned_room")
        self.assertTrue(dig_elec_slots.exists())
        self.assertTrue(all(s.assigned_room.room_name == "DCD-LAB" for s in dig_elec_slots))

        # Verify 2-hour Project & Workshop blocks are contiguous in the same room
        for code in ("15261109", "15252110", "CSE3-MWS", "29252110"):
            proj_slots = ScheduleSlot.objects.filter(
                requirement__subject__code=code
            ).select_related("requirement", "assigned_room")
            self.assertTrue(proj_slots.exists(), msg=f"Missing slots for {code}")
            by_sec = defaultdict(list)
            for s in proj_slots:
                by_sec[s.requirement.section].append((s.day, TEACHING_SLOTS.index(s.time_slot), s.assigned_room_id))
            for sec, items in by_sec.items():
                self.assertEqual(len(items), 2)
                self.assertEqual(items[0][0], items[1][0])  # Same day
                self.assertEqual(items[0][2], items[1][2])  # Same room
                idxs = sorted([items[0][1], items[1][1]])
                self.assertEqual(idxs[1], idxs[0] + 1)

    def test_single_input_csd_sem3_auto_syncs_and_sanitizes_corruption(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()
        client.post(reverse("teacher_login"), {"username": "teacher", "password": "mits@2026"})

        # Teacher selects ONLY CSD + Sem 3 (no section entry needed)
        client.post(
            reverse("program_select"),
            {"program": "B.Tech", "branch": "CSD", "semester": "3"},
        )

        # Enter 2 labs + 1 theory + 1 project + 1 NEC (WITHOUT teacher) ONCE via teacher_input
        t1 = Teacher.objects.get(name="Dr. Gagandeep Kaur")
        t2 = Teacher.objects.get(name="Dr. Nishant Jain")
        t3 = Teacher.objects.get(name="Dr. Manojeet Roy")
        s_th = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252102")
        s_l1 = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252106")
        s_l2 = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252107")
        s_pr = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252110")
        s_nec = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252114")

        room_a = Room.objects.get(room_name="LT2")
        room_b = Room.objects.get(room_name="SH8")

        # Theory gets separate rooms for Sec A (LT2) and Sec B (SH8)
        client.post(
            reverse("teacher_input"),
            {
                "action": "add",
                "subject": s_th.id,
                "teacher_id": t1.id,
                "room_id": room_a.id,
                "room_sec_b_id": room_b.id,
                "duration": 3,
            },
        )
        for subj, t, hrs in [(s_l1, t1, 2), (s_l2, t2, 2), (s_pr, t3, 2)]:
            client.post(
                reverse("teacher_input"),
                {"action": "add", "subject": subj.id, "teacher_id": t.id, "duration": hrs},
            )
        # NEC submitted with NO teacher (activity-based)
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": s_nec.id, "teacher_id": "", "duration": 1},
        )

        # Non-NEC subject without teacher must be rejected
        s_th2 = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252103")
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": s_th2.id, "teacher_id": "", "duration": 3},
        )
        self.assertFalse(BranchSemesterAssignment.objects.filter(subject=s_th2).exists())

        # Both Section A and Section B were populated automatically from the single input!
        self.assertEqual(TimetableEntry.objects.filter(branch="CSD", semester=3, section="A").count(), 5)
        self.assertEqual(TimetableEntry.objects.filter(branch="CSD", semester=3, section="B").count(), 5)

        gen_resp = client.post(reverse("teacher_input"), {"action": "generate"}, follow=True)
        self.assertEqual(gen_resp.status_code, 200)
        self.assertContains(gen_resp, "Activity Based")

        # Verify separate classrooms used for Theory Sec A (LT2) vs Sec B (SH8)
        th_a_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=3, requirement__section="A", requirement__subject=s_th
        ).select_related("assigned_room")
        th_b_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=3, requirement__section="B", requirement__subject=s_th
        ).select_related("assigned_room")
        self.assertEqual(th_a_slots.count(), 3)
        self.assertEqual(th_b_slots.count(), 3)
        self.assertTrue(all(s.assigned_room.room_name == "LT2" for s in th_a_slots))
        self.assertTrue(all(s.assigned_room.room_name == "SH8" for s in th_b_slots))

        # Verify NEC ran with no fixed teacher on Tuesday 5-6 PM
        nec_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=3, requirement__subject=s_nec
        ).select_related("requirement")
        self.assertEqual(nec_slots.count(), 2)
        self.assertTrue(all(s.requirement.teacher is None for s in nec_slots))
        audit_schedule(raise_on_error=True)

        # Simulate DB corruption post-copy: delete 1 lab from Section B and verify plain-language error
        TimetableEntry.objects.filter(
            branch="CSD", semester=3, section="B", subject=s_l2
        ).delete()
        bad_res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=5.0)
        self.assertFalse(bad_res.success)
        self.assertTrue(
            any("section b is missing" in d.lower() and s_l2.name.lower() in d.lower() for d in bad_res.diagnostics),
            msg=f"Expected specific missing lab & section message, got: {bad_res.diagnostics}",
        )

    def test_nec_config_rejects_duplicate_year_days_and_supports_custom_day(self):
        seed_all(reset=True, include_mappings=True)
        cfg = ScheduleSettings.get_solo()
        cfg.nec_day_by_year = {"1": "Friday", "2": "Tuesday", "3": "Wednesday", "4": "Thursday"}
        cfg.save()

        res = solve_global_timetable(branch="CSE", semester=1, section="A", time_limit_seconds=8.0)
        self.assertTrue(res.success, msg=f"{res.message} | {res.diagnostics}")
        nec = ScheduleSlot.objects.filter(
            requirement__branch="CSE", requirement__semester=1, requirement__subject__is_nec=True
        )
        self.assertTrue(nec.exists())
        self.assertTrue(all(s.day == "Friday" for s in nec))

        # Duplicate NEC day between Year 1 and Year 2 must fail loudly
        cfg.nec_day_by_year = {"1": "Tuesday", "2": "Tuesday", "3": "Wednesday", "4": "Thursday"}
        cfg.save()
        bad_res = solve_global_timetable(time_limit_seconds=5.0)
        self.assertFalse(bad_res.success)
        self.assertTrue(any("nec day conflict" in d.lower() for d in bad_res.diagnostics))

    def test_paired_lab_shared_teacher_conflict_detection_and_resolution(self):
        seed_all(reset=True, include_mappings=True)
        # Force both labs in CSE Sem 7 to share the exact same primary teacher -> must fail loudly
        shared_teacher = Teacher.objects.get(name="Manisha Pathak")
        TimetableEntry.objects.filter(
            branch="CSE", semester=7, subject__type="LAB"
        ).update(teacher=shared_teacher, lab_instructor=None)

        res = solve_global_timetable(branch="CSE", semester=7, section="A", time_limit_seconds=8.0)
        self.assertFalse(res.success)
        self.assertTrue(
            any("teacher conflict" in d.lower() and "lab_instructor" in d.lower() for d in res.diagnostics),
            msg=f"Expected paired-lab teacher conflict explanation, got: {res.diagnostics}",
        )

        # Resolve by assigning separate lab instructors to Section B's paired labs
        TimetableEntry.objects.filter(
            branch="CSE", semester=7, section="B", subject__code="CSE7-PSC"
        ).update(lab_instructor=Teacher.objects.get(name="Dr. R. K. Gupta"))
        TimetableEntry.objects.filter(
            branch="CSE", semester=7, section="B", subject__code="CSE7-CPS"
        ).update(lab_instructor=Teacher.objects.get(name="Yamini Richhariya"))

        resolved = solve_global_timetable(branch="CSE", semester=7, section="A", time_limit_seconds=8.0)
        self.assertTrue(resolved.success, msg=f"{resolved.message} | {resolved.diagnostics}")

    def test_audit_fails_loudly_for_every_clash_type(self):
        seed_all(reset=True, include_mappings=True)
        e_a_th1 = TimetableEntry.objects.get(branch="CSE", semester=1, section="A", subject__code="15261101")
        e_b_th1 = TimetableEntry.objects.get(branch="CSE", semester=1, section="B", subject__code="15261101")
        e_a_th2 = TimetableEntry.objects.get(branch="CSE", semester=1, section="A", subject__code="15261102")
        e_a_lab1 = TimetableEntry.objects.get(branch="CSE", semester=1, section="A", subject__code="15261106")
        e_b_lab1 = TimetableEntry.objects.get(branch="CSE", semester=1, section="B", subject__code="15261106")
        e_a_nec = TimetableEntry.objects.get(branch="CSE", semester=1, section="A", subject__code="CSE1-NEC")

        r1 = Room.objects.get(room_name="LT2")
        r2 = Room.objects.get(room_name="004")
        lab1 = Room.objects.get(room_name="PL1-LAB")
        lab2 = Room.objects.get(room_name="PL2-LAB")

        # 1) Teacher + Room clash (same shared teacher & same room in Mon 10-11),
        # 2) Section clash + Mid-day gap (Mon 10-11 & 12-1 skipping 11-12),
        # 3) Lab split across lunch (Mon 12-1 & 2-3) + unpaired + same lab in A & B,
        # 4) NEC placed on wrong day/slot + non-NEC overlapping NEC slot
        ScheduleSlot.objects.bulk_create([
            ScheduleSlot(requirement=e_a_th1, assigned_room=r1, day="Monday", time_slot=TEACHING_SLOTS[0]),
            ScheduleSlot(requirement=e_b_th1, assigned_room=r1, day="Monday", time_slot=TEACHING_SLOTS[0]),
            ScheduleSlot(requirement=e_a_th2, assigned_room=r2, day="Monday", time_slot=TEACHING_SLOTS[0]),
            ScheduleSlot(requirement=e_a_th2, assigned_room=r2, day="Monday", time_slot=TEACHING_SLOTS[2]),
            ScheduleSlot(requirement=e_a_lab1, assigned_room=lab1, day="Wednesday", time_slot=TEACHING_SLOTS[2]),
            ScheduleSlot(requirement=e_a_lab1, assigned_room=lab1, day="Wednesday", time_slot=TEACHING_SLOTS[3]),
            ScheduleSlot(requirement=e_b_lab1, assigned_room=lab2, day="Wednesday", time_slot=TEACHING_SLOTS[2]),
            ScheduleSlot(requirement=e_b_lab1, assigned_room=lab2, day="Wednesday", time_slot=TEACHING_SLOTS[3]),
            ScheduleSlot(requirement=e_a_nec, assigned_room=r2, day="Friday", time_slot=TEACHING_SLOTS[1]),
        ])

        audit = audit_schedule()
        self.assertFalse(audit["is_valid"])
        self.assertTrue(audit["teacher_clashes"])
        self.assertTrue(audit["room_clashes"])
        self.assertTrue(audit["section_clashes"])
        self.assertTrue(audit["mid_day_gaps"])
        self.assertTrue(audit["lab_continuity_violations"])
        self.assertTrue(audit["nec_violations"])
        self.assertTrue(audit["paired_lab_violations"])
        with self.assertRaises(ScheduleValidationError):
            audit_schedule(raise_on_error=True)

    def test_rbac_student_vs_teacher_access(self):
        seed_all(reset=True, include_mappings=True)
        Room.objects.create(room_name="CSD-R4", branch="CSD", room_type="THEORY", capacity=70)
        Room.objects.create(room_name="CSD-R5", branch="CSD", room_type="THEORY", capacity=70)
        res = solve_global_timetable(time_limit_seconds=25.0)
        self.assertTrue(res.success, msg=f"RBAC global solve failed: {res.message} | {res.diagnostics}")

        client = Client()
        client.get(reverse("select_role", args=["student"]))
        for url_name in ("teacher_input", "generate_timetable", "admin_panel"):
            resp = client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/teacher/login/", resp.url)

        resp = client.post(
            reverse("program_select"),
            {"program": "B.Tech", "branch": "CSE", "semester": "3", "section": "A"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Academic Schedule: CSE")
        self.assertNotContains(resp, "Edit Section Mappings")

        pdf_resp = client.get(reverse("download_pdf"))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")

    def test_more_than_five_labs_allows_multiple_labs_per_day_and_passes_audit(self):
        seed_all(reset=True, include_mappings=False)
        csd_branch = Branch.objects.get(name="CSD")
        teachers = list(Teacher.objects.filter(department="CSD")[:7])

        # Create 6 distinct 2-hour labs in CSD Sem 1 (> 5 labs in a 5-day week)
        extra_labs = [
            ("CSD1-L4", "Extra Lab 4"),
            ("CSD1-L5", "Extra Lab 5"),
            ("CSD1-L6", "Extra Lab 6"),
        ]
        for code, name in extra_labs:
            Subject.objects.create(
                branch=csd_branch,
                semester_id=1,
                code=code,
                name=name,
                short_code=code,
                type="LAB",
                weekly_lectures=2,
                session_duration=2,
            )

        lab_subjs = list(Subject.objects.filter(branch=csd_branch, semester_id=1, type="LAB"))
        self.assertEqual(len(lab_subjs), 6)
        for idx, subj in enumerate(lab_subjs):
            BranchSemesterAssignment.objects.create(
                branch="CSD",
                semester=1,
                subject=subj,
                teacher=teachers[idx],
                weekly_hours=2,
            )

        # Add 3 Theory courses + 1 NEC so each section has realistic load (12+9+1 = 22h)
        for idx, subj in enumerate(Subject.objects.filter(branch=csd_branch, semester_id=1, type="THEORY")[:3]):
            BranchSemesterAssignment.objects.create(
                branch="CSD",
                semester=1,
                subject=subj,
                teacher=teachers[(idx + 4) % len(teachers)],
                weekly_hours=3,
            )

        from accounts.sync import sync_branch_semester_to_sections
        sync_branch_semester_to_sections(branch="CSD", semester=1)

        res = solve_global_timetable(branch="CSD", semester=1, section="A", time_limit_seconds=12.0)
        self.assertTrue(res.success, msg=f"Failed with >5 labs: {res.message} | {res.diagnostics}")
        audit = audit_schedule(raise_on_error=True)
        self.assertTrue(audit["is_valid"])
        self.assertEqual(audit["daily_lab_limit_violations"], [])
        self.assertEqual(audit["paired_lab_violations"], [])
        self.assertEqual(audit["mid_day_gaps"], [])

        # Confirm 6 lab sessions were spread across 5 days (max 2 on any single day)
        day_lab_counts = defaultdict(set)
        for sl in ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=1, requirement__section="A", requirement__subject__type="LAB"
        ).select_related("requirement"):
            day_lab_counts[sl.day].add(sl.requirement.subject_id)
        self.assertEqual(sum(len(v) for v in day_lab_counts.values()), 6)
        self.assertEqual(max(len(v) for v in day_lab_counts.values()), 2)

    def test_stale_unpaired_legacy_slots_reconciled_on_solve(self):
        seed_all(reset=True, include_mappings=False)
        # Simulate stale legacy CSD Sem 1 Sec A lab slot left in DB before single-input upgrade
        s_lab_csd1 = Subject.objects.get(branch__name="CSD", semester_id=1, code="29261106")
        t_csd = Teacher.objects.get(name="Dr. Rohit Agrawal")
        lab_room = Room.objects.get(room_name="PL1-LAB")
        legacy_entry = TimetableEntry.objects.create(
            branch="CSD", semester=1, section="A", subject=s_lab_csd1, teacher=t_csd, batch="ALL", weekly_hours=2
        )
        ScheduleSlot.objects.create(requirement=legacy_entry, assigned_room=lab_room, day="Monday", time_slot=TEACHING_SLOTS[0])
        ScheduleSlot.objects.create(requirement=legacy_entry, assigned_room=lab_room, day="Monday", time_slot=TEACHING_SLOTS[1])

        # Now add valid single-input CSD Sem 3 mappings and solve CSD Sem 3
        s_th = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252102")
        s_l1 = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252106")
        s_l2 = Subject.objects.get(branch__name="CSD", semester_id=3, code="29252107")
        t1 = Teacher.objects.get(name="Dr. Gagandeep Kaur")
        t2 = Teacher.objects.get(name="Dr. Nishant Jain")
        for subj, t, hrs in [(s_th, t1, 3), (s_l1, t1, 2), (s_l2, t2, 2)]:
            BranchSemesterAssignment.objects.create(branch="CSD", semester=3, subject=subj, teacher=t, weekly_hours=hrs)

        from accounts.sync import sync_branch_semester_to_sections
        sync_branch_semester_to_sections(branch="CSD", semester=3)

        res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=10.0)
        self.assertTrue(res.success, msg=f"Stale legacy slots blocked solve: {res.message} | {res.diagnostics}")
        self.assertEqual(res.audit["total_clashes"], 0)

    def test_versioned_rules_pin_days_time_and_teacher_blocks(self):
        seed_all(reset=True, include_mappings=False)
        csd = Branch.objects.get(name="CSD")
        subj_dsa = Subject.objects.get(branch=csd, semester_id=3, code="29252102")
        subj_se = Subject.objects.get(branch=csd, semester_id=3, code="29252103")
        t1 = Teacher.objects.get(name="Dr. Gagandeep Kaur")
        t2 = Teacher.objects.get(name="Dr. Nishant Jain")

        BranchSemesterAssignment.objects.create(branch="CSD", semester=3, subject=subj_dsa, teacher=t1, weekly_hours=3)
        BranchSemesterAssignment.objects.create(branch="CSD", semester=3, subject=subj_se, teacher=t2, weekly_hours=3)
        from accounts.sync import sync_branch_semester_to_sections
        sync_branch_semester_to_sections(branch="CSD", semester=3)

        PolicyVersion.objects.get_or_create(code="2026-ODD", defaults={"name": "Odd 2026", "is_active": True})
        PolicyVersion.objects.get_or_create(code="2026-EVEN", defaults={"name": "Even 2026", "is_active": False})
        cfg = ScheduleSettings.get_solo()
        cfg.active_policy_version = "2026-ODD"
        cfg.save()

        # HARD rule in active policy 2026-ODD: DSA (CSD 3A) only on MON/THU/FRI, and t2 unavailable Friday
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_PIN_DAYS",
            rule_type="PIN_DAYS",
            branch="CSD",
            semester=3,
            section="A",
            subject_code="29252102",
            allowed_days=["Monday", "Thursday", "Friday"],
            strength="HARD",
        )
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_PIN_TIME",
            rule_type="PIN_TIME",
            branch="CSD",
            semester=3,
            section="A",
            subject_code="29252103",
            time_range="14:00-17:00",
            strength="SOFT",
            penalty_weight=40,
        )
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_T_BLK",
            rule_type="BLOCK_TEACHER",
            teacher=t2,
            allowed_days=["Friday"],
            time_range="10:00-18:00",
            strength="HARD",
        )
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_B2B",
            rule_type="AVOID_BACK_TO_BACK_THEORY",
            branch="CSD",
            semester=3,
            section="ALL",
            strength="SOFT",
            penalty_weight=20,
        )
        # Rule belonging to inactive policy 2026-EVEN MUST be ignored when 2026-ODD is active
        SchedulingRule.objects.create(
            policy_version="2026-EVEN",
            rule_code="R_OTHER_VER",
            rule_type="PIN_DAYS",
            branch="CSD",
            semester=3,
            section="A",
            subject_code="29252102",
            allowed_days=["Tuesday"],
            strength="HARD",
        )

        res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=12.0)
        self.assertTrue(res.success, msg=f"{res.message} | {res.diagnostics}")
        self.assertEqual(res.audit["rule_violations"], [])

        dsa_days = set(
            ScheduleSlot.objects.filter(
                requirement__branch="CSD", requirement__semester=3, requirement__section="A", requirement__subject__code="29252102"
            ).values_list("day", flat=True)
        )
        self.assertTrue(dsa_days.issubset({"Monday", "Thursday", "Friday"}), msg=f"DSA scheduled outside pinned days: {dsa_days}")

        t2_friday = ScheduleSlot.objects.filter(requirement__teacher=t2, day="Friday").count()
        self.assertEqual(t2_friday, 0, msg="Teacher HARD unavailability on Friday was violated")

    def test_pinned_slot_shared_teacher_conflict_explainer(self):
        seed_all(reset=True, include_mappings=False)
        csd = Branch.objects.get(name="CSD")
        subj_dsa = Subject.objects.get(branch=csd, semester_id=3, code="29252102")
        shared_teacher = Teacher.objects.get(name="Dr. Gagandeep Kaur")

        BranchSemesterAssignment.objects.create(branch="CSD", semester=3, subject=subj_dsa, teacher=shared_teacher, weekly_hours=2)
        from accounts.sync import sync_branch_semester_to_sections
        sync_branch_semester_to_sections(branch="CSD", semester=3)

        PolicyVersion.objects.get_or_create(code="2026-ODD", defaults={"name": "Odd 2026", "is_active": True})
        # Pin BOTH Sec A and Sec B with the SAME shared teacher to exact Thu 10:00-11:00
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_CONFLICT_A",
            rule_type="PIN_DAY_AND_TIME",
            branch="CSD",
            semester=3,
            section="A",
            subject_code="29252102",
            allowed_days=["Thursday"],
            time_range="10:00-11:00",
            strength="HARD",
        )
        SchedulingRule.objects.create(
            policy_version="2026-ODD",
            rule_code="R_CONFLICT_B",
            rule_type="PIN_DAY_AND_TIME",
            branch="CSD",
            semester=3,
            section="B",
            subject_code="29252102",
            allowed_days=["Thursday"],
            time_range="10:00-11:00",
            strength="HARD",
        )

        res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=8.0)
        self.assertFalse(res.success)
        joined = " ".join(res.diagnostics)
        self.assertIn("DS", joined)
        self.assertIn(shared_teacher.name, joined)
        self.assertIn("busy in", joined)

    def test_excel_dry_run_rejects_errors_and_builds_error_report(self):
        seed_all(reset=True, include_mappings=False)

        wb = openpyxl.Workbook()
        ws_alloc = wb.active
        ws_alloc.title = "allocations"
        ws_alloc.append([
            "session", "branch", "semester", "section", "subject_code", "subject_name",
            "teacher_id", "teacher_name", "weekly_slots", "is_lab", "duration_slots",
            "preferred_room", "paired_section_sync",
        ])
        # Bad row 1: "SEC A" format mismatch, unknown room "NO-ROOM", missing non-NEC teacher
        ws_alloc.append([
            "2026-ODD", "CSD", 3, "SEC A", "29252102", "Data Structures",
            "", "", 3, "FALSE", 1, "NO-ROOM", "FALSE",
        ])
        # Bad row 2: Lab scheduled into THEORY room LT2 (room type mismatch)
        ws_alloc.append([
            "2026-ODD", "CSD", 3, "A", "29252106", "Data Structures Lab",
            "", "Dr. Gagandeep Kaur", 2, "TRUE", 2, "LT2", "TRUE",
        ])

        ws_rooms = wb.create_sheet("rooms")
        ws_rooms.append(["room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"])
        ws_rooms.append(["LT2", "LECTURE", "TRUE", "FALSE", 140, "TRUE"])

        ws_teachers = wb.create_sheet("teachers")
        ws_teachers.append(["teacher_id", "name", "department", "max_per_day", "unavailable_slots"])
        ws_teachers.append(["T01", "Dr. Gagandeep Kaur", "CSD", 4, ""])

        ws_rules = wb.create_sheet("constraints")
        ws_rules.append(["rule_id", "session", "branch", "semester", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"])
        ws_rules.append(["R1", "2026-ODD", "CSD", 3, "A", "29252102", "PIN_DAYS", "INVALIDDAY", "NONE", "HARD", "Bad day"])

        buf = io.BytesIO()
        wb.save(buf)

        dry = dry_run_import(buf.getvalue(), "bad_upload.xlsx")
        self.assertFalse(dry["can_commit"])
        self.assertEqual(dry["total_errors"], 3)

        alloc_errs = " | ".join(r["message"] for r in dry["preview_sheets"]["allocations"])
        self.assertIn("SEC A", alloc_errs)
        self.assertIn("NO-ROOM", alloc_errs)
        self.assertIn("cannot use non-lab room", alloc_errs)

        err_xlsx = build_error_report_xlsx(dry)
        wb_err = openpyxl.load_workbook(io.BytesIO(err_xlsx))
        self.assertIn("allocations", wb_err.sheetnames)
        self.assertEqual(wb_err["allocations"].cell(1, wb_err["allocations"].max_column).value, "Validation_Message")

    def test_excel_template_download_and_green_import_commit_and_solve(self):
        seed_all(reset=True, include_mappings=False)

        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)

        tpl_resp = client.get(reverse("admin_download_template"))
        self.assertEqual(tpl_resp.status_code, 200)
        tpl_bytes = tpl_resp.content
        wb_tpl = openpyxl.load_workbook(io.BytesIO(tpl_bytes))
        for required_sheet in ("allocations", "rooms", "teachers", "constraints"):
            self.assertIn(required_sheet, wb_tpl.sheetnames)

        # Build a clean green 4-sheet workbook for CSD Sem 3 (Theory + 2 Paired Labs + Rules)
        wb = openpyxl.Workbook()
        ws_alloc = wb.active
        ws_alloc.title = "allocations"
        ws_alloc.append([
            "session", "branch", "semester", "section", "subject_code", "subject_name",
            "teacher_id", "teacher_name", "weekly_slots", "is_lab", "duration_slots",
            "preferred_room", "paired_section_sync",
        ])
        ws_alloc.append(["2026-ODD", "CSD", 3, "A", "29252102", "Data Structures", "T01", "Dr. Gagandeep Kaur", 3, "FALSE", 1, "004", "FALSE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "B", "29252102", "Data Structures", "T01", "Dr. Gagandeep Kaur", 3, "FALSE", 1, "LT2", "FALSE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "A", "29252106", "DSTRUC Lab", "T01", "Dr. Gagandeep Kaur", 2, "TRUE", 2, "PL1-LAB", "TRUE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "B", "29252106", "DSTRUC Lab", "T01", "Dr. Gagandeep Kaur", 2, "TRUE", 2, "PL2-LAB", "TRUE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "A", "29252107", "DBMS Lab", "T02", "Dr. Nishant Jain", 2, "TRUE", 2, "PL2-LAB", "TRUE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "B", "29252107", "DBMS Lab", "T02", "Dr. Nishant Jain", 2, "TRUE", 2, "PL1-LAB", "TRUE"])

        ws_rooms = wb.create_sheet("rooms")
        ws_rooms.append(["room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"])
        ws_rooms.append(["PL2-LAB", "BOTH", "TRUE", "TRUE", 40, "TRUE"])

        ws_teachers = wb.create_sheet("teachers")
        ws_teachers.append(["teacher_id", "name", "department", "max_per_day", "unavailable_slots"])
        ws_teachers.append(["T01", "Dr. Gagandeep Kaur", "CSD", 4, ""])
        ws_teachers.append(["T02", "Dr. Nishant Jain", "CSD", 4, ""])

        ws_rules = wb.create_sheet("constraints")
        ws_rules.append(["rule_id", "session", "branch", "semester", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"])
        ws_rules.append(["R1", "2026-ODD", "CSD", 3, "A", "29252102", "PIN_DAYS", "MON/THU/FRI", "NONE", "HARD", "DSA on Mon Thu Fri"])
        ws_rules.append(["R2", "2026-ODD", "ALL", "ALL", "ALL", "ALL", "BLOCK_SLOTS", "MON/TUE/WED/THU/FRI", "13:00-14:00", "HARD", "Lunch break"])

        buf = io.BytesIO()
        wb.save(buf)

        # Exercise HTTP dry-run upload, error report download, and commit endpoint
        upload = SimpleUploadedFile(
            "green_upload.xlsx",
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        dry_resp = client.post(reverse("admin_import_excel"), {"import_file": upload}, follow=True)
        self.assertEqual(dry_resp.status_code, 200)
        err_dl_resp = client.get(reverse("admin_download_import_errors"))
        self.assertEqual(err_dl_resp.status_code, 200)
        commit_resp = client.post(reverse("admin_import_excel"), {"action": "commit"}, follow=True)
        self.assertEqual(commit_resp.status_code, 200)

        dry = dry_run_import(buf.getvalue(), "green_upload.xlsx")
        self.assertTrue(dry["can_commit"], msg=f"Unexpected dry-run errors: {dry}")
        count_before = TimetableEntry.objects.filter(branch="CSD", semester=3).count()
        commit_import_payload(dry["payload"])
        count_after = TimetableEntry.objects.filter(branch="CSD", semester=3).count()
        self.assertEqual(count_before, count_after)

        # Confirm BOTH room capability updated cleanly
        pl2 = Room.objects.get(room_name="PL2-LAB")
        self.assertTrue(pl2.can_host_theory and pl2.can_host_lab)

        res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=12.0)
        self.assertTrue(res.success, msg=f"Solve after green Excel import failed: {res.message} | {res.diagnostics}")
        self.assertEqual(res.audit["total_clashes"], 0)
        dsa_a_days = set(
            ScheduleSlot.objects.filter(
                requirement__branch="CSD", requirement__semester=3, requirement__section="A", requirement__subject__code="29252102"
            ).values_list("day", flat=True)
        )
        self.assertTrue(dsa_a_days.issubset({"Monday", "Thursday", "Friday"}))

    def test_four_template_downloads_prefill_and_dropdowns(self):
        seed_all(reset=True, include_mappings=True)
        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))
        client.post(
            reverse("program_select"),
            {"program": "B.Tech", "branch": "CSE", "semester": "3"},
        )

        # 01_allocations
        r1 = client.get(reverse("download_teacher_template", args=["01_allocations"]))
        self.assertEqual(r1.status_code, 200)
        wb1 = openpyxl.load_workbook(io.BytesIO(r1.content))
        ws1 = wb1.active
        self.assertEqual(
            [c.value for c in ws1[1]],
            [
                "section", "subject_code", "subject_name", "teacher_id", "teacher_name",
                "weekly_slots", "is_lab", "duration_slots", "preferred_room", "paired_section_sync",
            ],
        )
        self.assertGreater(ws1.max_row, 5)
        self.assertGreaterEqual(len(ws1.data_validations.dataValidation), 3)

        # 02_constraints
        r2 = client.get(reverse("download_teacher_template", args=["02_constraints"]))
        self.assertEqual(r2.status_code, 200)
        wb2 = openpyxl.load_workbook(io.BytesIO(r2.content))
        ws2 = wb2.active
        self.assertEqual(
            [c.value for c in ws2[1]],
            ["rule_id", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"],
        )
        dvs2 = [dv.formula1 for dv in ws2.data_validations.dataValidation]
        self.assertTrue(any("PIN_DAY_AND_TIME" in f for f in dvs2))

        # 03_teachers_availability
        r3 = client.get(reverse("download_teacher_template", args=["03_teachers_availability"]))
        self.assertEqual(r3.status_code, 200)
        wb3 = openpyxl.load_workbook(io.BytesIO(r3.content))
        ws3 = wb3.active
        self.assertEqual(
            [c.value for c in ws3[1]],
            ["teacher_id", "teacher_name", "day", "blocked_time_range", "strength", "reason"],
        )
        self.assertGreater(ws3.max_row, 1)

        # 04_rooms
        r4 = client.get(reverse("download_teacher_template", args=["04_rooms"]))
        self.assertEqual(r4.status_code, 200)
        wb4 = openpyxl.load_workbook(io.BytesIO(r4.content))
        ws4 = wb4.active
        self.assertEqual(
            [c.value for c in ws4[1]],
            ["room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"],
        )
        self.assertEqual(ws4.max_row, 16)

    def test_four_file_upload_strict_validation_rejects_bad_rows(self):
        seed_all(reset=True, include_mappings=False)
        from accounts.importer import validate_four_templates

        t_real = Teacher.objects.get(teacher_code="T01")
        wb1 = openpyxl.Workbook()
        ws1 = wb1.active
        ws1.append([
            "section", "subject_code", "subject_name", "teacher_id", "teacher_name",
            "weekly_slots", "is_lab", "duration_slots", "preferred_room", "paired_section_sync",
        ])
        # Bad row: valid teacher_name BUT bogus teacher_id ('T999') -> must reject because matching uses teacher_id only!
        ws1.append(["A", "29252102", "Data Structures", "T999", t_real.name, 3, "FALSE", 1, "113A", "FALSE"])
        # Bad row: is_lab=TRUE with duration_slots=1 and odd weekly_slots=3 and unknown room
        ws1.append(["SEC B", "29252106", "DSTRUC Lab", "T01", t_real.name, 3, "TRUE", 1, "UNKNOWN-RM", "TRUE"])

        b1 = io.BytesIO()
        wb1.save(b1)

        wb3 = openpyxl.Workbook()
        ws3 = wb3.active
        ws3.append(["teacher_id", "teacher_name", "day", "blocked_time_range", "strength", "reason"])
        ws3.append(["BAD-ID", t_real.name, "FRI", "10:00-18:00", "HARD", "Leave"])
        b3 = io.BytesIO()
        wb3.save(b3)

        res = validate_four_templates(
            "CSD",
            3,
            {
                "allocations": (b1.getvalue(), "01_allocations.xlsx"),
                "teachers": (b3.getvalue(), "03_teachers_availability.xlsx"),
            },
        )
        self.assertFalse(res["is_valid"])
        joined = "\n".join(res["errors"])
        self.assertIn("[01_allocations.xlsx] Row 2:", joined)
        self.assertIn("T999", joined)
        self.assertIn("[01_allocations.xlsx] Row 3:", joined)
        self.assertIn("duration_slots=2", joined)
        self.assertIn("[03_teachers_availability.xlsx] Row 2:", joined)
        # Confirm zero partial DB writes
        self.assertEqual(TimetableEntry.objects.filter(branch="CSD", semester=3).count(), 0)

    def test_four_file_upload_preview_inline_edit_submit_and_solve(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSD", "semester": "3"})

        t1 = Teacher.objects.get(department="CSD", teacher_code="T01")
        t2 = Teacher.objects.get(department="CSD", teacher_code="T02")
        t3 = Teacher.objects.get(department="CSD", teacher_code="T03")

        # 01_allocations.xlsx
        wb1 = openpyxl.Workbook()
        ws1 = wb1.active
        ws1.append([
            "section", "subject_code", "subject_name", "teacher_id", "teacher_name",
            "weekly_slots", "is_lab", "duration_slots", "preferred_room", "paired_section_sync",
        ])
        ws1.append(["A", "29252102", "Data Structures", t1.teacher_code, "Display Only Wrong Name", 3, "FALSE", 1, "004", "FALSE"])
        ws1.append(["B", "29252102", "Data Structures", t1.teacher_code, "", 3, "FALSE", 1, "LT2", "FALSE"])
        ws1.append(["A", "29252103", "Software Engineering", t3.teacher_code, "", 3, "FALSE", 1, "LT2", "FALSE"])
        ws1.append(["B", "29252103", "Software Engineering", t3.teacher_code, "", 3, "FALSE", 1, "004", "FALSE"])
        ws1.append(["A", "29252106", "DSTRUC Lab", t1.teacher_code, "", 2, "TRUE", 2, "PL1-LAB", "TRUE"])
        ws1.append(["B", "29252106", "DSTRUC Lab", t1.teacher_code, "", 2, "TRUE", 2, "PL1-LAB", "TRUE"])
        ws1.append(["A", "29252107", "DBMS Lab", t2.teacher_code, "", 2, "TRUE", 2, "PL2-LAB", "TRUE"])
        ws1.append(["B", "29252107", "DBMS Lab", t2.teacher_code, "", 2, "TRUE", 2, "PL2-LAB", "TRUE"])
        b1 = io.BytesIO()
        wb1.save(b1)

        # 02_constraints.xlsx
        wb2 = openpyxl.Workbook()
        ws2 = wb2.active
        ws2.append(["rule_id", "section", "subject_code", "rule_type", "allowed_days", "time_range", "strength", "notes"])
        ws2.append(["R1", "A", "29252102", "PIN_DAY_AND_TIME", "MON;WED;FRI", "10:00-12:00", "HARD", "Mon/Wed/Fri morning block"])
        ws2.append(["R2", "B", "29252102", "PIN_DAYS", "MON;THU;FRI", "", "HARD", "Mon Thu Fri only"])
        ws2.append(["R3", "A", "29252103", "PIN_TIME", "", "14:00-16:00", "SOFT", "Afternoon preferred"])
        ws2.append(["R4", "A", "29252106", "AUTO", "", "", "", "Default"])
        ws2.append(["R5", "ALL", "ALL", "BLOCK_SLOTS", "MON;TUE;WED;THU;FRI", "13:00-14:00", "HARD", "Lunch break"])
        b2 = io.BytesIO()
        wb2.save(b2)

        # 03_teachers_availability.xlsx
        wb3 = openpyxl.Workbook()
        ws3 = wb3.active
        ws3.append(["teacher_id", "teacher_name", "day", "blocked_time_range", "strength", "reason"])
        ws3.append([t3.teacher_code, "Display Only", "FRI", "10:00-18:00", "HARD", "Research duty"])
        ws3.append([t1.teacher_code, "", "WED", "15:00-18:00", "SOFT", "Dept meeting"])
        b3 = io.BytesIO()
        wb3.save(b3)

        # 04_rooms.xlsx (mark SH8 inactive active=FALSE)
        wb4 = openpyxl.Workbook()
        ws4 = wb4.active
        ws4.append(["room_code", "room_type", "can_host_theory", "can_host_lab", "capacity", "active"])
        ws4.append(["LT2", "LECTURE", "TRUE", "FALSE", 140, "TRUE"])
        ws4.append(["004", "CLASSROOM", "TRUE", "FALSE", 70, "TRUE"])
        ws4.append(["SH8", "CLASSROOM", "TRUE", "FALSE", 70, "FALSE"])
        ws4.append(["PL1-LAB", "LAB", "FALSE", "TRUE", 35, "TRUE"])
        ws4.append(["PL2-LAB", "BOTH", "TRUE", "TRUE", 40, "TRUE"])
        b4 = io.BytesIO()
        wb4.save(b4)

        resp = client.post(
            reverse("teacher_input"),
            {
                "action": "preview_upload",
                "allocations_file": SimpleUploadedFile("01_allocations.xlsx", b1.getvalue()),
                "constraints_file": SimpleUploadedFile("02_constraints.xlsx", b2.getvalue()),
                "teachers_file": SimpleUploadedFile("03_teachers_availability.xlsx", b3.getvalue()),
                "rooms_file": SimpleUploadedFile("04_rooms.xlsx", b4.getvalue()),
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Preview &amp; Edit All Data")

        # Submit inline from Preview page (also changing R2 allowed_days inline to MON;THU)
        ws_sess = client.session["teacher_workspace"]
        post_data = {
            "action": "submit_generate",
            "policy_version": ws_sess["policy_version"],
            "section_size": "60",
            "lab_batch_size": "35",
            "max_labs_per_day": "1",
            "alloc_count": str(len(ws_sess["allocations"])),
            "const_count": str(len(ws_sess["constraints"])),
            "ta_count": str(len(ws_sess["teacher_availability"])),
            "room_count": str(len(ws_sess["rooms"])),
        }
        for i, a in enumerate(ws_sess["allocations"]):
            post_data[f"alloc_{i}_section"] = a["section"]
            post_data[f"alloc_{i}_subject_code"] = a["subject_code"]
            post_data[f"alloc_{i}_subject_name"] = a["subject_name"]
            post_data[f"alloc_{i}_subject_type"] = a["subject_type"]
            post_data[f"alloc_{i}_is_nec"] = "TRUE" if a["is_nec"] else "FALSE"
            post_data[f"alloc_{i}_teacher_id"] = a["teacher_id"]
            post_data[f"alloc_{i}_teacher_name"] = a["teacher_name"]
            post_data[f"alloc_{i}_weekly_slots"] = str(a["weekly_slots"])
            post_data[f"alloc_{i}_is_lab"] = "TRUE" if a["is_lab"] else "FALSE"
            post_data[f"alloc_{i}_duration_slots"] = str(a["duration_slots"])
            post_data[f"alloc_{i}_preferred_room"] = a["preferred_room"]
            post_data[f"alloc_{i}_paired_section_sync"] = "TRUE" if a["paired_section_sync"] else "FALSE"
        for i, c in enumerate(ws_sess["constraints"]):
            post_data[f"const_{i}_rule_id"] = c["rule_id"]
            post_data[f"const_{i}_section"] = c["section"]
            post_data[f"const_{i}_subject_code"] = c["subject_code"]
            post_data[f"const_{i}_rule_type"] = c["rule_type"]
            post_data[f"const_{i}_allowed_days"] = "TUE;THU;FRI" if c["rule_id"] == "R2" else c["allowed_days"]
            post_data[f"const_{i}_time_range"] = c["time_range"]
            post_data[f"const_{i}_strength"] = c["strength"]
            post_data[f"const_{i}_notes"] = c["notes"]
            if c.get("is_active", True):
                post_data[f"const_{i}_is_active"] = "on"
        for i, ta in enumerate(ws_sess["teacher_availability"]):
            post_data[f"ta_{i}_teacher_id"] = ta["teacher_id"]
            post_data[f"ta_{i}_teacher_name"] = ta["teacher_name"]
            post_data[f"ta_{i}_day"] = ta["day"]
            post_data[f"ta_{i}_blocked_time_range"] = ta["blocked_time_range"]
            post_data[f"ta_{i}_strength"] = ta["strength"]
            post_data[f"ta_{i}_reason"] = ta["reason"]
            if ta.get("is_active", True):
                post_data[f"ta_{i}_is_active"] = "on"
        for i, rm in enumerate(ws_sess["rooms"]):
            post_data[f"room_{i}_room_code"] = rm["room_code"]
            post_data[f"room_{i}_room_type"] = rm["room_type"]
            if rm.get("can_host_theory"):
                post_data[f"room_{i}_can_host_theory"] = "on"
            if rm.get("can_host_lab"):
                post_data[f"room_{i}_can_host_lab"] = "on"
            post_data[f"room_{i}_capacity"] = str(rm["capacity"])
            if rm.get("active", True):
                post_data[f"room_{i}_active"] = "on"

        gen_resp = client.post(reverse("teacher_preview"), post_data, follow=True)
        self.assertEqual(gen_resp.status_code, 200)
        self.assertContains(gen_resp, "0 clashes")

        audit = audit_schedule(raise_on_error=True)
        self.assertEqual(audit["total_clashes"], 0)
        # Confirm inactive room SH8 was never used
        self.assertEqual(ScheduleSlot.objects.filter(assigned_room__room_name="SH8").count(), 0)
        # Confirm t3 HARD block on Friday honored
        self.assertEqual(ScheduleSlot.objects.filter(requirement__teacher=t3, day="Friday").count(), 0)
        # Confirm inline edit R2 (Sec B 29252102 only Tue/Thu/Fri) honored
        b_days = set(
            ScheduleSlot.objects.filter(
                requirement__branch="CSD", requirement__semester=3, requirement__section="B", requirement__subject__code="29252102"
            ).values_list("day", flat=True)
        )
        self.assertTrue(b_days.issubset({"Tuesday", "Thursday", "Friday"}), msg=f"Inline R2 edit failed: {b_days}")
        # Confirm generated timetable is visible on teacher_input page too
        ti_resp = client.get(reverse("teacher_input"))
        self.assertContains(ti_resp, "Generated Timetable — CSD Sem 3")
        self.assertContains(ti_resp, "Download PDF")

        # Also verify direct 'submit_four_sheets' button on teacher_input works end-to-end
        direct_resp = client.post(
            reverse("teacher_input"),
            {
                "action": "submit_four_sheets",
                "allocations_file": SimpleUploadedFile("01_allocations.xlsx", b1.getvalue()),
                "constraints_file": SimpleUploadedFile("02_constraints.xlsx", b2.getvalue()),
                "teachers_file": SimpleUploadedFile("03_teachers_availability.xlsx", b3.getvalue()),
                "rooms_file": SimpleUploadedFile("04_rooms.xlsx", b4.getvalue()),
            },
            follow=True,
        )
        self.assertEqual(direct_resp.status_code, 200)
        self.assertContains(direct_resp, "0 clashes")

    def test_room_capacity_and_inactive_room_and_unpaired_lab_constraints(self):
        seed_all(reset=True, include_mappings=False)
        csd = Branch.objects.get(name="CSD")
        s_th = Subject.objects.get(branch=csd, semester_id=3, code="29252102")
        t1 = Teacher.objects.get(teacher_code="T01")
        tiny_room = Room.objects.create(room_name="TINY-20", room_type="THEORY", capacity=20, is_active=True)

        # Pin THEORY (section_size=60) to TINY-20 (capacity 20) -> must reject in pre-check
        BranchSemesterAssignment.objects.create(
            branch="CSD", semester=3, subject=s_th, teacher=t1, room=tiny_room, weekly_hours=3
        )
        from accounts.sync import sync_branch_semester_to_sections
        sync_branch_semester_to_sections(branch="CSD", semester=3)

        cap_res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=6.0)
        self.assertFalse(cap_res.success)
        self.assertTrue(any("capacity" in d.lower() for d in cap_res.diagnostics))

        # Inactive pinned room -> must reject in pre-check
        tiny_room.capacity = 80
        tiny_room.is_active = False
        tiny_room.save()
        inact_res = solve_global_timetable(branch="CSD", semester=3, section="A", time_limit_seconds=6.0)
        self.assertFalse(inact_res.success)
        self.assertTrue(any("inactive" in d.lower() for d in inact_res.diagnostics))

    def test_eight_batch_alternating_lab_rotation_and_leftover_assignment(self):
        seed_all(reset=True, include_mappings=False)
        from accounts.batch_rotation import apply_and_solve_batch_rotation

        # Assign CSE Sem 1 (has 3 LAB subjects + Theory + NEC) and rotate across 8 batches (B1..B4 & B5..B8)
        cse = Branch.objects.get(name="CSE")
        ts = list(Teacher.objects.filter(department="CSE").order_by("teacher_code"))
        for idx, subj in enumerate(Subject.objects.filter(branch=cse, semester_id=1).exclude(is_nec=True)):
            BranchSemesterAssignment.objects.create(
                branch="CSE",
                semester=1,
                subject=subj,
                teacher=ts[idx % len(ts)],
                weekly_hours=subj.weekly_lectures,
            )
        # Add NEC (activity-based)
        nec_subj = Subject.objects.get(branch=cse, semester_id=1, is_nec=True)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=1, subject=nec_subj, teacher=None, weekly_hours=1)

        res = apply_and_solve_batch_rotation(branch="CSE", semester=1, batches_per_section=4)
        self.assertTrue(res.success, msg=f"{res.message} | {res.diagnostics}")
        self.assertEqual(res.audit["total_clashes"], 0)
        # 4 batches vs 3 labs -> explicit leftover assignment must be reported (0 dropped batches)
        self.assertTrue(res.leftover_notes, msg="Expected explicit leftover assignment notes for 4 batches vs 3 labs.")

        # Verify all 8 batches (B1-B4 in Sec A, B5-B8 in Sec B) have scheduled slots and rotated all 3 labs
        lab_ids = set(Subject.objects.filter(branch=cse, semester_id=1, type="LAB").values_list("id", flat=True))
        for sec, expected_batches in (("A", ["B1", "B2", "B3", "B4"]), ("B", ["B5", "B6", "B7", "B8"])):
            for b in expected_batches:
                b_subjs = set(
                    ScheduleSlot.objects.filter(
                        requirement__branch="CSE", requirement__semester=1, requirement__section=sec, requirement__batch=b
                    ).values_list("requirement__subject_id", flat=True)
                )
                self.assertTrue(lab_ids.issubset(b_subjs), msg=f"Batch {b} missed labs: {lab_ids - b_subjs}")

        # Verify compact cell format in timetable_view shows batch ID + subject + initials + room
        client = Client()
        client.get(reverse("select_role", args=["student"]))
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "1", "section": "A"})
        resp = client.get(reverse("timetable_view"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "B1,")
        self.assertContains(resp, "B4,")

    def test_batch_rotation_flags_room_faculty_and_batch_clashes(self):
        seed_all(reset=True, include_mappings=False)
        from accounts.batch_rotation import validate_batch_rotation_schedule

        cse = Branch.objects.get(name="CSE")
        lab1 = Subject.objects.get(branch=cse, semester_id=1, code="15261106")
        lab2 = Subject.objects.get(branch=cse, semester_id=1, code="15261107")
        t1 = Teacher.objects.get(teacher_code="T12")
        rm1 = Room.objects.get(room_name="PL1-LAB")
        rm2 = Room.objects.get(room_name="PL2-LAB")

        # Create deliberate room clash (B1 & B2 both in PL1-LAB), faculty clash (t1 in both), and missing B3/B4
        e1 = TimetableEntry.objects.create(branch="CSE", semester=1, section="A", subject=lab1, teacher=t1, room=rm1, batch="B1", weekly_hours=2)
        e2 = TimetableEntry.objects.create(branch="CSE", semester=1, section="A", subject=lab2, teacher=t1, room=rm1, batch="B2", weekly_hours=2)
        # Also create batch clash for B1 in two rooms at once
        e1_dup = TimetableEntry.objects.create(branch="CSE", semester=1, section="A", subject=lab2, teacher=t1, room=rm2, batch="B1", weekly_hours=2)

        ScheduleSlot.objects.create(requirement=e1, assigned_room=rm1, day="Monday", time_slot=TEACHING_SLOTS[3])
        ScheduleSlot.objects.create(requirement=e2, assigned_room=rm1, day="Monday", time_slot=TEACHING_SLOTS[3])
        ScheduleSlot.objects.create(requirement=e1_dup, assigned_room=rm2, day="Monday", time_slot=TEACHING_SLOTS[3])

        audit = audit_schedule()
        self.assertFalse(audit["is_valid"])
        self.assertTrue(audit["room_clashes"])
        self.assertTrue(audit["teacher_clashes"])
        self.assertTrue(any("B1" in c for c in audit["section_clashes"]))

        rot_errs = validate_batch_rotation_schedule(
            branch="CSE", semester=1, expected_batches_by_sec={"A": ["B1", "B2", "B3", "B4"]}, expected_lab_subject_ids={lab1.id, lab2.id}
        )
        joined = "\n".join(rot_errs)
        self.assertIn("Batch Rotation Room Clash", joined)
        self.assertIn("Batch Rotation Faculty Clash", joined)
        self.assertIn("Unplaced batch(es)", joined)

    def test_batch_rotation_endpoint_on_teacher_input(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        ts = list(Teacher.objects.filter(department="CSE").order_by("teacher_code"))
        for idx, subj in enumerate(Subject.objects.filter(branch=cse, semester_id=1, type="LAB")):
            BranchSemesterAssignment.objects.create(branch="CSE", semester=1, subject=subj, teacher=ts[idx], weekly_hours=2)

        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "1"})

        resp = client.post(
            reverse("teacher_input"),
            {"action": "generate_batch_rotation", "batches_per_section": "4"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "8 batches")
        self.assertContains(resp, "0 clashes")
        self.assertContains(resp, "Active Rotation Schedule")

    def test_branch_room_ui_filtering_and_year3_no_room_input(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))

        # CSE Year 1 shows ONLY CSE rooms/labs
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "1"})
        resp_cse_1 = client.get(reverse("teacher_input"))
        self.assertEqual(resp_cse_1.status_code, 200)
        self.assertFalse(resp_cse_1.context["is_third_year"])
        cse_room_names = {r.room_name for r in resp_cse_1.context["rooms"]}
        self.assertEqual(
            cse_room_names,
            {"113A", "113B", "SH1", "105", "119", "PL3-LAB", "PL4-LAB", "CC-LAB"},
        )
        for csd_room in ("SH8", "004", "LT2", "PL1-LAB", "PL2-LAB", "PL5-LAB"):
            self.assertNotIn(csd_room, cse_room_names)

        # CSD Year 2 shows ONLY CSD rooms/labs
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSD", "semester": "3"})
        resp_csd_3 = client.get(reverse("teacher_input"))
        self.assertEqual(resp_csd_3.status_code, 200)
        self.assertFalse(resp_csd_3.context["is_third_year"])
        csd_room_names = {r.room_name for r in resp_csd_3.context["rooms"]}
        self.assertEqual(
            csd_room_names,
            {"SH8", "004", "LT2", "PL1-LAB", "PL2-LAB", "PL5-LAB"},
        )

        # Year 3 (Sem 5) hides room dropdowns and clears manual room assignments
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "5"})
        resp_cse_5 = client.get(reverse("teacher_input"))
        self.assertEqual(resp_cse_5.status_code, 200)
        self.assertTrue(resp_cse_5.context["is_third_year"])
        self.assertContains(resp_cse_5, "Auto-Assigned (No Room Input Needed)")
        self.assertNotContains(resp_cse_5, 'name="room_id"')

        cse = Branch.objects.get(name="CSE")
        subj5 = Subject.objects.filter(branch=cse, semester_id=5, type="THEORY").first()
        t5 = Teacher.objects.filter(department="CSE").first()
        room_105 = Room.objects.get(room_name="105")
        resp_save = client.post(
            reverse("teacher_input"),
            {
                "action": "add",
                "subject": str(subj5.id),
                "teacher_id": str(t5.id),
                "duration": "3",
                "room_id": str(room_105.id),
                "room_sec_b_id": str(room_105.id),
            },
            follow=True,
        )
        self.assertEqual(resp_save.status_code, 200)
        saved_bsa = BranchSemesterAssignment.objects.get(branch="CSE", semester=5, subject=subj5)
        self.assertIsNone(saved_bsa.room)
        self.assertIsNone(saved_bsa.room_sec_b)

    def test_year3_auto_borrows_freed_year1_year2_rooms_and_never_shares_branches(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        csd = Branch.objects.get(name="CSD")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))
        csd_teachers = list(Teacher.objects.filter(department="CSD").order_by("id"))

        # CSE Year 1 uses 113A/113B, Year 2 uses SH1/105, leaving 119 free + freeing 113A/113B/SH1/105 during labs.
        r113a = Room.objects.get(room_name="113A")
        r113b = Room.objects.get(room_name="113B")
        rsh1 = Room.objects.get(room_name="SH1")
        r105 = Room.objects.get(room_name="105")
        pl3 = Room.objects.get(room_name="PL3-LAB")
        pl4 = Room.objects.get(room_name="PL4-LAB")
        ccl = Room.objects.get(room_name="CC-LAB")

        cse_1_th = list(Subject.objects.filter(branch=cse, semester_id=1, type="THEORY")[:2])
        cse_1_lab = list(Subject.objects.filter(branch=cse, semester_id=1, type="LAB")[:2])
        for idx, s in enumerate(cse_1_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=1, subject=s, teacher=cse_teachers[idx],
                weekly_hours=3, room=r113a, room_sec_b=r113b,
            )
        for idx, s in enumerate(cse_1_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=1, subject=s, teacher=cse_teachers[2 + idx],
                weekly_hours=2, room=pl3 if idx == 0 else pl4, room_sec_b=ccl,
            )

        cse_2_th = list(Subject.objects.filter(branch=cse, semester_id=3, type="THEORY")[:2])
        cse_2_lab = list(Subject.objects.filter(branch=cse, semester_id=3, type="LAB")[:2])
        for idx, s in enumerate(cse_2_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=3, subject=s, teacher=cse_teachers[4 + idx],
                weekly_hours=3, room=rsh1, room_sec_b=r105,
            )
        for idx, s in enumerate(cse_2_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=3, subject=s, teacher=cse_teachers[6 + idx],
                weekly_hours=2, room=pl4 if idx == 0 else ccl, room_sec_b=pl3,
            )

        # Year 3 (Sem 5) with NO room inputs (room=None, room_sec_b=None)
        cse_3_th = list(Subject.objects.filter(branch=cse, semester_id=5, type="THEORY")[:3])
        for idx, s in enumerate(cse_3_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=5, subject=s, teacher=cse_teachers[8 + idx],
                weekly_hours=3, room=None, room_sec_b=None,
            )

        # Also schedule CSD Sem 1 concurrently to verify strict branch isolation
        rsh8 = Room.objects.get(room_name="SH8")
        r004 = Room.objects.get(room_name="004")
        csd_1_th = list(Subject.objects.filter(branch=csd, semester_id=1, type="THEORY")[:2])
        for idx, s in enumerate(csd_1_th):
            BranchSemesterAssignment.objects.create(
                branch="CSD", semester=1, subject=s, teacher=csd_teachers[idx],
                weekly_hours=3, room=rsh8, room_sec_b=r004,
            )

        sync_branch_semester_to_sections()
        res = solve_global_timetable(time_limit_seconds=15.0)
        self.assertTrue(res.success, f"Solve failed: {res.message} | {res.diagnostics}")
        audit = audit_schedule()
        self.assertEqual(audit["total_clashes"], 0, f"Audit failed: {audit}")

        # Verify Year 3 CSE slots only use CSE classrooms and never touch CSD rooms
        yr3_slots = ScheduleSlot.objects.filter(requirement__branch="CSE", requirement__semester=5)
        self.assertEqual(yr3_slots.count(), 18)  # 3 theory subjects * 3 hrs * 2 sections
        yr3_rooms = {s.assigned_room.room_name for s in yr3_slots if s.assigned_room}
        self.assertTrue(yr3_rooms.issubset({"113A", "113B", "SH1", "105", "119"}))
        for csd_r in ("SH8", "004", "LT2", "PL1-LAB", "PL2-LAB", "PL5-LAB"):
            self.assertNotIn(csd_r, yr3_rooms)

        # Verify CSD slots only use CSD classrooms
        csd_rooms = {
            s.assigned_room.room_name
            for s in ScheduleSlot.objects.filter(requirement__branch="CSD")
            if s.assigned_room
        }
        self.assertTrue(csd_rooms.issubset({"SH8", "004", "LT2", "PL1-LAB", "PL2-LAB", "PL5-LAB"}))

    def test_admin_panel_branch_and_room_branch_crud(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)

        # Add a new Branch
        btech = Program.objects.get(name="B.Tech")
        resp_b = client.post(
            reverse("admin_branch_save"),
            {"branch_name": "IT", "full_name": "Information Technology", "program_id": str(btech.id)},
            follow=True,
        )
        self.assertEqual(resp_b.status_code, 200)
        it_branch = Branch.objects.get(name="IT")
        self.assertEqual(it_branch.full_name, "Information Technology")

        # Add a Room assigned to branch IT
        resp_r = client.post(
            reverse("admin_room_save"),
            {
                "room_name": "IT-201",
                "branch": "IT",
                "room_type": "THEORY",
                "capacity": "65",
                "can_host_theory": "on",
                "is_active": "on",
            },
            follow=True,
        )
        self.assertEqual(resp_r.status_code, 200)
        it_room = Room.objects.get(room_name="IT-201")
        self.assertEqual(it_room.branch, "IT")

        # Reassign Room branch to CSE
        resp_r_edit = client.post(
            reverse("admin_room_save"),
            {
                "room_id": str(it_room.id),
                "room_name": "IT-201",
                "branch": "CSE",
                "room_type": "THEORY",
                "capacity": "70",
                "can_host_theory": "on",
                "is_active": "on",
            },
            follow=True,
        )
        self.assertEqual(resp_r_edit.status_code, 200)
        it_room.refresh_from_db()
        self.assertEqual(it_room.branch, "CSE")

        # Delete Room and Branch cleanly
        client.post(reverse("admin_room_delete", args=[it_room.id]), follow=True)
        self.assertFalse(Room.objects.filter(id=it_room.id).exists())
        client.post(reverse("admin_branch_delete", args=[it_branch.id]), follow=True)
        self.assertFalse(Branch.objects.filter(id=it_branch.id).exists())

    def test_even_semesters_seed_and_second_lab_teacher_scope(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")

        # Verify exact even-semester subject sets from uploaded master sheets
        sem2_codes = set(Subject.objects.filter(branch=cse, semester_id=2).values_list("code", flat=True))
        self.assertEqual(
            sem2_codes,
            {
                "15261201", "15261202", "15261203", "15261204", "15261205",
                "15261206", "15261207", "15261208", "15261209", "15261210",
                "15261211", "15261212", "CSE2-NEC",
            },
        )
        sem4_codes = set(Subject.objects.filter(branch=cse, semester_id=4).values_list("code", flat=True))
        self.assertEqual(
            sem4_codes,
            {
                "15252201", "15252202", "15252203", "15252204", "15252205",
                "15252206", "15252207", "15252208", "15252209", "15252210",
                "15252211", "15252212", "CSE4-NEC",
            },
        )
        sem6_codes = set(Subject.objects.filter(branch=cse, semester_id=6).values_list("code", flat=True))
        self.assertEqual(
            sem6_codes,
            {
                "15243201", "15243202", "15243203", "15243204", "15243205",
                "15243206", "15243208", "15243209", "15243210",
            },
        )

        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))

        # Option must be available ONLY on CSE Sem 2, 3, 4, 6
        for sem in (2, 3, 4, 6):
            client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": str(sem)})
            resp = client.get(reverse("teacher_input"))
            self.assertEqual(resp.status_code, 200)
            self.assertTrue(resp.context["allow_second_lab_teacher"])
            self.assertContains(resp, 'name="second_teacher_id"')

        # Other semesters/branches keep original UI without second_teacher_id
        for br, sem in (("CSE", 1), ("CSE", 5), ("CSE", 7), ("CSD", 3)):
            client.post(reverse("program_select"), {"program": "B.Tech", "branch": br, "semester": str(sem)})
            resp = client.get(reverse("teacher_input"))
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.context["allow_second_lab_teacher"])
            self.assertNotContains(resp, 'name="second_teacher_id"')

    def test_single_teacher_and_two_teacher_lab_assignment_sync_solve_and_display(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))
        t1, t2, t3, t4, t5 = cse_teachers[:5]

        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        client.get(reverse("select_role", args=["teacher"]))

        # Verify CSE Sem 3 supports 2-teacher lab while preserving 1-teacher default
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "3"})
        sem3_lab1 = Subject.objects.get(branch=cse, semester_id=3, code="15252106")
        sem3_lab2 = Subject.objects.get(branch=cse, semester_id=3, code="15252107")
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": str(sem3_lab1.id), "teacher_id": str(t1.id), "duration": "2"},
        )
        client.post(
            reverse("teacher_input"),
            {
                "action": "add",
                "subject": str(sem3_lab2.id),
                "teacher_id": str(t2.id),
                "second_teacher_id": str(t3.id),
                "duration": "2",
            },
        )
        bsa3_single = BranchSemesterAssignment.objects.get(branch="CSE", semester=3, subject=sem3_lab1)
        bsa3_double = BranchSemesterAssignment.objects.get(branch="CSE", semester=3, subject=sem3_lab2)
        self.assertIsNone(bsa3_single.second_teacher)
        self.assertEqual(bsa3_double.second_teacher_id, t3.id)
        for sec in ("A", "B"):
            e_s = TimetableEntry.objects.get(branch="CSE", semester=3, section=sec, subject=sem3_lab1)
            e_d = TimetableEntry.objects.get(branch="CSE", semester=3, section=sec, subject=sem3_lab2)
            self.assertIsNone(e_s.second_teacher)
            self.assertEqual(e_d.teacher_id, t2.id)
            self.assertEqual(e_d.second_teacher_id, t3.id)

        # Now build & solve full even-semester CSE Sem 2 timetable with:
        # - 15261206 (CGM Lab): TWO teachers (t1 + t2) applied to both Sec A & B
        # - 15261207 (OOP Lab): ONE teacher default (t3)
        # - 15261208 (BEEE Lab): ONE teacher default (t4)
        # - Theory taught by t2 & t5 so solver must prevent t2 double-booking while co-teaching CGM Lab!
        client.post(reverse("program_select"), {"program": "B.Tech", "branch": "CSE", "semester": "2"})
        l_cgm = Subject.objects.get(branch=cse, semester_id=2, code="15261206")
        l_oop = Subject.objects.get(branch=cse, semester_id=2, code="15261207")
        l_bee = Subject.objects.get(branch=cse, semester_id=2, code="15261208")
        th_cso = Subject.objects.get(branch=cse, semester_id=2, code="15261201")
        th_oop = Subject.objects.get(branch=cse, semester_id=2, code="15261202")

        client.post(
            reverse("teacher_input"),
            {
                "action": "add",
                "subject": str(l_cgm.id),
                "teacher_id": str(t1.id),
                "second_teacher_id": str(t2.id),
                "duration": "2",
            },
        )
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": str(l_oop.id), "teacher_id": str(t3.id), "duration": "2"},
        )
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": str(l_bee.id), "teacher_id": str(t4.id), "duration": "2"},
        )
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": str(th_cso.id), "teacher_id": str(t2.id), "duration": "3"},
        )
        client.post(
            reverse("teacher_input"),
            {"action": "add", "subject": str(th_oop.id), "teacher_id": str(t5.id), "duration": "3"},
        )

        # Coordinator UI clearly shows 1-Teacher vs 2-Teacher lab indicator
        ti_resp = client.get(reverse("teacher_input"))
        self.assertContains(ti_resp, "2 Teachers (Both Sec A &amp; B)")
        self.assertContains(ti_resp, "1 Teacher (Default)")

        # Solve and verify zero clashes (including zero double-booking of second_teacher t2)
        res = solve_global_timetable(branch="CSE", semester=2, section="A", time_limit_seconds=12.0)
        self.assertTrue(res.success, msg=f"CSE Sem 2 solve failed: {res.message} | {res.diagnostics}")
        audit = audit_schedule(raise_on_error=True)
        self.assertEqual(audit["total_clashes"], 0)

        # Verify both teachers appear on BOTH Section A and Section B timetable displays
        for sec in ("A", "B"):
            tt_resp = client.get(reverse("timetable_view") + f"?branch=CSE&semester=2&section={sec}")
            self.assertEqual(tt_resp.status_code, 200)
            self.assertContains(tt_resp, f"{t1.name} + {t2.name}")
            self.assertContains(tt_resp, t3.name)

        # Verify audit_schedule catches a double-booked second_teacher
        cgm_a_slot = ScheduleSlot.objects.filter(
            requirement__branch="CSE", requirement__semester=2, requirement__section="A", requirement__subject=l_cgm
        ).first()
        cso_a_entry = TimetableEntry.objects.get(
            branch="CSE", semester=2, section="A", subject=th_cso
        )
        extra_room = Room.objects.get(room_name="119")
        ScheduleSlot.objects.create(
            requirement=cso_a_entry,
            assigned_room=extra_room,
            day=cgm_a_slot.day,
            time_slot=cgm_a_slot.time_slot,
            is_published=True,
        )
        bad_audit = audit_schedule()
        self.assertFalse(bad_audit["is_valid"])
        self.assertTrue(
            any(t2.name in msg for msg in bad_audit["teacher_clashes"]),
            msg=f"Expected second_teacher clash for {t2.name}, got: {bad_audit['teacher_clashes']}",
        )

    def test_both_room_type_and_joint_reoptimization_best_fit_fallback(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))

        # Mark SH1 as BOTH (can host Theory & Lab) just like coordinator's live setup
        sh1 = Room.objects.get(room_name="SH1")
        sh1.room_type = "BOTH"
        sh1.can_host_theory = True
        sh1.can_host_lab = True
        sh1.save()

        r113a = Room.objects.get(room_name="113A")
        r113b = Room.objects.get(room_name="113B")
        r119 = Room.objects.get(room_name="119")

        # Sem 2: 3 theory + 2 labs (pinned 113A / 113B)
        s2_th = list(Subject.objects.filter(branch=cse, semester_id=2, type="THEORY")[:3])
        s2_lab = list(Subject.objects.filter(branch=cse, semester_id=2, type="LAB")[:2])
        for idx, subj in enumerate(s2_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=2, subject=subj, teacher=cse_teachers[idx],
                weekly_hours=3, room=r113a, room_sec_b=r113b,
            )
        for idx, subj in enumerate(s2_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=2, subject=subj, teacher=cse_teachers[3 + idx],
                second_teacher=cse_teachers[5 + idx], weekly_hours=2,
            )

        # Sem 4: 3 theory (distinct teachers from Sem 2 so only pinned room conflicts) + 2 labs (pinned SH1 / 119)
        s4_th = list(Subject.objects.filter(branch=cse, semester_id=4, type="THEORY")[:3])
        s4_lab = list(Subject.objects.filter(branch=cse, semester_id=4, type="LAB")[:2])
        for idx, subj in enumerate(s4_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=subj, teacher=cse_teachers[11 + idx],
                weekly_hours=3, room=sh1, room_sec_b=r119,
            )
        for idx, subj in enumerate(s4_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=subj, teacher=cse_teachers[7 + idx],
                second_teacher=cse_teachers[9 + idx], weekly_hours=2,
            )

        # Sem 6: 3 theory + 2 two-teacher labs (auto-rooms)
        s6_th = list(Subject.objects.filter(branch=cse, semester_id=6, type="THEORY")[:3])
        s6_lab = list(Subject.objects.filter(branch=cse, semester_id=6, type="LAB")[:2])
        for idx, subj in enumerate(s6_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=subj, teacher=cse_teachers[10 + idx],
                weekly_hours=3,
            )
        for idx, subj in enumerate(s6_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=subj, teacher=cse_teachers[idx],
                second_teacher=cse_teachers[13 + (idx % 2)], weekly_hours=2,
            )

        sync_branch_semester_to_sections()

        # Solve Sem 2, then Sem 4, then Sem 6 cleanly with BOTH-room accounting
        self.assertTrue(solve_with_smart_fallback(branch="CSE", semester=2, section="A").success)
        self.assertTrue(solve_with_smart_fallback(branch="CSE", semester=4, section="A").success)
        res6 = solve_with_smart_fallback(branch="CSE", semester=6, section="A")
        self.assertTrue(res6.success, msg=f"Sem 6 failed: {res6.message} | {res6.diagnostics}")
        audit_schedule(raise_on_error=True)

        # Now force pinned room collision across Sem 2, Sem 4, Sem 6 (all pinned to 113A for both Sec A & B -> 54h > 35h!)
        # Pass 1 & Pass 2 fail on pinned 113A saturation -> Pass 3 best-fit rooms succeeds with 0 clashes & preserves 2-teacher labs!
        BranchSemesterAssignment.objects.filter(branch="CSE", semester__in=(2, 4, 6), subject__type="THEORY").update(
            room=r113a, room_sec_b=r113a
        )
        sync_branch_semester_to_sections()
        ScheduleSlot.objects.all().delete()
        pv = PolicyVersion.objects.first().code if PolicyVersion.objects.exists() else "2026-ODD"
        SchedulingRule.objects.create(
            policy_version=pv, rule_code="TEST-PIN", branch="CSE", semester=2, section="A",
            subject_code=s2_th[0].code, rule_type="PIN_DAY_AND_TIME", allowed_days=["Monday", "Wednesday", "Friday"], time_range="10:00-11:00", strength="HARD",
        )
        SchedulingRule.objects.create(
            policy_version=pv, rule_code="TEST-PIN2", branch="CSE", semester=4, section="A",
            subject_code=s4_th[0].code, rule_type="PIN_DAY_AND_TIME", allowed_days=["Monday", "Wednesday", "Friday"], time_range="10:00-11:00", strength="HARD",
        )

        # Solve Sem 2 first (pins 113A on Mon/Wed/Fri 10-11), then Sem 4 -> Pass 3 best-fit succeeds with 0 clashes & preserves 2-teacher labs
        self.assertTrue(solve_with_smart_fallback(branch="CSE", semester=2, section="A").success)
        res_bf = solve_with_smart_fallback(branch="CSE", semester=4, section="A")
        self.assertTrue(res_bf.success, msg=f"Best-fit fallback failed: {res_bf.message} | {res_bf.diagnostics}")
        self.assertIn("Auto-selected best-fit same-branch rooms", res_bf.message)
        audit_schedule(raise_on_error=True)
        # Verify 2-teacher labs stayed intact
        for subj in s2_lab + s4_lab + s6_lab:
            for sec in ("A", "B"):
                e = TimetableEntry.objects.get(branch="CSE", semester=subj.semester_id, section=sec, subject=subj)
                self.assertIsNotNone(e.second_teacher)

    def test_teacher_editable_nec_day_time_rule_and_existing_defaults(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))

        # CSE Sem 4 Theory + 2 Labs + NEC (default Year 2 auto = Tuesday 5-6 PM)
        s4_th = list(Subject.objects.filter(branch=cse, semester_id=4, type="THEORY")[:3])
        s4_lab = list(Subject.objects.filter(branch=cse, semester_id=4, type="LAB")[:2])
        s4_nec = Subject.objects.get(branch=cse, semester_id=4, code="CSE4-NEC")
        for idx, subj in enumerate(s4_th):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=subj, teacher=cse_teachers[idx], weekly_hours=3
            )
        for idx, subj in enumerate(s4_lab):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=subj, teacher=cse_teachers[3 + idx], weekly_hours=2
            )
        BranchSemesterAssignment.objects.create(
            branch="CSE", semester=4, subject=s4_nec, teacher=None, weekly_hours=1
        )
        sync_branch_semester_to_sections()

        # 1) Without rule: keeps existing Year 2 default (Tuesday 05:00 PM - 06:00 PM)
        res_auto = solve_with_smart_fallback(branch="CSE", semester=4, section="A")
        self.assertTrue(res_auto.success, msg=f"Auto Sem 4 failed: {res_auto.message} | {res_auto.diagnostics}")
        nec_auto = ScheduleSlot.objects.filter(
            requirement__branch="CSE", requirement__semester=4, requirement__subject=s4_nec
        )
        self.assertEqual(nec_auto.count(), 2)
        self.assertTrue(all(s.day == "Tuesday" and s.time_slot == "05:00 PM – 06:00 PM" for s in nec_auto))

        # 2) Teacher edits Sem 4 NEC to Thursday, 5:00 to 6:00 using existing Policy Rule workflow
        pv = PolicyVersion.objects.first().code if PolicyVersion.objects.exists() else "2026-ODD"
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code="NEC-MOVE-4",
            rule_type="PIN_DAY_AND_TIME",
            branch="CSE",
            semester=4,
            section="ALL",
            subject_code="NEC",  # Also verify short_code matching!
            allowed_days=["Thursday"],
            time_range="5:00 to 6:00",
            strength="HARD",
            is_active=True,
        )
        res_moved = solve_with_smart_fallback(branch="CSE", semester=4, section="A")
        self.assertTrue(res_moved.success, msg=f"Moved NEC Sem 4 failed: {res_moved.message} | {res_moved.diagnostics}")
        audit_schedule(raise_on_error=True)

        nec_moved = ScheduleSlot.objects.filter(
            requirement__branch="CSE", requirement__semester=4, requirement__subject=s4_nec
        )
        self.assertEqual(nec_moved.count(), 2)
        self.assertTrue(all(s.day == "Thursday" and s.time_slot == "05:00 PM – 06:00 PM" for s in nec_moved))
        # Non-NEC classes must not overlap Thursday 5-6 PM
        self.assertEqual(
            ScheduleSlot.objects.filter(
                requirement__branch="CSE",
                requirement__semester=4,
                day="Thursday",
                time_slot="05:00 PM – 06:00 PM",
            ).exclude(requirement__subject=s4_nec).count(),
            0,
        )

    def test_strict_room_types_for_theory_lab_semprof_and_project_workshop(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))

        # Even if SH1 is configured as BOTH, LABs must go ONLY in dedicated LAB rooms,
        # THEORY only in THEORY rooms, and PROJECT_WORKSHOP in THEORY rooms (like SH1)!
        sh1 = Room.objects.get(room_name="SH1")
        sh1.room_type = "BOTH"
        sh1.can_host_theory = True
        sh1.can_host_lab = True
        sh1.save()

        # Make Sem 6 Sem Prof a LAB (2h) AND keep Capstone as PROJECT_WORKSHOP (2h)
        semprof6 = Subject.objects.get(branch=cse, semester_id=6, code="15243206")
        semprof6.type = "LAB"
        semprof6.weekly_lectures = 2
        semprof6.session_duration = 2
        semprof6.save()

        capstone6 = Subject.objects.get(branch=cse, semester_id=6, code="15243209")
        capstone6.type = "PROJECT_WORKSHOP"
        capstone6.weekly_lectures = 2
        capstone6.session_duration = 2
        capstone6.save()

        th_subjs = list(Subject.objects.filter(branch=cse, semester_id=6, type="THEORY")[:3])
        reg_labs = list(Subject.objects.filter(branch=cse, semester_id=6, type="LAB").exclude(pk=semprof6.pk)[:2])
        lab_subjs = reg_labs + [semprof6]
        for idx, subj in enumerate(th_subjs):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=subj, teacher=cse_teachers[idx], weekly_hours=3
            )
        for idx, subj in enumerate(lab_subjs):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=subj, teacher=cse_teachers[3 + idx],
                second_teacher=cse_teachers[6 + idx], weekly_hours=2,
            )
        BranchSemesterAssignment.objects.create(
            branch="CSE", semester=6, subject=capstone6, teacher=cse_teachers[10], room=sh1, room_sec_b=sh1, weekly_hours=2
        )
        sync_branch_semester_to_sections(branch="CSE", semester=6)

        res = solve_with_smart_fallback(branch="CSE", semester=6, section="A")
        self.assertTrue(res.success, msg=f"Solve failed: {res.message} | {res.diagnostics}")
        audit_schedule(raise_on_error=True)

        # THEORY -> only can_host_theory rooms (never LAB)
        for sl in ScheduleSlot.objects.filter(requirement__branch="CSE", requirement__semester=6, requirement__subject__type="THEORY").select_related("assigned_room"):
            self.assertTrue(sl.assigned_room.can_host_theory)
            self.assertNotEqual(sl.assigned_room.room_type, "LAB")

        # Sem Prof (even when typed LAB) -> ALWAYS in a Theory room (never dedicated LAB) for BOTH sections A & B!
        semprof_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSE", requirement__semester=6, requirement__subject=semprof6
        ).select_related("assigned_room", "requirement")
        self.assertEqual(semprof_slots.count(), 4)  # 2h Sec A + 2h Sec B
        self.assertEqual({sl.requirement.section for sl in semprof_slots}, {"A", "B"})
        for sl in semprof_slots:
            self.assertTrue(sl.assigned_room.can_host_theory)
            self.assertNotEqual(sl.assigned_room.room_type, "LAB")

        # Regular LABs -> ONLY dedicated LAB rooms (PL3-LAB, PL4-LAB, CC-LAB), NEVER SH1!
        for sl in ScheduleSlot.objects.filter(requirement__branch="CSE", requirement__semester=6, requirement__subject__type="LAB").exclude(requirement__subject=semprof6).select_related("assigned_room"):
            self.assertEqual(sl.assigned_room.room_type, "LAB")
            self.assertNotEqual(sl.assigned_room.room_name, "SH1")

        # PROJECT_WORKSHOP (Capstone) -> placed in Theory room SH1 cleanly
        for sl in ScheduleSlot.objects.filter(requirement__branch="CSE", requirement__semester=6, requirement__subject=capstone6).select_related("assigned_room"):
            self.assertTrue(sl.assigned_room.can_host_theory)

    def test_admin_panel_one_week_teacher_workload_comparison(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_teachers = list(Teacher.objects.filter(department="CSE").order_by("id"))
        t1, t2, t3 = cse_teachers[:3]

        l1, l2 = list(Subject.objects.filter(branch=cse, semester_id=2, type="LAB")[:2])
        th1 = Subject.objects.filter(branch=cse, semester_id=2, type="THEORY").first()
        BranchSemesterAssignment.objects.create(
            branch="CSE", semester=2, subject=l1, teacher=t1, second_teacher=t2, weekly_hours=2
        )
        BranchSemesterAssignment.objects.create(
            branch="CSE", semester=2, subject=l2, teacher=t3, weekly_hours=2
        )
        BranchSemesterAssignment.objects.create(
            branch="CSE", semester=2, subject=th1, teacher=t1, weekly_hours=3
        )
        sync_branch_semester_to_sections(branch="CSE", semester=2)
        res = solve_with_smart_fallback(branch="CSE", semester=2, section="A")
        self.assertTrue(res.success)

        client = Client()
        teacher_user = User.objects.get(username="teacher")
        client.force_login(teacher_user)
        resp = client.get(reverse("admin_panel") + "?tab=audit")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "One-Week Teacher Workload Comparison")
        self.assertContains(resp, "sortWorkloadTable")

        wl_by_id = {row["teacher"].id: row for row in resp.context["teacher_workload"]}
        # t1 teaches l1 (2h*2=4h) + th1 (3h*2=6h) = 10h; t2 co-teaches l1 (2h*2=4h); t3 teaches l2 (2h*2=4h)
        self.assertEqual(wl_by_id[t1.id]["hours"], 10)
        self.assertEqual(wl_by_id[t2.id]["hours"], 4)
        self.assertEqual(wl_by_id[t3.id]["hours"], 4)
        self.assertEqual(wl_by_id[t1.id]["lab_hours"], 4)
        self.assertEqual(wl_by_id[t1.id]["theory_hours"], 6)

    def test_cse_sem2_sem4_sem6_concurrent_solve_with_sh1_and_five_labs(self):
        """
        Reproduces concurrent CSE Sem 2 + Sem 4 + Sem 6 with SH1 set to BOTH and legacy pin on Sem 2 Sem Prof:
        Sem 6 (5 two-teacher LABs + 4 THEORY) must solve jointly with 0 clashes.
        """
        seed_all(reset=True, include_mappings=False)
        sh1 = Room.objects.get(room_name="SH1")
        sh1.room_type = "BOTH"
        sh1.save()

        cse = Branch.objects.get(name="CSE")
        cse_t = list(Teacher.objects.filter(department="CSE").order_by("id"))

        # Sem 2 (5 labs incl. SH1-pinned Sem Prof + 5 theories + NEC)
        s2_labs = list(Subject.objects.filter(branch=cse, semester_id=2, type="LAB")[:5])
        for i, lb in enumerate(s2_labs):
            BranchSemesterAssignment.objects.create(
                branch="CSE",
                semester=2,
                subject=lb,
                teacher=cse_t[i % 10],
                second_teacher=cse_t[(i + 3) % 10],
                room=sh1 if i == 3 else None,
                weekly_hours=2,
            )
        for i, th in enumerate(list(Subject.objects.filter(branch=cse, semester_id=2, type="THEORY")[:5])):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=2, subject=th, teacher=cse_t[(i + 5) % 12], weekly_hours=3
            )
        s2_nec = Subject.objects.get(branch=cse, semester_id=2, code="CSE2-NEC")
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=s2_nec, teacher=None, weekly_hours=1)
        sync_branch_semester_to_sections(branch="CSE", semester=2)
        r2 = solve_with_smart_fallback(branch="CSE", semester=2, section="A")
        self.assertTrue(r2.success, msg=f"Sem 2 failed: {r2.message} | {r2.diagnostics}")

        # Sem 4 (4 labs + 1 Sem Prof project + 5 theories + NEC)
        s4_labs = list(Subject.objects.filter(branch=cse, semester_id=4, type="LAB")[:4])
        for i, lb in enumerate(s4_labs):
            BranchSemesterAssignment.objects.create(
                branch="CSE",
                semester=4,
                subject=lb,
                teacher=cse_t[(i + 1) % 12],
                second_teacher=cse_t[(i + 4) % 12],
                weekly_hours=2,
            )
        s4_sp = Subject.objects.filter(branch=cse, semester_id=4, type="PROJECT_WORKSHOP", is_nec=False).first()
        if s4_sp:
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=s4_sp, teacher=cse_t[12], weekly_hours=2
            )
        for i, th in enumerate(list(Subject.objects.filter(branch=cse, semester_id=4, type="THEORY")[:5])):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=4, subject=th, teacher=cse_t[(i + 7) % 14], weekly_hours=3
            )
        s4_nec = Subject.objects.get(branch=cse, semester_id=4, code="CSE4-NEC")
        BranchSemesterAssignment.objects.create(branch="CSE", semester=4, subject=s4_nec, teacher=None, weekly_hours=1)
        sync_branch_semester_to_sections(branch="CSE", semester=4)
        r4 = solve_with_smart_fallback(branch="CSE", semester=4, section="A")
        self.assertTrue(r4.success, msg=f"Sem 4 failed: {r4.message} | {r4.diagnostics}")

        # Sem 6 (5 two-teacher LABs + 4 THEORY)
        s6_labs = list(Subject.objects.filter(branch=cse, semester_id=6, type="LAB")[:5])
        for i, lb in enumerate(s6_labs):
            BranchSemesterAssignment.objects.create(
                branch="CSE",
                semester=6,
                subject=lb,
                teacher=cse_t[(i + 2) % 15],
                second_teacher=cse_t[(i + 6) % 15],
                weekly_hours=2,
            )
        for i, th in enumerate(list(Subject.objects.filter(branch=cse, semester_id=6, type="THEORY")[:4])):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=th, teacher=cse_t[(i + 9) % 15], weekly_hours=3
            )
        sync_branch_semester_to_sections(branch="CSE", semester=6)
        r6 = solve_with_smart_fallback(branch="CSE", semester=6, section="A", time_limit_seconds=25.0)
        self.assertTrue(r6.success, msg=f"Sem 6 failed: {r6.message} | {r6.diagnostics}")
        audit = audit_schedule(raise_on_error=True)
        self.assertTrue(audit["is_valid"])

    def test_nec_activity_leaves_all_teachers_and_rooms_free(self):
        """
        Activity-based NEC keeps all teachers available and all classrooms free:
        even if another semester occupies all 5 CSE rooms and the same teacher at NEC's slot,
        zero clashes occur and unpinned NEC leaves assigned_room=None.
        """
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_t = list(Teacher.objects.filter(department="CSE").order_by("id"))
        s2_nec = Subject.objects.get(branch=cse, semester_id=2, code="CSE2-NEC")
        s2_th = Subject.objects.filter(branch=cse, semester_id=2, type="THEORY").first()
        s2_labs = list(Subject.objects.filter(branch=cse, semester_id=2, type="LAB")[:2])

        # Assign a teacher explicitly on NEC AND reuse that same teacher in Sem 4 pinned to Monday 5-6 PM (Year 1 NEC slot)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=s2_nec, teacher=cse_t[0], weekly_hours=1)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=s2_th, teacher=cse_t[1], weekly_hours=3)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=s2_labs[0], teacher=cse_t[2], weekly_hours=2)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=s2_labs[1], teacher=cse_t[3], weekly_hours=2)

        s4_th = Subject.objects.filter(branch=cse, semester_id=4, type="THEORY").first()
        BranchSemesterAssignment.objects.create(branch="CSE", semester=4, subject=s4_th, teacher=cse_t[0], weekly_hours=1)
        pv = PolicyVersion.objects.first().code if PolicyVersion.objects.exists() else "2026-ODD"
        SchedulingRule.objects.create(
            policy_version=pv,
            rule_code="S4-MON5",
            rule_type="PIN_DAY_AND_TIME",
            branch="CSE",
            semester=4,
            section="A",
            subject_code=s4_th.code,
            allowed_days=["Monday"],
            time_range="17:00-18:00",
            strength="HARD",
        )
        sync_branch_semester_to_sections()
        res = solve_with_smart_fallback(time_limit_seconds=15.0)
        self.assertTrue(res.success, msg=f"{res.message} | {res.diagnostics}")
        audit_schedule(raise_on_error=True)

        nec_slots = ScheduleSlot.objects.filter(requirement__subject=s2_nec)
        self.assertEqual(nec_slots.count(), 2)
        self.assertTrue(all(s.day == "Monday" and s.time_slot == "05:00 PM – 06:00 PM" for s in nec_slots))
        self.assertTrue(all(s.assigned_room is None for s in nec_slots))

    def test_ai_teacher_advisor_suggests_and_applies_two_teacher_fix_on_overloaded_input(self):
        """
        When teacher input overloads 1 teacher across all Sem 6 subjects/labs, the AI Advisor
        finds a minimal swap preserving 2-teacher labs, and applying it generates a 0-clash timetable.
        """
        from accounts.ai_advisor import analyze_and_suggest_teacher_plan

        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_t = list(Teacher.objects.filter(department="CSE").order_by("id"))
        overloaded = cse_t[0]
        second_shared = cse_t[1]

        s6_labs = list(Subject.objects.filter(branch=cse, semester_id=6, type="LAB")[:3])
        for lb in s6_labs:
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=lb, teacher=overloaded, second_teacher=second_shared, weekly_hours=2
            )
        for th in list(Subject.objects.filter(branch=cse, semester_id=6, type="THEORY")[:3]):
            BranchSemesterAssignment.objects.create(
                branch="CSE", semester=6, subject=th, teacher=overloaded, weekly_hours=3
            )
        sync_branch_semester_to_sections(branch="CSE", semester=6)

        bad_res = solve_with_smart_fallback(branch="CSE", semester=6, section="A")
        self.assertFalse(bad_res.success)

        advice = analyze_and_suggest_teacher_plan(branch="CSE", semester=6, time_limit_seconds=12.0)
        self.assertTrue(advice.can_fix, msg=f"AI advisor failed to fix: {advice.summary} | {advice.root_causes}")
        self.assertTrue(len(advice.suggestions) > 0)

        # Simulate view workflow: store advice in session, POST apply_ai_suggestions
        client = Client()
        client.force_login(User.objects.get(username="teacher"))
        sess = client.session
        sess["program"] = "B.Tech"
        sess["branch"] = "CSE"
        sess["semester"] = 6
        sess["section"] = "A"
        sess["role"] = "teacher"
        sess["ai_teacher_advice"] = advice.to_session_dict()
        sess.save()

        resp = client.post(reverse("teacher_input"), {"action": "apply_ai_suggestions"}, follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(ScheduleSlot.objects.filter(requirement__branch="CSE", requirement__semester=6).exists())
        audit_schedule(raise_on_error=True)
        # Ensure all 2-teacher labs kept 2 distinct teachers after AI swap
        for bsa in BranchSemesterAssignment.objects.filter(branch="CSE", semester=6, subject__type="LAB"):
            self.assertTrue(bsa.has_two_lab_teachers)

    def test_admin_panel_teacher_max_load_25_hours_supported(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()
        client.force_login(User.objects.get(username="teacher"))
        client.post(
            reverse("admin_panel"),
            {
                "action": "save_settings",
                "session_name": "July–December 2026",
                "max_labs_per_day": 1,
                "teacher_max_weekly_hours": 25,
                "section_size": 60,
                "lab_batch_size": 35,
                "batches_per_section": 4,
                "nec_time_slot": "05:00 PM – 06:00 PM",
                "nec_day_1": "Monday",
                "nec_day_2": "Tuesday",
                "nec_day_3": "Wednesday",
                "nec_day_4": "Thursday",
            },
        )
        cfg = ScheduleSettings.get_solo()
        self.assertEqual(cfg.teacher_max_weekly_hours, 25)

        cse = Branch.objects.get(name="CSE")
        cse_t = list(Teacher.objects.filter(department="CSE").order_by("id"))
        heavy_t = cse_t[0]
        # Assign heavy_t 24 hours across Sem 2 & Sem 4 (4 theory subjects x 2 sections x 3h = 24h)
        s2_ths = list(Subject.objects.filter(branch=cse, semester_id=2, type="THEORY")[:2])
        s4_ths = list(Subject.objects.filter(branch=cse, semester_id=4, type="THEORY")[:2])
        for th in s2_ths:
            BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=th, teacher=heavy_t, weekly_hours=3)
        for th in s4_ths:
            BranchSemesterAssignment.objects.create(branch="CSE", semester=4, subject=th, teacher=heavy_t, weekly_hours=3)
        sync_branch_semester_to_sections()
        res = solve_with_smart_fallback(time_limit_seconds=12.0)
        self.assertTrue(res.success, msg=f"24h load failed: {res.message} | {res.diagnostics}")

        resp = client.get(reverse("admin_panel") + "?tab=audit")
        self.assertContains(resp, "Max Ref: 25 hrs")
        wl_by_id = {row["teacher"].id: row for row in resp.context["teacher_workload"]}
        self.assertEqual(wl_by_id[heavy_t.id]["hours"], 24)
        self.assertEqual(wl_by_id[heavy_t.id]["status_label"], "High Load")

    def test_admin_panel_teacher_and_room_timetable_lookups(self):
        seed_all(reset=True, include_mappings=False)
        cse = Branch.objects.get(name="CSE")
        cse_t = list(Teacher.objects.filter(department="CSE").order_by("id"))
        t1, t2, t3 = cse_t[:3]
        th1 = Subject.objects.filter(branch=cse, semester_id=2, type="THEORY").first()
        l1, l2 = list(Subject.objects.filter(branch=cse, semester_id=2, type="LAB")[:2])

        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=th1, teacher=t1, weekly_hours=3)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=l1, teacher=t1, second_teacher=t2, weekly_hours=2)
        BranchSemesterAssignment.objects.create(branch="CSE", semester=2, subject=l2, teacher=t3, weekly_hours=2)
        sync_branch_semester_to_sections(branch="CSE", semester=2)
        res = solve_with_smart_fallback(branch="CSE", semester=2, section="A")
        self.assertTrue(res.success, msg=f"{res.message} | {res.diagnostics}")

        sample_slot = ScheduleSlot.objects.filter(requirement__teacher=t1, is_published=True).select_related("assigned_room").first()
        self.assertIsNotNone(sample_slot)
        sample_room = sample_slot.room_obj

        client = Client()
        client.force_login(User.objects.get(username="teacher"))
        resp = client.get(
            reverse("admin_panel"),
            {
                "tab": "schedules",
                "teacher_id": t1.id,
                "room_id": sample_room.id,
                "check_day": sample_slot.day,
                "check_slot": sample_slot.time_slot,
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Teacher Day-by-Day Timetable")
        self.assertContains(resp, "Room &amp; Lab Occupancy Timetable (Busy vs. Free)")
        self.assertContains(resp, "All Rooms Availability Check")

        lookups = resp.context["sched_lookups"]
        self.assertEqual(lookups["teacher_stats"]["total_hours"], 10)  # 3h*2 + 2h*2
        self.assertTrue(lookups["room_stats"]["busy_hours"] >= 1)
        busy_room_ids = {b["room"].id for b in lookups["busy_rooms_now"]}
        free_room_ids = {r.id for r in lookups["free_rooms_now"]}
        self.assertIn(sample_room.id, busy_room_ids)
        self.assertFalse(busy_room_ids & free_room_ids)









