from django.db import migrations


def backfill_teacher_codes(apps, schema_editor):
    Teacher = apps.get_model("accounts", "Teacher")
    used = {
        t.teacher_code.upper()
        for t in Teacher.objects.all()
        if t.teacher_code
    }
    counter = 1
    for t in Teacher.objects.order_by("id"):
        if not t.teacher_code:
            while f"T{counter:02d}" in used:
                counter += 1
            code = f"T{counter:02d}"
            t.teacher_code = code
            t.save(update_fields=["teacher_code"])
            used.add(code)
            counter += 1


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0007_section_capacity_teacher_sec_b_and_sync"),
    ]

    operations = [
        migrations.RunPython(backfill_teacher_codes, migrations.RunPython.noop),
    ]
