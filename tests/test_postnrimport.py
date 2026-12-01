"""Tests for the monthly import of Bring's postnummer register.
"""
from unittest import mock

import pytest
import requests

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


@pytest.mark.django_db
def test_import_brings_the_db_up_to_date():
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

    assert stats == {
        'created': 1, 'updated': 3, 'deactivated': 1,
        'kommuner_created': 2, 'kommuner_deactivated': 1,
    }
    # a second run changes nothing
    assert imp.import_postnummer(ROWS, COORDS) == dict.fromkeys(stats, 0)


@pytest.mark.django_db
def test_import_reactivates_a_returning_postnr():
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
