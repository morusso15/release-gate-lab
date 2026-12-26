import fcntl
import json
import os
import sqlite3
import stat
import uuid
from contextlib import contextmanager

from .contract import GateError, timestamp


def prepare(path):
    path.mkdir(mode=0o700, parents=False, exist_ok=True)
    mode = path.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
        raise GateError("state_directory_unsafe", 3)


@contextmanager
def locked(directory):
    fd = os.open(directory / "target.lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise GateError("target_busy", 3) from error
        yield fd
    finally:
        os.close(fd)


class Store:
    def __init__(self, directory, initialize=False):
        database = directory / "gate.sqlite"
        if not database.is_file() and not initialize:
            raise GateError("state_not_initialized", 3)
        self.db = sqlite3.connect(
            database.as_uri() + ("?mode=rwc" if initialize else "?mode=rw"),
            uri=True, timeout=2, isolation_level=None,
        )
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA synchronous = FULL")

    @contextmanager
    def write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise

    def open_for(self, target, migration=None):
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0 and migration is not None:
            with self.write():
                for statement in migration.split(";"):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute("INSERT INTO ledger VALUES (1, ?, ?, ?, 0)",
                                (target, str(uuid.uuid4()), timestamp()))
        elif version != 1:
            raise GateError("state_not_initialized" if version == 0 else "state_schema_unsupported", 3)
        ledger = self.db.execute("SELECT * FROM ledger WHERE singleton = 1").fetchone()
        if ledger is None or ledger["target"] != target:
            raise GateError("state_target_mismatch", 3)
        return ledger

    def preflight(self, request):
        if self.unresolved():
            raise GateError("reconciliation_required", 4)
        if self.db.execute("SELECT 1 FROM attempts WHERE request_id = ?",
                           (request["request_id"],)).fetchone():
            raise GateError("replayed_request")
        if request["sequence"] <= self.db.execute("SELECT high_water FROM ledger").fetchone()[0]:
            raise GateError("sequence_not_increasing")

    def unresolved(self):
        return self.db.execute("SELECT * FROM attempts WHERE resolved = 0").fetchone()

    def last_verified(self):
        return self.db.execute(
            "SELECT * FROM attempts WHERE stage = 'verified' ORDER BY sequence DESC LIMIT 1"
        ).fetchone()

    def status(self):
        row = self.db.execute(
            """SELECT high_water, installation_id, created_at AS state_created_at,
                      (SELECT request_id FROM attempts WHERE resolved = 0) AS unresolved_request_id,
                      (SELECT receipt FROM events ORDER BY id DESC LIMIT 1) AS latest_receipt
               FROM ledger WHERE singleton = 1"""
        ).fetchone()
        status = dict(row)
        if status["latest_receipt"] is not None:
            status["latest_receipt"] = json.loads(status["latest_receipt"])
        return status

    def event(self, record):
        self.db.execute(
            "INSERT INTO events (timestamp, request_id, command, stage, receipt) VALUES (?, ?, ?, ?, ?)",
            (record["timestamp"], record["request_id"], record["command"], record["stage"],
             json.dumps(record, separators=(",", ":"))),
        )

    def consume(self, request, record, approval_hash, signer):
        self.db.execute(
            "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
            (request["request_id"], request["sequence"], request["target"], request["manifest_digest"],
             record["expected_image_id"], approval_hash, signer, record["timestamp"]),
        )
        self.db.execute("UPDATE ledger SET high_water = ? WHERE singleton = 1", (request["sequence"],))
        self.event(record)

    def finish(self, record, resolved):
        with self.write():
            self.db.execute("UPDATE attempts SET stage = ?, resolved = ? WHERE request_id = ?",
                            (record["stage"], int(resolved), record["request_id"]))
            self.event(record)
