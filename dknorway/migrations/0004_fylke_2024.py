from django.db import migrations

# The 2024 county reform split Viken, Vestfold og Telemark and Troms og
# Finnmark again; the kommuner in them got new numbers (Bærum 3024 ->
# 3201), whose first two digits are these fylker.
FYLKER_2024 = [
    ('31', 'Østfold', 'Viken'),
    ('32', 'Akershus', 'Viken'),
    ('33', 'Buskerud', 'Viken'),
    ('39', 'Vestfold', 'Vestfold og Telemark'),
    ('40', 'Telemark', 'Vestfold og Telemark'),
    ('55', 'Troms', 'Troms og Finnmark'),
    ('56', 'Finnmark', 'Troms og Finnmark'),
]
SPLIT_2024 = {
    '30': 'Østfold, Akershus, Buskerud',
    '38': 'Vestfold, Telemark',
    '54': 'Troms, Finnmark',
}


def fylker_2024(apps, schema_editor):
    Fylke = apps.get_model('dknorway', 'Fylke')
    for nr, navn, previous in FYLKER_2024:
        Fylke.objects.update_or_create(
            nr=nr, defaults={'navn': navn, 'active': True, 'note': previous})
    for nr, note in SPLIT_2024.items():
        Fylke.objects.filter(nr=nr).update(active=False, note=note)


def fylker_2020(apps, schema_editor):
    Fylke = apps.get_model('dknorway', 'Fylke')
    Fylke.objects.filter(nr__in=[nr for nr, _, _ in FYLKER_2024]).delete()
    Fylke.objects.filter(nr__in=SPLIT_2024).update(active=True)


class Migration(migrations.Migration):

    dependencies = [
        ('dknorway', '0003_auto_20200106_0933'),
    ]

    operations = [
        migrations.RunPython(fylker_2024, fylker_2020),
    ]
