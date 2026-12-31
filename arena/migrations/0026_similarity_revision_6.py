from typing import ClassVar

from django.db import migrations


def invalidate(apps, schema_editor):
    # Keep originals and old profiles available for a resumable reindex.
    versions = apps.get_model("arena", "Version").objects.using(schema_editor.connection.alias)
    versions.filter(status="passed").update(similarity_ready=False, similar=False)


class Migration(migrations.Migration):
    dependencies: ClassVar = [("arena", "0025_engine_match_seed")]
    operations: ClassVar = [migrations.RunPython(invalidate, invalidate)]
