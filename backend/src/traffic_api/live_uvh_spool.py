"""Disk-backed event and vote rows for one live review package.

Each caller owns its temporary workspace. The spool is never attached to
the source databases. Its natural keys validate uniqueness without a
Python set sized to the entire session.
"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from itertools import batched
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory


def check_space(directory, needed=0):
    # Leave room for cleanup and the host's active journal during export.
    if shutil.disk_usage(directory).free < needed + 64 * 1024 * 1024:
        raise OSError('Insufficient temporary space for live review')


@contextmanager
def export_spool(directory):
    check_space(directory)
    # Release staging space before compressing or serving the final package.
    with TemporaryDirectory(prefix='events-', dir=directory) as workspace, \
            closing(sqlite3.connect(Path(workspace) / 'frozen.sqlite3')) as db:
        db.executescript("""
            PRAGMA temp_store=FILE;
            PRAGMA cache_size=-2048;
            CREATE TABLE events (
                kind TEXT NOT NULL, track INTEGER NOT NULL, stamp TEXT NOT NULL,
                geometry TEXT NOT NULL, direction TEXT NOT NULL, id TEXT NOT NULL,
                observed TEXT, UNIQUE(kind,id));
            CREATE INDEX event_tracks ON events(track);
            CREATE TABLE votes (
                track INTEGER PRIMARY KEY, label TEXT NOT NULL, payload TEXT NOT NULL);
        """)
        yield FrozenEvents(db, Path(workspace) / 'frozen.sqlite3')


class FrozenEvents:
    """The insertion order is the database's chronological event order."""

    def __init__(self, db, path):
        self.db = db
        self.path = path
        self.votes = FrozenVotes(db)
        self.count = 0
        self.sealed = False

    def capture(self, rows):
        with self.db:
            for page in batched(rows, 2048):
                check_space(self.path.parent)
                try:
                    self.db.executemany('INSERT INTO events VALUES (?,?,?,?,?,?,?)', (
                        (kind, track, at.astimezone(timezone.utc).isoformat(), str(geometry),
                         direction, str(event_id), label)
                        for kind, track, at, geometry, direction, event_id, label in page))
                except sqlite3.IntegrityError:
                    raise ValueError('Unreconciled event identity or geometry') from None
                self.count += len(page)

    def track_ids(self):
        return (track for (track,) in self.db.execute('SELECT DISTINCT track FROM events ORDER BY track'))

    def seal(self):
        self.db.commit()
        if self.db.execute('SELECT 1 FROM votes v WHERE NOT EXISTS '
                           '(SELECT 1 FROM events e WHERE e.track=v.track) LIMIT 1').fetchone():
            raise ValueError('Unreconciled journal votes outside selected events')
        self.db.execute('PRAGMA query_only=ON')
        self.sealed = True

    def raw_events(self):
        for kind, track, stamp, geometry, direction in self.db.execute(
                'SELECT kind,track,stamp,geometry,direction FROM events ORDER BY rowid'):
            yield kind, track, datetime.fromisoformat(stamp), geometry, direction

    def __iter__(self):
        rows = self.db.execute("""
            SELECT e.kind,e.track,e.stamp,e.geometry,e.direction,e.id,e.observed,v.label
            FROM events e LEFT JOIN votes v ON v.track=e.track ORDER BY e.rowid""")
        for kind, track, stamp, geometry, direction, event_id, observed, label in rows:
            yield dict(kind=kind, source_track_id=track, observed_at=stamp, geometry_id=geometry,
                       direction=direction, event_id=event_id, observed_label=observed,
                       study_class=label if label is not None else 'UNAVAILABLE')

    def __len__(self):
        return self.count


class FrozenVotes:
    """Journal heads keyed by source track, in numeric track order."""

    def __init__(self, db):
        self.db = db

    def __iter__(self):
        for (payload,) in self.db.execute('SELECT payload FROM votes ORDER BY track'):
            yield json.loads(payload)

    def __setitem__(self, key, vote):
        if vote.get('source_track_id') != key:
            raise ValueError('Unreconciled journal vote identity')
        self.db.execute('INSERT INTO votes VALUES (?,?,?)',
                        (key, vote['study_class'], json.dumps(vote, allow_nan=False)))

    def get(self, key, default=None):
        found = self.db.execute('SELECT payload FROM votes WHERE track=?', (key,)).fetchone()
        return json.loads(found[0]) if found else default
