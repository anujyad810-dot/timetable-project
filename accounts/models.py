from django.db import models

from .schedule_config import DEFAULT_NEC_TIME_SLOT, default_nec_day_by_year


class Program(models.Model):
    name = models.CharField(max_length=100, unique=True)

    class Meta:
        db_table = "programme"

    def __str__(self):
        return self.name


class Branch(models.Model):
    name = models.CharField(max_length=100, unique=True)
    full_name = models.CharField(max_length=150, blank=True, default="")
    program = models.ForeignKey(Program, on_delete=models.CASCADE, related_name="branches")

    class Meta:
        db_table = "branch"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.full_name})" if self.full_name else self.name


class Teacher(models.Model):
    teacher_code = models.CharField(
        max_length=30,
        blank=True,
        default="",
        db_index=True,
        help_text="Optional employee/import code such as T01, T02.",
    )
    name = models.CharField(max_length=120)
    initials = models.CharField(
        max_length=16,
        blank=True,
        default="",
        help_text="Short faculty initials for compact lab cells (e.g. YR, LA, MSP, RKG).",
    )
    designation = models.CharField(max_length=100, null=True, blank=True)
    department = models.CharField(max_length=100, null=True, blank=True)
    email = models.EmailField(max_length=120, null=True, blank=True)
    phone = models.CharField(max_length=30, null=True, blank=True)
    max_hours_per_day = models.PositiveIntegerField(
        default=7,
        help_text="Soft daily preference up to 7 slots/day; weekly capacity supports up to 25+ hrs/week with no hard load cap.",
    )
    unavailable_slots = models.JSONField(default=list, blank=True)

    class Meta:
        db_table = "teacher"
        ordering = ["department", "name"]

    @property
    def display_initials(self) -> str:
        if self.initials:
            return self.initials.strip().upper()
        parts = [
            p for p in self.name.replace(".", " ").split()
            if p.lower() not in ("dr", "prof", "mr", "ms", "mrs", "er")
        ]
        return "".join(p[0].upper() for p in parts[:3]) or self.name[:3].upper()

    def __str__(self):
        prefix = f"[{self.teacher_code}] " if self.teacher_code else ""
        return f"{prefix}{self.name} ({self.department})" if self.department else f"{prefix}{self.name}"


class Room(models.Model):
    ROOM_TYPE_CHOICES = [
        ("THEORY", "Lecture Classroom"),
        ("LAB", "Laboratory"),
        ("BOTH", "Dual Purpose (Theory & Lab)"),
    ]

    room_name = models.CharField(max_length=100, unique=True)
    branch = models.CharField(
        max_length=50,
        default="ALL",
        db_index=True,
        help_text="Owning department/branch (e.g. CSE, CSD) or ALL if shared/legacy.",
    )
    room_type = models.CharField(max_length=50, choices=ROOM_TYPE_CHOICES)
    can_host_theory = models.BooleanField(default=True)
    can_host_lab = models.BooleanField(default=False)
    capacity = models.PositiveIntegerField(default=60)
    is_active = models.BooleanField(default=True)

    class Meta:
        db_table = "rooms"
        ordering = ["room_type", "room_name"]

    def save(self, *args, **kwargs):
        if self.room_type == "THEORY":
            self.can_host_theory = True
            self.can_host_lab = False
        elif self.room_type == "LAB":
            self.can_host_theory = False
            self.can_host_lab = True
        elif self.room_type == "BOTH":
            self.can_host_theory = True
            self.can_host_lab = True
        super().save(*args, **kwargs)

    @property
    def display_label(self) -> str:
        aliases = {
            "PL1-LAB": "PL1",
            "PL2-LAB": "PL2",
            "PL3-LAB": "PL3",
            "PL4-LAB": "PL4",
            "PL5-LAB": "PL5",
            "CC-LAB": "CCL",
        }
        return aliases.get(self.room_name.upper(), self.room_name)

    def __str__(self):
        return f"{self.display_label} [{self.room_type}]"


class Subject(models.Model):
    SUBJECT_TYPE_CHOICES = [
        ("THEORY", "Theory"),
        ("LAB", "Lab"),
        ("PROJECT_WORKSHOP", "Project / Workshop"),
    ]

    branch = models.ForeignKey(
        Branch, on_delete=models.CASCADE, related_name="subjects", null=True, blank=True
    )
    semester_id = models.IntegerField()
    code = models.CharField(max_length=30)
    name = models.CharField(max_length=150)
    short_code = models.CharField(max_length=30, blank=True, default="")
    type = models.CharField(max_length=20, choices=SUBJECT_TYPE_CHOICES)
    weekly_lectures = models.IntegerField(default=3)
    session_duration = models.PositiveIntegerField(
        default=1,
        help_text="Hours per scheduled session: 1 for Theory/1-hr activities, 2 for Labs, Projects, and Workshops.",
    )
    is_nec = models.BooleanField(
        default=False,
        help_text="Synchronized 1-hour NEC class held simultaneously across all branches of a year.",
    )
    preferred_room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="preferred_subjects",
    )

    class Meta:
        db_table = "subject"
        ordering = ["branch__name", "semester_id", "type", "code"]

    def __str__(self):
        label = self.short_code or self.code
        branch_name = self.branch.name if self.branch else "GEN"
        return f"{branch_name} S{self.semester_id} | {label} - {self.name}"


class PolicyVersion(models.Model):
    """Versioned academic rule policy (e.g., 2026-ODD, 2026-EVEN, 2027-ODD)."""

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "policy_version"
        ordering = ["-created_at", "code"]

    def __str__(self):
        return f"{self.code} — {self.name}"


class SchedulingRule(models.Model):
    """
    Config-driven dynamic scheduling rule supporting HARD constraints (never break)
    and SOFT constraints (weighted objective penalties), scoped by PolicyVersion.
    """

    RULE_TYPE_CHOICES = [
        ("PIN_DAYS", "Pin Subject to Allowed Days"),
        ("PIN_TIME", "Pin Subject to Allowed Time Range"),
        ("PIN_DAY_AND_TIME", "Pin Subject to Exact Day & Time Range"),
        ("BLOCK_SLOTS", "Block Global / Scoped Time Range"),
        ("BLOCK_TEACHER", "Teacher Unavailability (Day & Time)"),
        ("AVOID_BACK_TO_BACK_THEORY", "Avoid Back-to-Back Heavy Theory"),
        ("TEACHER_TIME_PREFERENCE", "Teacher Morning / Afternoon Preference"),
        ("MAX_PER_DAY", "Max Sessions Per Day"),
        ("AUTO", "Default Solver Behavior"),
    ]

    STRENGTH_CHOICES = [
        ("HARD", "HARD (Never Break)"),
        ("SOFT", "SOFT (Penalty Weight)"),
    ]

    policy_version = models.CharField(max_length=40, default="2026-ODD", db_index=True)
    rule_code = models.CharField(max_length=30, blank=True, default="")
    rule_type = models.CharField(max_length=40, choices=RULE_TYPE_CHOICES, default="PIN_DAYS")

    branch = models.CharField(max_length=50, default="ALL")
    semester = models.IntegerField(null=True, blank=True)
    section = models.CharField(max_length=10, default="ALL")
    subject_code = models.CharField(max_length=30, default="ALL")
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="scheduling_rules",
    )

    allowed_days = models.JSONField(default=list, blank=True)
    time_range = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text="24-hr or 12-hr range e.g. 10:00-12:00, 14:00-16:00, MORNING, AFTERNOON",
    )
    max_per_day = models.PositiveIntegerField(null=True, blank=True)
    strength = models.CharField(max_length=10, choices=STRENGTH_CHOICES, default="HARD")
    penalty_weight = models.PositiveIntegerField(default=25)
    is_active = models.BooleanField(default=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "scheduling_rule"
        ordering = ["policy_version", "-strength", "rule_code", "id"]

    def __str__(self):
        scope = f"{self.branch}"
        if self.semester:
            scope += f"-S{self.semester}"
        if self.section and self.section != "ALL":
            scope += f"-{self.section}"
        target = self.subject_code if self.subject_code != "ALL" else (self.teacher.name if self.teacher else "ALL")
        return f"[{self.policy_version}] {self.rule_type} ({self.strength}) | {scope} | {target}"


class ScheduleSettings(models.Model):
    session_name = models.CharField(
        max_length=120, default="July–December 2026 (Odd Semester)"
    )
    active_policy_version = models.CharField(
        max_length=40,
        default="2026-ODD",
        help_text="Active rule policy version applied during timetable generation.",
    )
    include_saturday = models.BooleanField(default=False)
    max_labs_per_day = models.PositiveIntegerField(default=1)
    teacher_max_weekly_hours = models.PositiveIntegerField(
        default=25,
        help_text="Reference max weekly teaching load per faculty member in hours (displayed in Admin Panel; solver imposes no hard weekly cap).",
    )
    section_size = models.PositiveIntegerField(
        default=60,
        help_text="Default student strength per section for Theory classrooms.",
    )
    lab_batch_size = models.PositiveIntegerField(
        default=35,
        help_text="Default student batch strength for Laboratories.",
    )
    batches_per_section = models.PositiveIntegerField(
        default=4,
        help_text="Number of sub-batches per section for lab rotation (default 4 -> 8 batches total: B1-B4 in Sec A, B5-B8 in Sec B).",
    )
    nec_day_by_year = models.JSONField(
        default=default_nec_day_by_year,
        blank=True,
        help_text="Fixed NEC day per academic year (e.g. {'1': 'Monday', '2': 'Tuesday', ...}).",
    )
    nec_time_slot = models.CharField(
        max_length=50,
        default=DEFAULT_NEC_TIME_SLOT,
        help_text="Configurable NEC time slot (defaults to 05:00 PM – 06:00 PM).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "schedule_settings"

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    def __str__(self):
        days_mode = "Mon–Sat" if self.include_saturday else "Mon–Fri"
        return f"{self.session_name} ({days_mode})"


# --- PHASE 1A: SINGLE INPUT PER (BRANCH, SEMESTER) ---
class BranchSemesterAssignment(models.Model):
    """
    Canonical single-input requirement entered once per (branch, semester).
    Automatically synced to both Section A and Section B TimetableEntry rows.
    """

    branch = models.CharField(max_length=50)
    semester = models.IntegerField()
    subject = models.ForeignKey(Subject, on_delete=models.CASCADE)
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Required for Theory/Lab/Project; optional for activity-based NEC.",
    )
    teacher_sec_b = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="branch_sec_b_teachers",
        help_text="Optional separate primary teacher for Section B (from 01_allocations.xlsx).",
    )
    lab_instructor = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="branch_lab_assistants",
        help_text="Optional Section B / co-instructor to prevent simultaneous lab teacher clashes.",
    )
    second_teacher = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="branch_second_lab_teachers",
        help_text="Optional second teacher co-teaching a lab across both Section A and Section B.",
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="branch_sec_a_assignments",
        help_text="Optional room for Section A (or shared lab); leave blank for OR-Tools auto-assignment.",
    )
    room_sec_b = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="branch_sec_b_assignments",
        help_text="Optional classroom/lab for Section B; leave blank for OR-Tools auto-assignment.",
    )
    section_scope = models.CharField(
        max_length=10,
        choices=[("ALL", "Both Sections (A & B)"), ("A", "Section A Only"), ("B", "Section B Only")],
        default="ALL",
    )
    weekly_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Weekly hours override; defaults to Subject.weekly_lectures.",
    )
    session_code = models.CharField(max_length=40, default="2026-ODD")
    paired_section_sync = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "branch_semester_assignment"
        unique_together = [("branch", "semester", "subject")]
        ordering = ["branch", "semester", "subject__type", "subject__code"]

    @property
    def effective_hours(self):
        return self.weekly_hours if self.weekly_hours is not None else self.subject.weekly_lectures

    @property
    def has_two_lab_teachers(self):
        return bool(
            self.subject.type == "LAB"
            and self.teacher_id
            and self.second_teacher_id
            and self.second_teacher_id != self.teacher_id
        )

    def __str__(self):
        t_label = self.teacher.name if self.teacher else "Activity Based"
        if self.has_two_lab_teachers:
            t_label = f"{t_label} + {self.second_teacher.name}"
        return f"{self.branch}-Sem{self.semester} | {self.subject.short_code or self.subject.code} ({t_label})"


# --- PHASE 1B: SECTION-LEVEL REQUIREMENTS (Auto-Synced for A & B) ---
class TimetableEntry(models.Model):
    BATCH_CHOICES = [
        ("ALL", "All"),
        ("A", "Batch A"),
        ("B", "Batch B"),
        ("B1", "Batch B1"),
        ("B2", "Batch B2"),
        ("B3", "Batch B3"),
        ("B4", "Batch B4"),
        ("B5", "Batch B5"),
        ("B6", "Batch B6"),
        ("B7", "Batch B7"),
        ("B8", "Batch B8"),
    ]

    subject = models.ForeignKey(Subject, on_delete=models.CASCADE)
    teacher = models.ForeignKey(
        Teacher, on_delete=models.SET_NULL, null=True, blank=True
    )
    lab_instructor = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lab_instructor_entries",
        help_text="Optional separate lab instructor/assistant for paired-section labs.",
    )
    second_teacher = models.ForeignKey(
        Teacher,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="second_teacher_entries",
        help_text="Optional second teacher co-teaching this lab across both Section A and Section B.",
    )
    room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text="Optional pinned room. Leave blank for OR-Tools auto-assignment.",
    )

    semester = models.IntegerField()
    section = models.CharField(max_length=10)
    branch = models.CharField(max_length=50)
    batch = models.CharField(max_length=10, choices=BATCH_CHOICES, default="ALL")
    weekly_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Weekly hours override; defaults to Subject.weekly_lectures.",
    )
    paired_section_sync = models.BooleanField(default=True)

    day = models.CharField(max_length=20, null=True, blank=True)
    time_slot = models.CharField(max_length=50, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "timetable_entry"
        indexes = [
            models.Index(fields=["branch", "semester", "section"]),
        ]
        ordering = ["branch", "semester", "section", "subject__type", "subject__code"]

    @property
    def effective_hours(self):
        return self.weekly_hours if self.weekly_hours is not None else self.subject.weekly_lectures

    @property
    def session_block_hours(self):
        """Returns 2 for Lab / Project / Workshop 2-hr contiguous blocks, else 1."""
        if self.subject.type == "LAB":
            return max(2, self.subject.session_duration)
        return max(1, self.subject.session_duration)

    @property
    def effective_teacher(self):
        if self.lab_instructor_id and (self.subject.type == "LAB" or self.is_nec_entry):
            return self.lab_instructor
        return self.teacher

    @property
    def effective_teacher_id(self):
        if self.lab_instructor_id and (self.subject.type == "LAB" or self.is_nec_entry):
            return self.lab_instructor_id
        return self.teacher_id

    @property
    def all_teachers(self):
        """Returns [primary_teacher] or [primary_teacher, second_teacher] for two-teacher labs."""
        teachers = []
        primary = self.effective_teacher
        if primary:
            teachers.append(primary)
        if (
            self.subject.type == "LAB"
            and self.second_teacher_id
            and self.second_teacher_id != (primary.id if primary else None)
        ):
            teachers.append(self.second_teacher)
        return teachers

    @property
    def teacher_id_set(self):
        return {t.id for t in self.all_teachers}

    @property
    def has_two_lab_teachers(self):
        return len(self.all_teachers) >= 2 and self.subject.type == "LAB"

    @property
    def teacher_display(self):
        ts = self.all_teachers
        if not ts:
            return "Activity Based"
        return " + ".join(t.name for t in ts)

    @property
    def is_nec_entry(self):
        return bool(
            self.subject.is_nec
            or "NEC" in (self.subject.short_code or "").upper()
            or self.subject.code.upper().endswith("-NEC")
        )

    def __str__(self):
        t_label = self.teacher_display
        return (
            f"{self.branch}-{self.semester}{self.section} | "
            f"{self.subject.short_code or self.subject.name} ({t_label})"
        )


# --- PHASE 2: THE REAL-WORLD SCHEDULE (Generated Clash-Free Slots) ---
class ScheduleSlot(models.Model):
    requirement = models.ForeignKey(
        TimetableEntry, on_delete=models.CASCADE, related_name="assigned_slots"
    )
    assigned_room = models.ForeignKey(
        Room,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="scheduled_slots",
    )

    day = models.CharField(max_length=20)
    time_slot = models.CharField(max_length=50)

    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "schedule_slot"
        indexes = [
            models.Index(fields=["day", "time_slot"]),
        ]

    @property
    def room_obj(self):
        return self.assigned_room or self.requirement.room

    def __str__(self):
        room_label = self.room_obj.room_name if self.room_obj else "TBA"
        return f"{self.requirement.branch}-{self.requirement.semester}{self.requirement.section} | {self.requirement.subject.name} | {self.day} {self.time_slot} ({room_label})"
