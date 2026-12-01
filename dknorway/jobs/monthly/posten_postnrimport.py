"""
Import Bring's postnummer register into PostSted and Kommune.

Bring publishes the register as a tab separated text file (postnr,
poststed, kommunenr, kommune, kategori) in ISO-8859-1.  The monthly job
compares it with the database and

- creates new postnumre, updates renamed ones and moves postnumre to
  their (new) kommune,
- marks postnumre that are no longer in the file inactive, and
- creates kommuner for new kommune numbers and marks kommuner without
  active postnumre inactive (they are never renamed in place: a kommune
  number that changed, like Bærum 3024 -> 3201 in 2024, is a new row).

Coordinates come from ``postnummer.csv`` (Erik Bolstad's register, 2018)
and are only filled in where it has them.

Run by hand::

    python -m dknorway.jobs.monthly.posten_postnrimport --dry-run -v
"""
import argparse
import csv
import os
import re
import sys
import time
import traceback

import django
import requests
django.setup()

from django.db import transaction  # noqa: E402
from django_extensions.management.jobs import MonthlyJob  # noqa: E402
from dkddog import Fido  # noqa: E402
from dknorway.models import Kommune, PostSted  # noqa: E402
from dknorway import __version__  # noqa: E402

fido = Fido('dknorway.import_postnummer')

CURDIR = os.path.dirname(__file__)
DATAFILE_URL = 'https://www.bring.no/postnummerregister-ansi.txt'
ENCODING = 'iso-8859-1'
COORDINATES_CSV = os.path.join(CURDIR, 'postnummer.csv')
#: Norway has ~5100 postnumre; fewer than this means a broken download,
#: which must not mark the rest of the country inactive.
MIN_ROWS = 4000
LINE_RE = re.compile(r'\d{4}$')


class BadDatafile(Exception):
    """The downloaded file is not Bring's postnummer register.
    """


def split_line(line):
    return [item.strip() for item in line.split('\t')]


def parse_datafile(txt, min_rows=MIN_ROWS):
    """[(postnr, poststed, kommunenr, kommune), ...] from Bring's file.
    """
    rows = []
    for lineno, line in enumerate(txt.splitlines(), 1):
        if not line.strip():
            continue
        fields = split_line(line)
        if len(fields) != 5 or not LINE_RE.match(fields[0]) \
                or not LINE_RE.match(fields[2]):
            raise BadDatafile(
                f'line {lineno} is not postnr, poststed, kommunenr, '
                f'kommune, kategori: {line[:80]!r}')
        rows.append(tuple(fields[:4]))
    if len(rows) < min_rows:
        raise BadDatafile(f'only {len(rows)} postnumre (expected at least '
                          f'{min_rows}); not importing')
    return rows


def fetch_datafile(url=DATAFILE_URL, min_rows=MIN_ROWS):
    """Download and parse Bring's register.
    """
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return parse_datafile(r.content.decode(ENCODING), min_rows=min_rows)


def read_coordinates(path=COORDINATES_CSV):
    """{postnr without leading zeros: (lat, lng)}
    """
    coordinates = {}
    with open(path, encoding='utf-8', newline='') as fp:
        for row in csv.DictReader(fp):
            try:
                coordinates[row['POSTNR']] = (float(row['LAT']),
                                              float(row['LON']))
            except ValueError:
                pass
    return coordinates


def _save(obj, **fields):
    """Set the fields that differ and save; True if anything changed.
    """
    changed = [k for k, v in fields.items() if getattr(obj, k) != v]
    for k in changed:
        setattr(obj, k, fields[k])
    if changed:
        obj.save(update_fields=changed)
    return bool(changed)


def import_postnummer(rows, coordinates, verbose=False):  # noqa: C901  pylint: disable=too-many-locals
    """Bring PostSted and Kommune up to date with ``rows``.

       Returns counts of what changed.
    """
    stats = dict.fromkeys(['created', 'updated', 'deactivated',
                           'kommuner_created', 'kommuner_deactivated'], 0)

    def say(*args):
        if verbose:
            print(*args)

    kommuner = {}       # kode -> Kommune (several rows can share a kode)
    for k in Kommune.objects.order_by('id'):
        kommuner.setdefault(k.kode, []).append(k)

    def kommune(kode, navn):
        rows_ = kommuner.get(kode, [])
        for k in rows_:
            if k.navn == navn:
                return k
        if rows_:
            # same number, new name (e.g. "HERØY (NORDLAND)")
            k = rows_[0]
            _save(k, navn=navn)
            say('renamed kommune:', kode, navn)
            return k
        k = Kommune.objects.create(kode=kode, navn=navn)
        kommuner[kode] = [k]
        stats['kommuner_created'] += 1
        say('new kommune:', kode, navn)
        return k

    poststeds = {p.postnummer: p for p in PostSted.objects.all()}
    seen = set()
    for postnr, sted, kkode, knavn in rows:
        seen.add(postnr)
        k = kommune(kkode, knavn)
        fields = {'poststed': sted, 'kommune_id': k.id, 'active': True}
        lat_lng = coordinates.get(postnr.lstrip('0'))
        if lat_lng:
            fields['lat'], fields['lng'] = lat_lng
        p = poststeds.get(postnr)
        if p is None:
            fields.setdefault('lat', None)
            fields.setdefault('lng', None)
            poststeds[postnr] = PostSted.objects.create(
                postnummer=postnr, **fields)
            stats['created'] += 1
            say('new postnr:', postnr, sted, kkode, knavn)
        elif _save(p, **fields):
            stats['updated'] += 1
            say('updated postnr:', postnr, sted, kkode, knavn)

    for postnr, p in sorted(poststeds.items()):
        if postnr not in seen and p.active:
            _save(p, active=False)
            stats['deactivated'] += 1
            say('inactive postnr:', postnr, p.poststed)

    in_use = set(PostSted.objects.filter(active=True)
                 .values_list('kommune_id', flat=True))
    for rows_ in kommuner.values():
        for k in rows_:
            if k.active and k.id not in in_use:
                _save(k, active=False)
                stats['kommuner_deactivated'] += 1
                say('inactive kommune:', k.kode, k.navn)
            elif not k.active and k.id in in_use:
                _save(k, active=True)
    return stats


def process_new_file(verbose=False, dry_run=False):
    """Fetch the register and import it (rolled back if ``dry_run``).
    """
    rows = fetch_datafile()
    with transaction.atomic():
        stats = import_postnummer(rows, read_coordinates(), verbose=verbose)
        if dry_run:
            transaction.set_rollback(True)
    return stats


class Job(MonthlyJob):
    help = "Import postnrs. from bring."

    def execute(self):
        start = time.time()
        fido.info_event('started')
        try:
            stats = process_new_file()
            fido.service_ok()
        except Exception:  # pylint: disable=broad-exception-caught
            fido.service_critical(traceback.format_exc())
        else:
            fido.success_event(
                'finished', ', '.join(f'{k}: {v}' for k, v in stats.items()))
            fido.report_duration(time.time() - start)


def main(args=None):
    start = time.time()
    args = args or sys.argv[1:]
    p = argparse.ArgumentParser()
    p.add_argument('--version', action='version',
                   version='%(prog)s ' + __version__)
    p.add_argument('--verbose', '-v', action='store_true',
                   help='list every change')
    p.add_argument('--dry-run', '-n', action='store_true',
                   help='show what would change, then roll back')
    args = p.parse_args(args)
    stats = process_new_file(verbose=args.verbose, dry_run=args.dry_run)
    print(('would change: ' if args.dry_run else 'changed: ') + ', '.join(
        f'{k}: {v}' for k, v in stats.items()))
    print(f'{time.time() - start:.1f}s')


if __name__ == "__main__":
    main()
