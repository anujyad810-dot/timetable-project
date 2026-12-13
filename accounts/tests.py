from collections import defaultdict

from django.test import Client, TestCase
from django.urls import reverse

from accounts.models import Room, ScheduleSlot, Subject, Teacher, TimetableEntry
from accounts.solver import LUNCH_SLOT, TEACHING_SLOTS, audit_schedule, solve_global_timetable
from seed_data import seed_all


class TimetableSystemTestCase(TestCase):
    def test_fresh_master_seed_has_no_published_timetable(self):
        seed_all(reset=True, include_mappings=False)

        self.assertEqual(Room.objects.filter(room_type="THEORY").count(), 8)
        self.assertEqual(Room.objects.filter(room_type="LAB").count(), 7)
        self.assertEqual(Teacher.objects.filter(department="CSD").count(), 11)
        self.assertEqual(Teacher.objects.filter(department="CSE").count(), 15)
        self.assertEqual(Subject.objects.count(), 90)
        self.assertEqual(TimetableEntry.objects.count(), 0)
        self.assertEqual(ScheduleSlot.objects.count(), 0)

        # Student View before teacher generation shows exact unpublished banner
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

    def test_teacher_initiated_workflow_and_zero_gap_audit(self):
        seed_all(reset=True, include_mappings=False)
        client = Client()

        # Login as Teacher / Coordinator
        login_resp = client.post(
            reverse("teacher_login"),
            {"username": "teacher", "password": "mits@2026"},
        )
        self.assertEqual(login_resp.status_code, 302)

        # Load 16-batch mappings via Admin Panel, then explicitly trigger Generate Timetable
        load_resp = client.post(
            reverse("admin_panel"),
            {"action": "load_default_mappings"},
        )
        self.assertEqual(load_resp.status_code, 302)
        self.assertEqual(TimetableEntry.objects.count(), 180)
        self.assertEqual(ScheduleSlot.objects.count(), 0)  # Still unpublished until Generate!

        gen_resp = client.post(
            reverse("admin_panel"),
            {"action": "generate_all"},
            follow=True,
        )
        self.assertEqual(gen_resp.status_code, 200)
        self.assertContains(gen_resp, "VERIFIED: 0 Clashes")

        # Audit all 16 sections explicitly
        audit = audit_schedule()
        self.assertTrue(audit["is_valid"], msg=f"Audit failed: {audit}")
        self.assertEqual(audit["total_clashes"], 0)
        self.assertEqual(audit["teacher_clashes"], [])
        self.assertEqual(audit["room_clashes"], [])
        self.assertEqual(audit["section_clashes"], [])
        self.assertEqual(audit["mid_day_gaps"], [])
        self.assertEqual(audit["lunch_violations"], [])
        self.assertEqual(audit["lab_continuity_violations"], [])
        self.assertEqual(audit["daily_lab_limit_violations"], [])
        self.assertFalse(ScheduleSlot.objects.filter(time_slot=LUNCH_SLOT).exists())

        # Double-check every single (section, day) has a single contiguous block
        sec_day_slots = defaultdict(set)
        for slot in ScheduleSlot.objects.select_related("requirement"):
            req = slot.requirement
            sec_day_slots[(req.branch, req.semester, req.section, slot.day)].add(
                TEACHING_SLOTS.index(slot.time_slot)
            )
        sections_seen = {(b, sem, sec) for (b, sem, sec, _d) in sec_day_slots}
        self.assertEqual(len(sections_seen), 16)
        for key, idxs in sec_day_slots.items():
            self.assertEqual(
                sorted(idxs),
                list(range(min(idxs), max(idxs) + 1)),
                msg=f"Mid-day gap detected for {key}: {sorted(idxs)}",
            )

        # Verify Digital Electronics Lab prioritized DCD-LAB
        dig_elec_slots = ScheduleSlot.objects.filter(
            requirement__subject__code="15261107"
        ).select_related("assigned_room")
        self.assertTrue(dig_elec_slots.exists())
        self.assertTrue(all(s.assigned_room.room_name == "DCD-LAB" for s in dig_elec_slots))

    def test_infeasibility_conflict_explainer(self):
        seed_all(reset=True, include_mappings=True)
        teacher = Teacher.objects.first()
        TimetableEntry.objects.filter(branch="CSE", semester=1, section="A").update(
            teacher=teacher, weekly_hours=8
        )
        res = solve_global_timetable(time_limit_seconds=5.0)
        self.assertFalse(res.success)
        self.assertTrue(len(res.diagnostics) > 0)

    def test_rbac_student_vs_teacher_access(self):
        seed_all(reset=True, include_mappings=True)
        res = solve_global_timetable(time_limit_seconds=12.0)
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
