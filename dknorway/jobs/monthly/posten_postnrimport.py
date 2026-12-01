"""
Import Bring's postnummer register into PostSted and Kommune.

Bring publishes the register as a tab separated text file (postnr,
poststed, kommunenr, kommune, kategori), in Windows-1252 ("ansi").  The
monthly job compares it with the database and

- creates new postnumre, updates renamed ones and moves postnumre to
  their (new) kommune,
- marks postnumre that are no longer in the file inactive, and
- creates kommuner for new kommune numbers and marks kommuner without
  active postnumre inactive (they are never renamed in place: a kommune
  number that changed, like Bærum 3024 -> 3201 in 2024, is a new row).

A renamed poststed keeps its old names in ``PostSted.previous_names``, so
``PostSted.matches()`` still accepts addresses entered before the rename.
A withdrawn postnr that comes back for another place starts without
previous names.

It refuses to import while a kommune number in the file has no Fylke
row (a county reform needs a dknorway migration first, like 0004).

Coordinates come from ``postnummer.csv`` (Erik Bolstad's register, 2018).
A postnr it does not have (or has as "ikkje i bruk") keeps the
coordinates it has; one without any gets the average of the postnumre
with the same poststed, or else of its kommune.

Run by hand on the server, with the site settings, e.g.::

    /srv/bin/run-py.sh -m dknorway.jobs.monthly.posten_postnrimport -n -v

(``-n``/``--dry-run`` shows what would change and rolls back.)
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

from django.db import connection, transaction  # noqa: E402
from django.db.migrations.recorder import MigrationRecorder  # noqa: E402
from django_extensions.management.jobs import MonthlyJob  # noqa: E402
from dkddog import Fido  # noqa: E402
from dknorway.models import Fylke, Kommune, PostSted  # noqa: E402
from dknorway import __version__  # noqa: E402

fido = Fido('dknorway.import_postnummer')

CURDIR = os.path.dirname(__file__)
DATAFILE_URL = 'https://www.bring.no/postnummerregister-ansi.txt'
ENCODING = 'cp1252'
COORDINATES_CSV = os.path.join(CURDIR, 'postnummer.csv')
#: Norway has ~5100 postnumre; fewer than this means a broken download,
#: which must not mark the rest of the country inactive.
MIN_ROWS = 4000
LINE_RE = re.compile(r'\d{4}$')
STATS = ['created', 'updated', 'deactivated', 'kommuner_created',
         'kommuner_renamed', 'kommuner_reactivated', 'kommuner_deactivated',
         'coordinates_estimated']


class BadDatafile(Exception):
    """The downloaded file is not Bring's postnummer register.
    """


class MissingFylke(Exception):
    """A kommune number in the register has no Fylke row.
    """


class NotMigrated(Exception):
    """The dknorway migrations this import needs are not applied.
    """


#: the import writes PostSted.previous_names
NEEDS_MIGRATION = ('dknorway', '0005_poststed_previous_names')


def split_names(names):
    """'A | B|' -> ['A', 'B']
    """
    return [n.strip() for n in (names or '').split('|') if n.strip()]


def split_line(line):
    return [item.strip() for item in line.split('\t')]


def parse_datafile(txt, min_rows=MIN_ROWS):
    """[(postnr, poststed, kommunenr, kommune), ...] from Bring's file.
    """
    rows = []
    # only \n ends a line: str.splitlines() would also split on U+0085
    for lineno, line in enumerate(txt.split('\n'), 1):
        line = line.rstrip('\r')
        if not line.strip():
            continue
        fields = split_line(line)
        if len(fields) != 5 or not LINE_RE.match(fields[0]) \
                or not LINE_RE.match(fields[2]) \
                or any(c < ' ' or '\x7f' <= c <= '\x9f'
                       for f in fields for c in f):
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

       Postnumre the CSV marks as not in use are left out: Bring has
       given some of them to other places since.
    """
    coordinates = {}
    with open(path, encoding='utf-8', newline='') as fp:
        for row in csv.DictReader(fp):
            if 'ikkje i bruk' in row['POSTSTAD']:
                continue
            try:
                coordinates[row['POSTNR']] = (float(row['LAT']),
                                              float(row['LON']))
            except ValueError:
                pass
    return coordinates


def check_migrated():
    """Raise NotMigrated unless NEEDS_MIGRATION is applied.
    """
    if NEEDS_MIGRATION not in             MigrationRecorder(connection).applied_migrations():
        raise NotMigrated(f'run the dknorway migrations ({NEEDS_MIGRATION[1]}'
                          ' is not applied) before importing')


def check_fylker(rows):
    """Raise MissingFylke unless every kommune number has its Fylke.
    """
    missing = sorted({kkode[:2] for _, _, kkode, _ in rows}
                     - set(Fylke.objects.values_list('nr', flat=True)))
    if missing:
        raise MissingFylke(
            f'no Fylke for kommune numbers starting with {missing}; '
            'run the dknorway migrations (0004 adds the 2024 fylker) '
            'before importing')


def _save(obj, **fields):
    """Set the fields that differ and save; True if anything changed.
    """
    changed = [k for k, v in fields.items() if getattr(obj, k) != v]
    for k in changed:
        setattr(obj, k, fields[k])
    if changed:
        obj.save(update_fields=changed)
    return bool(changed)


def _mean(points):
    return (sum(p[0] for p in points) / len(points),
            sum(p[1] for p in points) / len(points))


def estimate_coordinates(poststeds, stats, say):
    """Give active postnumre without coordinates the mean of the ones
       with the same poststed, or else of their kommune.
    """
    by_sted, by_kommune = {}, {}
    for p in poststeds.values():
        if p.active and p.lat is not None and p.lng is not None:
            by_sted.setdefault(p.poststed, []).append((p.lat, p.lng))
            by_kommune.setdefault(p.kommune_id, []).append((p.lat, p.lng))
    for postnr, p in sorted(poststeds.items()):
        if not p.active or (p.lat is not None and p.lng is not None):
            continue
        near = by_sted.get(p.poststed) or by_kommune.get(p.kommune_id)
        if near:
            lat, lng = _mean(near)
            _save(p, lat=lat, lng=lng)
            stats['coordinates_estimated'] += 1
            say('estimated coordinates:', postnr, p.poststed, lat, lng)


# pylint: disable-next=too-many-locals,too-many-statements
def import_postnummer(rows, coordinates, verbose=False):  # noqa: C901
    """Bring PostSted and Kommune up to date with ``rows``.

       Returns counts of what changed.
    """
    stats = dict.fromkeys(STATS, 0)

    def say(*args):
        if verbose:
            print(*args)

    check_migrated()
    check_fylker(rows)

    kommuner = {}       # kode -> [Kommune], active rows first
    for k in Kommune.objects.order_by('-active', 'id'):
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
            stats['kommuner_renamed'] += 1
            say('renamed kommune:', kode, navn)
            return k
        k = Kommune.objects.create(kode=kode, navn=navn)
        kommuner[kode] = [k]
        stats['kommuner_created'] += 1
        say('new kommune:', kode, navn)
        return k

    poststeds = {}
    for p in PostSted.objects.order_by('-active', 'id'):
        poststeds.setdefault(p.postnummer, p)   # duplicates: keep active
    seen = set()
    for postnr, sted, kkode, knavn in rows:
        seen.add(postnr)
        k = kommune(kkode, knavn)
        fields = {'poststed': sted, 'kommune_id': k.id, 'active': True}
        lat_lng = coordinates.get(postnr.lstrip('0'))
        if lat_lng:
            fields['lat'], fields['lng'] = lat_lng
        p = poststeds.get(postnr)
        if p is not None and p.poststed != sted:
            if p.active:
                previous = split_names(p.previous_names)
                if p.poststed and p.poststed not in previous:
                    previous.append(p.poststed)
                fields['previous_names'] = '|'.join(previous)[:255] or None
            else:
                # a withdrawn postnr given to another place: addresses
                # under the old place must not match the new one
                fields['previous_names'] = None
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

    estimate_coordinates(poststeds, stats, say)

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
                stats['kommuner_reactivated'] += 1
                say('reactivated kommune:', k.kode, k.navn)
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


def summary(stats):
    return ', '.join(f'{k}: {v}' for k, v in stats.items())


class Job(MonthlyJob):
    help = "Import postnrs. from bring."

    def execute(self):
        start = time.time()
        fido.info_event('started')
        try:
            stats = process_new_file()
        except Exception:
            fido.service_critical(traceback.format_exc())
            raise
        fido.service_ok()
        fido.success_event('finished', summary(stats))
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
    print(('would change: ' if args.dry_run else 'changed: ')
          + summary(stats))
    print(f'{time.time() - start:.1f}s')


if __name__ == "__main__":
    main()
