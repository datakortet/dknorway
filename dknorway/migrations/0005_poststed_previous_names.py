from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('dknorway', '0004_fylke_2024'),
    ]

    operations = [
        migrations.AddField(
            model_name='poststed',
            name='previous_names',
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
    ]
