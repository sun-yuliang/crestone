from typing import ClassVar

from django.db import migrations, models


def invalidate(apps, schema_editor):
    # Keep packages and profiles for a resumable rebuild in either direction.
    versions = apps.get_model("arena", "Version").objects.using(schema_editor.connection.alias)
    versions.filter(status="passed").update(similarity_ready=False, similar=False)


class Migration(migrations.Migration):
    dependencies: ClassVar = [("arena", "0023_similarity_revision_4")]
    operations: ClassVar = [
        migrations.AddField(
            model_name="staticprofile", name="code_state", field=models.CharField(db_default="empty", max_length=12)
        ),
        migrations.AddField(
            model_name="staticprofile",
            name="weights_state",
            field=models.CharField(db_default="empty", max_length=12),
        ),
        migrations.RunPython(invalidate, invalidate),
    ]
