from django.db import migrations


def backfill_room_branches(apps, schema_editor):
    Room = apps.get_model("accounts", "Room")
    cse_rooms = ["113A", "113B", "SH1", "105", "119", "PL3-LAB", "PL4-LAB", "CC-LAB", "PL3", "PL4", "CCL"]
    csd_rooms = ["SH8", "004", "LT2", "PL1-LAB", "PL2-LAB", "PL5-LAB", "PL1", "PL2", "PL5"]
    Room.objects.filter(room_name__in=cse_rooms).update(branch="CSE")
    Room.objects.filter(room_name__in=csd_rooms).update(branch="CSD")


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0010_room_branch_ownership"),
    ]

    operations = [
        migrations.RunPython(backfill_room_branches, migrations.RunPython.noop),
    ]
