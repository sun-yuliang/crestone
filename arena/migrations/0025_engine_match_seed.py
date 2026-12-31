from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("arena", "0024_similarity_revision_5")]
    operations: ClassVar = [
        migrations.AddField(model_name="engine", name="match_seed", field=models.FloatField(null=True)),
    ]
