"""Tests for the monthly import of Bring's postnummer register.
"""
from unittest import mock

import pytest
import requests
from django.apps import apps as django_apps

from dknorway.jobs.monthly import posten_postnrimport as imp
from dknorway.models import Fylke, Kommune, PostSted


# Bring's file: ISO-8859-1, tab separated, CRLF line ends.
BRING = (
    '0001\tOSLO\t0301\tOSLO\tP\r\n'
    '1300\tSANDVIKA\t3201\tBÆRUM\tG\r\n'
    '1426\tSOLBERG\t3218\tÅS\tG\r\n'
    '7053\tCHARLOTTENLUND\t5001\tTRONDHEIM\tG\r\n'
).encode('iso-8859-1')

ROWS = [
    ('0001', 'OSLO', '0301', 'OSLO'),
    ('1300', 'SANDVIKA', '3201', 'BÆRUM'),
    ('1426', 'SOLBERG', '3218', 'ÅS'),
    ('7053', 'CHARLOTTENLUND', '5001', 'TRONDHEIM'),
]

COORDS = {'1': (59.9116, 10.7545), '1300': (59.89, 10.52)}


@pytest.fixture
def oslo_fylke(db):
    # 03 predates the dknorway migrations (production has it)
    return Fylke.objects.create(nr='03', navn='Oslo')


def response(status, content):
    r = requests.Response()
    r.status_code = status
    r._content = content  # pylint: disable=protected-access
    r.url = imp.DATAFILE_URL
    return r


def test_parse_bring_file():
    assert imp.parse_datafile(BRING.decode(imp.ENCODING),
                              min_rows=1) == ROWS


def test_parse_rejects_html():
    """An HTML page (Bring's 404) is not taken for the register.

       The import failed this way every month: the old attachment URL
       returned a 404 page, and splitting its lines raised
       "not enough values to unpack".
    """
    with pytest.raises(imp.BadDatafile):
        imp.parse_datafile('<!DOCTYPE html>\n<html lang="nb">\n',
                           min_rows=1)


def test_parse_refuses_a_short_file():
    """A truncated file must not mark the rest of Norway inactive.
    """
    with pytest.raises(imp.BadDatafile):
        imp.parse_datafile(BRING.decode(imp.ENCODING))


def test_fetch_uses_bring_url_and_encoding():
    with mock.patch.object(imp.requests, 'get',
                           return_value=response(200, BRING)) as get:
        assert imp.fetch_datafile(min_rows=1) == ROWS
    assert get.call_args.args[0] == \
        'https://www.bring.no/postnummerregister-ansi.txt'


def test_fetch_raises_on_http_error():
    with mock.patch.object(imp.requests, 'get',
                           return_value=response(404, b'<html>')):
        with pytest.raises(requests.HTTPError):
            imp.fetch_datafile(min_rows=1)


def test_import_brings_the_db_up_to_date(oslo_fylke):
    """The 2023 data (pre-2024 kommune numbers, a withdrawn postnr, an
       old place name) is brought up to date from Bring's file.
    """
    oslo = Kommune.objects.create(kode='0301', navn='OSLO')
    baerum_2020 = Kommune.objects.create(kode='3024', navn='BÆRUM')
    trondheim = Kommune.objects.create(kode='5001', navn='TRONDHEIM')
    PostSted.objects.create(postnummer='0001', poststed='OSLO', kommune=oslo)
    PostSted.objects.create(postnummer='0031', poststed='OSLO', kommune=oslo)
    PostSted.objects.create(postnummer='1300', poststed='SANDVIKA',
                            kommune=baerum_2020, lat=1.0, lng=2.0)
    PostSted.objects.create(postnummer='7053', poststed='RANHEIM',
                            kommune=trondheim, lat=63.4, lng=10.5)

    stats = imp.import_postnummer(ROWS, COORDS)

    p1300 = PostSted.objects.get(postnummer='1300')
    assert p1300.kommune.kode == '3201'
    assert (p1300.lat, p1300.lng) == (59.89, 10.52)
    assert str(p1300.kommune) == 'BÆRUM (Akershus)'   # 2024 fylke 32
    baerum_2020.refresh_from_db()
    assert baerum_2020.kode == '3024'                 # not renamed
    assert not baerum_2020.active                     # no postnr left

    p7053 = PostSted.objects.get(postnummer='7053')
    assert p7053.poststed == 'CHARLOTTENLUND'
    assert (p7053.lat, p7053.lng) == (63.4, 10.5)     # kept, not in CSV

    assert not PostSted.objects.get(postnummer='0031').active

    p1426 = PostSted.objects.get(postnummer='1426')   # new
    assert p1426.active and p1426.poststed == 'SOLBERG'
    assert p1426.kommune.kode == '3218'
    assert p1426.lat is None

    assert stats == dict(dict.fromkeys(imp.STATS, 0), **{
        'created': 1, 'updated': 3, 'deactivated': 1,
        'kommuner_created': 2, 'kommuner_deactivated': 1,
    })
    # a second run changes nothing
    assert imp.import_postnummer(ROWS, COORDS) == dict.fromkeys(stats, 0)


def test_import_reactivates_a_returning_postnr(oslo_fylke):
    oslo = Kommune.objects.create(kode='0301', navn='OSLO')
    PostSted.objects.create(postnummer='0001', poststed='OSLO',
                            kommune=oslo, active=False)
    imp.import_postnummer(ROWS[:1], {})
    assert PostSted.objects.filter(postnummer='0001', active=True).count() == 1


@pytest.mark.django_db
def test_fylker_2024():
    """The 2024 fylker exist and the 2020 ones they replace are inactive.
    """
    active = set(Fylke.objects.filter(active=True)
                 .values_list('nr', flat=True))
    assert {'31', '32', '33', '39', '40', '55', '56'} <= active
    assert not active & {'30', '38', '54'}


def test_parse_decodes_cp1252_and_rejects_control_characters():
    line = '9999\tSTORSKÅR\t5601\tŠTEST\tG\r\n'.encode('cp1252')
    assert imp.parse_datafile(line.decode(imp.ENCODING), min_rows=1) == \
        [('9999', 'STORSKÅR', '5601', 'ŠTEST')]
    with pytest.raises(imp.BadDatafile):
        imp.parse_datafile('9999\tA\x85B\t5601\tX\tG\n', min_rows=1)


@pytest.mark.django_db
def test_import_refuses_kommuner_without_fylke():
    """Before migration 0004 (or a later reform's) the import must not
       create kommuner whose fylke does not exist.
    """
    Fylke.objects.filter(nr='32').delete()
    with pytest.raises(imp.MissingFylke, match="'03', '32'"):
        imp.import_postnummer(ROWS, COORDS)
    assert not PostSted.objects.exists()
    assert not Kommune.objects.exists()


def test_import_estimates_missing_coordinates(oslo_fylke):
    """A new postnr without CSV coordinates gets those of its poststed,
       or else of its kommune, never None next to placed neighbours.
    """
    stats = imp.import_postnummer([
        ('5243', 'FANA', '4601', 'BERGEN'),
        ('5244', 'FANA', '4601', 'BERGEN'),
        ('5245', 'FANA', '4601', 'BERGEN'),          # new, not in CSV
        ('5003', 'BERGEN', '4601', 'BERGEN'),
        ('5099', 'BERGEN SENTRUM', '4601', 'BERGEN'),  # neither
    ], {'5243': (60.2, 5.3), '5244': (60.4, 5.5), '5003': (60.39, 5.32)})
    p = PostSted.objects.get(postnummer='5245')
    assert (p.lat, p.lng) == pytest.approx((60.3, 5.4))
    p = PostSted.objects.get(postnummer='5099')     # kommune mean
    assert p.lat == pytest.approx((60.2 + 60.4 + 60.39) / 3)
    assert stats['coordinates_estimated'] == 2


def test_import_counts_kommune_renames_and_reactivations(oslo_fylke):
    Fylke.objects.create(nr='18', navn='Nordland')
    Kommune.objects.create(kode='1818', navn='HERØY')
    oslo = Kommune.objects.create(kode='0301', navn='OSLO', active=False)
    PostSted.objects.create(postnummer='0001', poststed='OSLO', kommune=oslo)
    stats = imp.import_postnummer([
        ('0001', 'OSLO', '0301', 'OSLO'),
        ('8842', 'BRASØY', '1818', 'HERØY (NORDLAND)'),
    ], {})
    assert stats['kommuner_renamed'] == 1
    assert stats['kommuner_reactivated'] == 1
    assert Kommune.objects.get(kode='1818').navn == 'HERØY (NORDLAND)'


def test_import_prefers_the_active_kommune_row(oslo_fylke):
    """Several rows with one kommune number: the active one is used,
       not the oldest.
    """
    Kommune.objects.create(kode='0301', navn='OSLO', active=False)
    live = Kommune.objects.create(kode='0301', navn='OSLO')
    imp.import_postnummer(ROWS[:1], {})
    assert PostSted.objects.get(postnummer='0001').kommune == live


def test_read_coordinates_skips_numbers_not_in_use(tmp_path):
    csv = tmp_path / 'postnummer.csv'
    csv.write_text(
        'POSTNR,POSTSTAD,LAT,LON\n'
        '4238,Vanvik (ikkje i bruk),59.1,6.1\n'
        '4233,Erfjord,59.3,6.2\n', encoding='utf-8')
    assert imp.read_coordinates(str(csv)) == {'4233': (59.3, 6.2)}


def test_job_reraises_after_reporting(db):
    """A failed import must reach the logs, not only the Datadog check.
    """
    with mock.patch.object(imp, 'process_new_file',
                           side_effect=imp.BadDatafile('broken')), \
            mock.patch.object(imp, 'fido') as fido:
        with pytest.raises(imp.BadDatafile):
            imp.Job().execute()
    fido.service_critical.assert_called_once()
    fido.service_ok.assert_not_called()


@pytest.mark.django_db
def test_fylker_2024_reverse_keeps_the_rows():
    """Rolling 0004 back must not orphan kommuner that the import has
       already moved to 2024 numbers.
    """
    from importlib import import_module
    mig = import_module('dknorway.migrations.0004_fylke_2024')
    mig.fylker_2020(django_apps, None)
    assert Fylke.objects.filter(nr='32', active=False).exists()
    assert Fylke.objects.get(nr='30').active
    assert Fylke.objects.get(nr='30').note == 'Buskerud, Akershus, Østfold'
    mig.fylker_2024(django_apps, None)
    assert Fylke.objects.get(nr='32').active
    assert not Fylke.objects.get(nr='30').active


def test_import_remembers_previous_place_names(oslo_fylke):
    """A renamed poststed keeps its old name(s), so addresses entered
       under the old name still match (BFP's card check).
    """
    trondheim = Kommune.objects.create(kode='5001', navn='TRONDHEIM')
    PostSted.objects.create(postnummer='7053', poststed='RANHEIM',
                            kommune=trondheim)
    imp.import_postnummer([('7053', 'CHARLOTTENLUND', '5001', 'TRONDHEIM')],
                          {})
    p = PostSted.objects.get(postnummer='7053')
    assert p.poststed == 'CHARLOTTENLUND'
    assert p.previous_names == 'RANHEIM'
    imp.import_postnummer([('7053', 'LADE', '5001', 'TRONDHEIM')], {})
    assert PostSted.objects.get(postnummer='7053').previous_names == \
        'RANHEIM|CHARLOTTENLUND'


@pytest.mark.django_db
def test_import_refuses_before_migration_0005():
    with mock.patch.object(imp, 'NEEDS_MIGRATION', ('dknorway', '9999_x')):
        with pytest.raises(imp.NotMigrated):
            imp.import_postnummer(ROWS, COORDS)


def test_import_forgets_the_old_name_of_a_reused_postnr(oslo_fylke):
    """A withdrawn postnr that Bring gives to another place is a new
       place: addresses under the old place must not match it.
    """
    trondheim = Kommune.objects.create(kode='5001', navn='TRONDHEIM')
    PostSted.objects.create(postnummer='7053', poststed='OLDPLACE',
                            kommune=trondheim, active=False)
    imp.import_postnummer([('7053', 'NEWPLACE', '5001', 'TRONDHEIM')], {})
    p = PostSted.objects.get(postnummer='7053')
    assert p.active and p.poststed == 'NEWPLACE'
    assert not p.previous_names
    assert not PostSted.matches('7053', 'Oldplace')


def test_import_normalises_previous_names(oslo_fylke):
    """Names typed in the admin with blanks around '|' are kept tidy.
    """
    trondheim = Kommune.objects.create(kode='5001', navn='TRONDHEIM')
    PostSted.objects.create(postnummer='7053', poststed='CHARLOTTENLUND',
                            previous_names=' RANHEIM | LADE ',
                            kommune=trondheim)
    imp.import_postnummer([('7053', 'NYTT', '5001', 'TRONDHEIM')], {})
    assert PostSted.objects.get(postnummer='7053').previous_names == \
        'RANHEIM|LADE|CHARLOTTENLUND'
