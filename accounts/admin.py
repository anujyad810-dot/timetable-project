from django.contrib import admin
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

admin.site.register(Program)
admin.site.register(Branch)
admin.site.register(Teacher)
admin.site.register(Room)
admin.site.register(Subject)
admin.site.register(PolicyVersion)
admin.site.register(SchedulingRule)
admin.site.register(ScheduleSettings)
admin.site.register(BranchSemesterAssignment)
admin.site.register(TimetableEntry)
admin.site.register(ScheduleSlot)
