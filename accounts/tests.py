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
)
from seed_data import seed_all


class TimetableSystemTestCase(TestCase):
    def test_fresh_master_seed_has_no_published_timetable(self):
        seed_all(reset=True, include_mappings=False)

        self.assertEqual(Room.objects.filter(room_type="THEORY").count(), 8)
        self.assertEqual(Room.objects.filter(room_type="LAB").count(), 7)
        self.assertEqual(Teacher.objects.filter(department="CSD").count(), 11)
        self.assertEqual(Teacher.objects.filter(department="CSE").count(), 15)
        self.assertEqual(Subject.objects.count(), 96)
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
        room_b = Room.objects.get(room_name="113B")

        # Theory gets separate rooms for Sec A (LT2) and Sec B (113B)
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

        # Verify separate classrooms used for Theory Sec A (LT2) vs Sec B (113B)
        th_a_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=3, requirement__section="A", requirement__subject=s_th
        ).select_related("assigned_room")
        th_b_slots = ScheduleSlot.objects.filter(
            requirement__branch="CSD", requirement__semester=3, requirement__section="B", requirement__subject=s_th
        ).select_related("assigned_room")
        self.assertEqual(th_a_slots.count(), 3)
        self.assertEqual(th_b_slots.count(), 3)
        self.assertTrue(all(s.assigned_room.room_name == "LT2" for s in th_a_slots))
        self.assertTrue(all(s.assigned_room.room_name == "113B" for s in th_b_slots))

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
        res = solve_global_timetable(time_limit_seconds=20.0)
        self.assertTrue(res.success)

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
        ws_alloc.append(["2026-ODD", "CSD", 3, "A", "29252102", "Data Structures", "T01", "Dr. Gagandeep Kaur", 3, "FALSE", 1, "113A", "FALSE"])
        ws_alloc.append(["2026-ODD", "CSD", 3, "B", "29252102", "Data Structures", "T01", "Dr. Gagandeep Kaur", 3, "FALSE", 1, "113B", "FALSE"])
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

