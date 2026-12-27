from typing import ClassVar

from django.db import migrations


def reset_flags(apps, schema_editor):
    # Preserve historical packages and profiles for the resumable versioned rebuild.
    versions = apps.get_model("arena", "Version").objects.using(schema_editor.connection.alias)
    versions.filter(status="passed").update(similarity_ready=False, similar=False)


class Migration(migrations.Migration):
    dependencies: ClassVar = [("arena", "0022_play_editing")]
    operations: ClassVar = [migrations.RunPython(reset_flags, migrations.RunPython.noop)]
