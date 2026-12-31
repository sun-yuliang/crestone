from typing import ClassVar

from django.db import migrations
from django.db.models import Q


def invalidate(apps, schema_editor):
    versions = apps.get_model("arena", "Version").objects.using(schema_editor.connection.alias)
    versions.filter(Q(similarity_ready=True) | Q(similar=True), status="passed").update(
        similarity_ready=False, similar=False
    )


class Migration(migrations.Migration):
    dependencies: ClassVar = [("arena", "0026_similarity_revision_6")]
    operations: ClassVar = [migrations.RunPython(invalidate, invalidate)]
