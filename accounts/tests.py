from collections import defaultdict

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import (
    Branch,
    BranchSemesterAssignment,
    Room,
    ScheduleSettings,
    ScheduleSlot,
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
