"""Private, bounded SQLite time series; connections belong to each operation."""
from collections import defaultdict
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
from statistics import median
import time

from panel_contracts import HistoryPayload
from panel_paths import HISTORY_DIR

RETENTION_DAYS = 30
MAX_SAMPLES = 5000
# A series' names are stored once. Points are clustered by (series, ts), so reads and pruning seek
# instead of scanning; `n` keeps samples sharing a timestamp distinct and in insertion order.
SCHEMA = (
    'CREATE TABLE IF NOT EXISTS series(id INTEGER PRIMARY KEY, section TEXT NOT NULL, '
    'key TEXT NOT NULL, UNIQUE(section, key))',
    'CREATE TABLE IF NOT EXISTS points(series INTEGER NOT NULL, ts REAL NOT NULL, n INTEGER NOT NULL, '
    'level TEXT, value REAL NULL, text TEXT NULL, PRIMARY KEY(series, ts, n)) WITHOUT ROWID',
)
INSERT_POINT = ('INSERT INTO points SELECT :series, :ts, coalesce(max(n) + 1, 0), :level, :value, :text '
                'FROM points WHERE series = :series AND ts = :ts')
WINDOW = ' FROM points WHERE series = ? AND ts >= ? AND ts <= ?'


def _series_id(connection, section, key):
    connection.execute('INSERT OR IGNORE INTO series(section, key) VALUES (?, ?)', (section, key))
    return connection.execute('SELECT id FROM series WHERE section = ? AND key = ?', (section, key)).fetchone()[0]


def _window(connection, section, since, until, key):
    """Per-key (count, first, last) and a lazy ordered row scan, seeking each series' time range."""
    query, args = 'SELECT key, id FROM series WHERE section = ?', [section]
    if key is not None:
        query += ' AND key = ?'
        args.append(key)
    counts, ids = {}, {}
    for name, series in connection.execute(query + ' ORDER BY key', args).fetchall():
        found = connection.execute('SELECT count(*), min(ts), max(ts)' + WINDOW, (series, since, until)).fetchone()
        if found[0]:
            counts[name], ids[name] = found, series
    rows = ((name, *row) for name, series in ids.items() for row in connection.execute(
        'SELECT ts, level, value, text' + WINDOW + ' ORDER BY ts, n', (series, since, until)))
    return counts, rows


class HistoryStore:
    def __init__(self, directory=None):
        self.directory = Path(directory or os.environ.get('MAC_PANEL_STATE_DIR', HISTORY_DIR))
        self.path = self.directory / 'history.sqlite'

    @contextmanager
    def connection(self):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.directory.chmod(0o700)
        # Create privately before SQLite opens it, including outside server.main's umask.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.path.chmod(0o600)
        connection = sqlite3.connect(self.path, timeout=10)
        try:
            connection.execute('PRAGMA journal_mode=WAL')
            for statement in SCHEMA:
                connection.execute(statement)
            with connection:
                yield connection
        finally:
            connection.close()

    def record(self, samples):
        with self.connection() as connection:
            ids, rows = {}, []
            for sample in samples:
                name = sample['section'], sample['key']
                if name not in ids:
                    ids[name] = _series_id(connection, *name)
                rows.append({**sample, 'series': ids[name]})
            connection.executemany(INSERT_POINT, rows)

    def series(self, section, since, until, key=None, limit=MAX_SAMPLES) -> HistoryPayload:
        if not 1 <= limit <= MAX_SAMPLES:
            raise ValueError('History limit must be between 1 and 5000')
        result = defaultdict(list)
        with self.connection() as connection:
            # COUNT and iteration share a snapshot even while the sampler commits.
            connection.execute('BEGIN')
            counts, rows = _window(connection, section, since, until, key)
            # Every series keeps both endpoints, even if that exceeds the total budget.
            budget = min(limit, max(2, MAX_SAMPLES // max(1, len(counts))))
            selected = {name for name, (count, _, _) in counts.items() if count > budget}
            slots, changes, previous, indexes = defaultdict(dict), defaultdict(list), {}, defaultdict(int)
            for name, ts, level, value, text in rows:
                index = indexes[name]
                indexes[name] += 1
                point = dict(ts=ts, level=level, value=value, text=text)
                if name not in selected:
                    result[name].append(point)
                    continue
                count, first, last = counts[name]
                if name in previous and previous[name] != level:
                    changes[name].append((index, point))
                previous[name] = level
                if budget == 1:
                    slot = 0
                    distance = count - 1 - index
                else:
                    fraction = (ts - first) / (last - first) if last > first else index / (count - 1)
                    slot = round(fraction * (budget - 1))
                    distance = abs(fraction * (budget - 1) - slot)
                    if index == 0 or index == count - 1:
                        distance = -1
                if slot not in slots[name] or distance < slots[name][slot][0]:
                    slots[name][slot] = (distance, index, point)
        for name in selected:
            chosen = {index: point for _, index, point in slots[name].values()}
            protected = {0, counts[name][0] - 1}
            if budget > 2:
                for index, point in changes[name]:
                    if index in chosen:
                        protected.add(index)
                        continue
                    candidates = chosen.keys() - protected
                    if not candidates:
                        break
                    replace = min(candidates, key=lambda item: abs(chosen[item]['ts'] - point['ts']))
                    del chosen[replace]
                    chosen[index] = point
                    protected.add(index)
            result[name] = [chosen[index] for index in sorted(chosen)]
        # Report spacing only for thinned series: sparse raw samples must not turn an outage into cadence.
        spacing = {name: median(deltas) if deltas else 0 for name, points in result.items()
                   for deltas in [[b['ts'] - a['ts'] for a, b in zip(points, points[1:])
                                   if b['ts'] > a['ts']]] if name in selected}
        return {'series': dict(result), 'spacing': spacing}

    def prune(self, days=RETENTION_DAYS):
        with self.connection() as connection:
            connection.execute('DELETE FROM points WHERE series IN (SELECT id FROM series) AND ts < ?',
                               (time.time() - days * 86400,))
            # Retired job and service ids would otherwise stay listed forever.
            connection.execute('DELETE FROM series WHERE NOT EXISTS '
                               '(SELECT 1 FROM points WHERE points.series = series.id)')
