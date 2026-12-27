import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('arena', '0019_remove_live_positions'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='version',
            name='play_check',
            field=models.JSONField(null=True),
        ),
        migrations.AddField(
            model_name='version',
            name='play_retry_after',
            field=models.DateTimeField(null=True),
        ),
        migrations.CreateModel(
            name='PlayHost',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('worker', models.UUIDField(null=True)),
                ('heartbeat', models.DateTimeField(null=True)),
                ('serial', models.PositiveBigIntegerField(default=0)),
                ('seat_serial', models.PositiveBigIntegerField(db_default=0, default=0)),
                ('checking', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to='arena.version')),
            ],
        ),
        migrations.CreateModel(
            name='PlayGame',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, primary_key=True, serialize=False)),
                ('tab', models.UUIDField()),
                ('hidden', models.BooleanField(db_default=False, default=False)),
                ('human', models.PositiveSmallIntegerField()),
                ('state', models.CharField(default='human', max_length=12)),
                ('wait_number', models.PositiveBigIntegerField(null=True, unique=True)),
                ('last_play', models.DateTimeField(default=django.utils.timezone.now)),
                ('ticket', models.PositiveBigIntegerField(null=True, unique=True)),
                ('revision', models.PositiveIntegerField(db_default=0, default=0)),
                ('seen', models.DateTimeField()),
                ('changed', models.DateTimeField()),
                ('moves', models.JSONField(default=list)),
                ('reports', models.JSONField(default=dict)),
                ('live', models.JSONField(default=dict)),
                ('reason', models.CharField(blank=True, max_length=16)),
                ('owner', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
                ('version', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='arena.version')),
            ],
            options={
                'constraints': [models.UniqueConstraint(condition=models.Q(('state', 'done'), _negated=True), fields=('owner',), name='one_browser_game')],
            },
        ),
    ]
