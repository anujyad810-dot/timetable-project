from django.contrib import admin
from .models import (
    Program,
    Branch,
    Teacher,
    Room,
    Subject,
    ScheduleSettings,
    TimetableEntry,
    ScheduleSlot,
)

admin.site.register(Program)
admin.site.register(Branch)
admin.site.register(Teacher)
admin.site.register(Room)
admin.site.register(Subject)
admin.site.register(ScheduleSettings)
admin.site.register(TimetableEntry)
admin.site.register(ScheduleSlot)
