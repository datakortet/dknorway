"""Test dknorway models.
"""

import pytest

from dknorway.models import Fylke, Kommune, PostSted


def test_model_save(db):
    Fylke.objects.create(
        nr='01',
        navn="Lappland"
    )
    f = Fylke.objects.get(nr='01')
    assert f.navn == 'Lappland'

    Kommune.objects.create(
        kode='0110',
        navn="Gokk"
    )
    k = Kommune.objects.get(kode='0110')
    assert k.navn == 'Gokk'
    assert k.fylke.navn == 'Lappland'

    PostSted.objects.create(
        postnummer='9999',
        poststed='Huttiheiti',
        kommune=k,
        lat=70.1601669,
        lng=26.3844387
    )

    p = PostSted.objects.get(postnummer='9999')
    print(p)

    assert p.poststed == PostSted.get('9999')
    assert '' == PostSted.get('1234')

    assert Fylke.for_postnr('9999').navn == 'Lappland'

    with pytest.raises(Fylke.DoesNotExist):
        Fylke.for_postnr('12345')


def test_poststed_matches_current_and_previous_names(db):
    PostSted.objects.create(postnummer='7053', poststed='CHARLOTTENLUND',
                            previous_names='RANHEIM')
    PostSted.objects.create(postnummer='0001', poststed='OSLO')
    assert PostSted.matches('7053', 'Charlottenlund')
    assert PostSted.matches('7053', ' ranheim ')
    assert not PostSted.matches('7053', 'Trondheim')
    assert not PostSted.matches('7053', '')
    assert not PostSted.matches('7053', None)
    assert PostSted.matches('0001', 'Oslo')
    assert not PostSted.matches('9999', 'Oslo')


def test_poststed_names_ignore_blanks_around_the_separator(db):
    PostSted.objects.create(postnummer='7053', poststed='CHARLOTTENLUND',
                            previous_names='RANHEIM | LADE')
    assert PostSted.matches('7053', 'Ranheim')
    assert PostSted.matches('7053', 'lade')
