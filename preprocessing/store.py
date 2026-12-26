"""Single-owner SQLite persistence. The coordinator is the only writer."""
import json
import sqlite3
import uuid
from collections.abc import Iterator

from preprocessing.errors import ServiceError

TERMINAL = {'succeeded', 'partial', 'failed', 'cancelled', 'interrupted'}


def unsettled(operation):
    settlement = operation.get('settlement')
    if isinstance(settlement, dict):
        return settlement.get('settled') is not True
    if isinstance(settlement, bool):
        return not settlement
    return operation.get('state') in {'preparing', 'prepared', 'dispatch_intent', 'admitted',
                                      'outcome_unknown', 'cleanup_pending'}


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS jobs(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                submission_key TEXT UNIQUE NOT NULL, request TEXT NOT NULL, body TEXT NOT NULL);
            -- Each state is already ordered by seq (the rowid) for FIFO reads.
            CREATE INDEX IF NOT EXISTS jobs_state ON jobs(json_extract(body, '$.state'));
            CREATE TABLE IF NOT EXISTS operations(
                id TEXT PRIMARY KEY, job_id TEXT NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cancelled_submissions(
                submission_key TEXT PRIMARY KEY, request TEXT NOT NULL, cancelled_at TEXT NOT NULL);
        ''')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO metadata VALUES (?,?)', ('scope', 'scope_' + uuid.uuid4().hex))
        self.scope = self.db.execute("SELECT value FROM metadata WHERE key='scope'").fetchone()[0]
        # Generation-local evidence for activity readers; heartbeat metadata is
        # deliberately excluded. SQLite is only used by the coordinator thread.
        self.activity_revision = 0

    def get(self, job_id):
        row = self.db.execute('SELECT body FROM jobs WHERE id=?', (job_id,)).fetchone()
        if row is None:
            raise ServiceError('NOT_FOUND', 'Job not found.', 404)
        return json.loads(row[0])

    def lookup(self, key):
        row = self.db.execute('SELECT body,request FROM jobs WHERE submission_key=?', (key,)).fetchone()
        return (json.loads(row[0]), row[1]) if row else (None, None)

    def insert(self, job, request):
        with self.db:
            self.check_submission(job['submissionKey'], request)
            self.db.execute('INSERT INTO jobs(id,submission_key,request,body) VALUES(?,?,?,?)',
                              (job['id'], job['submissionKey'], request, encode({key: value for key, value in job.items() if key != 'queueAhead'})))
        self.activity_revision += 1

    def check_submission(self, key, request):
        """Read the durable intent and cancellation decision at admission."""
        job, saved = self.lookup(key)
        cancelled = self.db.execute('SELECT request FROM cancelled_submissions WHERE submission_key=?', (key,)).fetchone()
        if (saved is not None and saved != request) or (cancelled and cancelled[0] != request):
            raise ServiceError('IDEMPOTENCY_CONFLICT', 'Submission key already has a different request.', 409)
        if cancelled and job is None:
            raise ServiceError('SUBMISSION_CANCELLED', 'This submission key was cancelled before admission.', 409, 'none')
        return job

    def cancel_submission(self, key, request, cancelled_at):
        """Commit the key fence and any admitted job's stop intent together.

        The coordinator holds its admission lock around this transaction; no
        readiness or provider await can intervene between this and insertion.
        """
        with self.db:
            job, saved = self.lookup(key)
            cancelled = self.db.execute('SELECT request FROM cancelled_submissions WHERE submission_key=?', (key,)).fetchone()
            if (saved is not None and saved != request) or (cancelled and cancelled[0] != request):
                raise ServiceError('IDEMPOTENCY_CONFLICT', 'Submission key already has a different request.', 409)
            self.db.execute('INSERT OR IGNORE INTO cancelled_submissions VALUES(?,?,?)', (key, request, cancelled_at))
            if job is not None:
                job['cancelRequestedAt'] = job.get('cancelRequestedAt') or cancelled_at
                if job['state'] not in TERMINAL and not job.get('resultId'):
                    job.update(state='cancelling', finishedAt=None, stage=None)
                job['revision'] += 1
                self.db.execute('UPDATE jobs SET body=? WHERE id=?', (encode(job), job['id']))
        self.activity_revision += 1
        return job

    def save(self, job):
        job['revision'] += 1
        with self.db:
            self.db.execute('UPDATE jobs SET body=? WHERE id=?',
                             (encode({key: value for key, value in job.items() if key != 'queueAhead'}), job['id']))
        self.activity_revision += 1
        return job

    def queue_ahead(self, job_id):
        return self.db.execute('''
            SELECT COUNT(*) FROM jobs
            WHERE seq < (SELECT seq FROM jobs WHERE id=?)
              AND json_extract(body, '$.state') IN ('queued', 'running', 'cancelling')
        ''', (job_id,)).fetchone()[0]

    def active_count(self) -> int:
        placeholders = ','.join('?' for _ in TERMINAL)
        return self.db.execute(
            f"SELECT COUNT(*) FROM jobs WHERE json_extract(body, '$.state') NOT IN ({placeholders})",
            tuple(sorted(TERMINAL)),
        ).fetchone()[0]

    def state_count(self, state):
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE json_extract(body, '$.state') = ?", (state,)).fetchone()[0]

    def next_queued(self) -> dict | None:
        row = self.db.execute('''
            SELECT body FROM jobs WHERE json_extract(body, '$.state') = 'queued'
            ORDER BY seq ASC LIMIT 1
        ''').fetchone()
        return json.loads(row[0]) if row else None

    def queued(self) -> Iterator[dict]:
        for row in self.db.execute("SELECT body FROM jobs WHERE json_extract(body, '$.state') = 'queued' ORDER BY seq ASC"):
            yield json.loads(row[0])

    def max_sequence(self) -> int:
        return self.db.execute('SELECT COALESCE(MAX(seq), 0) FROM jobs').fetchone()[0]

    def page(self, ceiling: int, before: int, limit: int, state=None,
             snapshot_id=None, upload_batch_id=None) -> list[tuple[int, dict]]:
        if type(limit) is not int or limit < 0:
            raise ValueError('Page limit must be a nonnegative integer.')
        clauses = ['seq <= ?', 'seq < ?']
        values = [ceiling, before]
        for path, value in [('$.state', state), ('$.source.snapshotId', snapshot_id),
                            ('$.correlation.uploadBatchId', upload_batch_id)]:
            if value is not None:
                clauses.append(f"json_extract(body, '{path}') = ?")
                values.append(value)
        values.append(limit)
        rows = self.db.execute(
            'SELECT seq,body FROM jobs WHERE ' + ' AND '.join(clauses) + ' ORDER BY seq DESC LIMIT ?',
            values,
        )
        return [(row['seq'], json.loads(row['body'])) for row in rows]

    def snapshot(self, snapshot_id: str) -> dict | None:
        row = self.db.execute('''
            SELECT json_extract(body, '$.source') FROM jobs
            WHERE json_extract(body, '$.source.snapshotId') = ?
            ORDER BY seq DESC LIMIT 1
        ''', (snapshot_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def all(self) -> Iterator[tuple[int, dict]]:
        for row in self.db.execute('SELECT seq,body FROM jobs ORDER BY seq DESC'):
            yield row['seq'], json.loads(row['body'])

    def ready_summaries(self) -> Iterator[dict]:
        rows = self.db.execute('''
            SELECT json_object(
                'resultId', json_extract(body, '$.resultId'),
                'jobId', id,
                'source', json_extract(body, '$.source'),
                'profile', json_extract(body, '$.profile.profileDigest'),
                'build', json_extract(body, '$.profile.build'),
                'finishedAt', json_extract(body, '$.finishedAt'),
                'outcome', json_extract(body, '$.state'),
                'rerunOf', json_extract(body, '$.rerunOf'),
                'resumeOf', json_extract(body, '$.resumeOf'),
                'coverage', json_extract(body, '$.coverage'),
                'path', json_extract(body, '$.resultId') || '/index.md'
            ) FROM jobs
            WHERE json_extract(body, '$.documents.state') = 'ready'
            ORDER BY json_extract(body, '$.finishedAt') DESC,
                     json_extract(body, '$.resultId') DESC
        ''')
        for row in rows:
            yield json.loads(row[0])

    def operation(self, operation):
        with self.db:
            self.db.execute('INSERT INTO operations VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body',
                              (operation['id'], operation['jobId'], encode(operation)))
        self.activity_revision += 1

    def get_operation(self, operation_id):
        row = self.db.execute('SELECT body FROM operations WHERE id=?', (operation_id,)).fetchone()
        if row is None:
            raise ServiceError('NOT_FOUND', 'Operation not found.', 404)
        return json.loads(row[0])

    def iter_operations(self, *, only_unsettled=False):
        """Stream the operation ledger, including records belonging to terminal jobs."""
        for row in self.db.execute('SELECT body FROM operations ORDER BY rowid'):
            operation = json.loads(row[0])
            if not only_unsettled or unsettled(operation):
                yield operation

    def metadata(self, key, value):
        with self.db:
            self.db.execute('INSERT INTO metadata VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                            (key, encode(value)))

    def operations(self, job_id):
        return [json.loads(row[0]) for row in self.db.execute('SELECT body FROM operations WHERE job_id=?', (job_id,))]

    def close(self):
        self.db.close()
