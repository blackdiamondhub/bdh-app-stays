from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("stays", "0001_initial"),
    ]

    operations = [
        migrations.AlterModelOptions(
            name="booking",
            options={"base_manager_name": "all_objects", "ordering": ["arrival"]},
        ),
        migrations.AlterModelManagers(
            name="booking",
            managers=[
                ("objects", models.Manager()),
                ("all_objects", models.Manager()),
            ],
        ),
        migrations.AddField(
            model_name="booking",
            name="cancelled",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="booking",
            name="pin",
            field=models.CharField(blank=True, max_length=8),
        ),
        migrations.AddField(
            model_name="booking",
            name="pin_source",
            field=models.CharField(choices=[("auto", "auto"), ("manual", "manual")], default="auto",
                                   max_length=6),
        ),
        migrations.AddField(
            model_name="booking",
            name="access_visitor_id",
            field=models.CharField(blank=True, max_length=64),
        ),
        migrations.AddField(
            model_name="booking",
            name="access_status",
            field=models.CharField(blank=True, max_length=12),
        ),
        migrations.AddField(
            model_name="booking",
            name="access_synced",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="booking",
            name="access_synced_pin",
            field=models.CharField(blank=True, max_length=32),
        ),
        migrations.AddField(
            model_name="booking",
            name="last_error",
            field=models.TextField(blank=True),
        ),
        migrations.AddField(
            model_name="booking",
            name="errors",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name="booking",
            name="alerted",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AddField(
            model_name="booking",
            name="modes",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
