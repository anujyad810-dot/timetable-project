from django.db import migrations


def backfill_room_capabilities(apps, schema_editor):
    Room = apps.get_model("accounts", "Room")
    Room.objects.filter(room_type="LAB").update(can_host_theory=False, can_host_lab=True)
    Room.objects.filter(room_type="THEORY").update(can_host_theory=True, can_host_lab=False)
    Room.objects.filter(room_type="BOTH").update(can_host_theory=True, can_host_lab=True)


class Migration(migrations.Migration):

    dependencies = [
        ("accounts", "0005_policyversion_and_more"),
    ]

    operations = [
        migrations.RunPython(backfill_room_capabilities, migrations.RunPython.noop),
    ]
