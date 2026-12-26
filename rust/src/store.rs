use crate::contract::{Approval, GateError, PRINCIPAL, Result, timestamp};
use rusqlite::{
    Connection, OpenFlags, OptionalExtension, Transaction, TransactionBehavior, params,
};
use serde_json::{Value, json};
use std::fs::{DirBuilder, File, OpenOptions};
use std::io::ErrorKind;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::Path;
use std::time::Duration;
use uuid::Uuid;

pub fn prepare(path: &Path, initialize: bool) -> Result<()> {
    if initialize {
        match DirBuilder::new().mode(0o700).create(path) {
            Ok(()) => {}
            Err(error) if error.kind() == ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error.into()),
        }
    }
    let metadata = match path.symlink_metadata() {
        Ok(metadata) => metadata,
        Err(error) if error.kind() == ErrorKind::NotFound => {
            return Err(GateError::infrastructure("state_not_initialized"));
        }
        Err(error) => return Err(error.into()),
    };
    if !metadata.is_dir()
        || metadata.uid() != unsafe { libc::geteuid() }
        || metadata.mode() & 0o077 != 0
    {
        return Err(GateError::infrastructure("state_directory_unsafe"));
    }
    Ok(())
}

pub fn lock(path: &Path) -> Result<File> {
    let file = OpenOptions::new()
        .create(true)
        .read(true)
        .write(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path.join("target.lock"))?;
    match fs2::FileExt::try_lock_exclusive(&file) {
        Ok(()) => Ok(file),
        Err(error) if error.kind() == ErrorKind::WouldBlock => {
            Err(GateError::infrastructure("target_busy"))
        }
        Err(error) => Err(error.into()),
    }
}

pub struct Attempt {
    pub request_id: String,
    pub manifest_digest: String,
    pub expected_image_id: String,
}

pub struct Store(pub Connection);

impl Store {
    pub fn connect(path: &Path, initialize: bool) -> Result<Self> {
        let path = path.join("gate.sqlite");
        if !initialize && !path.is_file() {
            return Err(GateError::infrastructure("state_not_initialized"));
        }
        let mut flags = OpenFlags::SQLITE_OPEN_READ_WRITE;
        if initialize {
            flags |= OpenFlags::SQLITE_OPEN_CREATE;
        }
        let db = Connection::open_with_flags(path, flags)?;
        db.busy_timeout(Duration::from_secs(2))?;
        db.pragma_update(None, "synchronous", "FULL")?;
        Ok(Self(db))
    }

    pub fn write(&mut self) -> Result<Transaction<'_>> {
        Ok(self
            .0
            .transaction_with_behavior(TransactionBehavior::Immediate)?)
    }

    pub fn open_for(&mut self, target: &str, migration: Option<&Path>) -> Result<()> {
        let version: i64 = self
            .0
            .pragma_query_value(None, "user_version", |row| row.get(0))?;
        match (version, migration) {
            (0, Some(migration)) => {
                let sql = crate::contract::read_regular(migration, 65536)?;
                let sql = std::str::from_utf8(&sql)
                    .map_err(|_| GateError::infrastructure("state_unavailable"))?;
                let tx = self.write()?;
                tx.execute_batch(sql)?;
                tx.execute(
                    "INSERT INTO ledger VALUES (1, ?, ?, ?, 0)",
                    params![target, Uuid::new_v4().to_string(), timestamp()],
                )?;
                tx.commit()?;
            }
            (1, _) => {}
            (0, None) => return Err(GateError::infrastructure("state_not_initialized")),
            _ => return Err(GateError::infrastructure("state_schema_unsupported")),
        }
        let found = self
            .0
            .query_row(
                "SELECT 1 FROM ledger WHERE singleton = 1 AND target = ?",
                [target],
                |row| row.get::<_, i32>(0),
            )
            .optional()?;
        found
            .map(|_| ())
            .ok_or_else(|| GateError::infrastructure("state_target_mismatch"))
    }

    pub fn status(&self, record: &mut Value) -> Result<()> {
        let (high_water, installation_id, created_at, unresolved, latest) = self.0.query_row(
            "SELECT high_water, installation_id, created_at,
                    (SELECT request_id FROM attempts WHERE resolved = 0),
                    (SELECT receipt FROM events ORDER BY id DESC LIMIT 1)
             FROM ledger WHERE singleton = 1",
            [],
            |row| {
                Ok((
                    row.get::<_, i64>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, Option<String>>(3)?,
                    row.get::<_, Option<String>>(4)?,
                ))
            },
        )?;
        let latest: Option<Value> = latest
            .as_deref()
            .map(serde_json::from_str)
            .transpose()
            .map_err(|_| GateError::infrastructure("state_unavailable"))?;
        record["high_water"] = json!(high_water);
        record["installation_id"] = json!(installation_id);
        record["state_created_at"] = json!(created_at);
        record["unresolved_request_id"] = json!(unresolved);
        record["latest_receipt"] = json!(latest);
        record["sqlite_version"] = json!(rusqlite::version());
        Ok(())
    }

    pub fn finish(&mut self, record: &Value, resolved: bool) -> Result<()> {
        let tx = self.write()?;
        tx.execute(
            "UPDATE attempts SET stage = ?, resolved = ? WHERE request_id = ?",
            params![
                record["stage"].as_str(),
                resolved,
                record["request_id"].as_str()
            ],
        )?;
        event(&tx, record)?;
        tx.commit()?;
        Ok(())
    }

    pub fn drift(&mut self, record: &Value, request_id: &str) -> Result<()> {
        let tx = self.write()?;
        tx.execute(
            "UPDATE attempts SET resolved = 0 WHERE request_id = ?",
            [request_id],
        )?;
        event(&tx, record)?;
        tx.commit()?;
        Ok(())
    }
}

pub fn unresolved(db: &Connection) -> Result<Option<Attempt>> {
    attempt(
        db,
        "SELECT request_id, manifest_digest, expected_image_id FROM attempts WHERE resolved = 0",
    )
}

pub fn last_verified(db: &Connection) -> Result<Option<Attempt>> {
    attempt(
        db,
        "SELECT request_id, manifest_digest, expected_image_id FROM attempts
                 WHERE stage = 'verified' ORDER BY sequence DESC LIMIT 1",
    )
}

fn attempt(db: &Connection, sql: &str) -> Result<Option<Attempt>> {
    Ok(db
        .query_row(sql, [], |row| {
            Ok(Attempt {
                request_id: row.get(0)?,
                manifest_digest: row.get(1)?,
                expected_image_id: row.get(2)?,
            })
        })
        .optional()?)
}

pub fn preflight(db: &Connection, request: &Approval) -> Result<()> {
    if unresolved(db)?.is_some() {
        return Err(GateError::unresolved("reconciliation_required"));
    }
    if db
        .query_row(
            "SELECT 1 FROM attempts WHERE request_id = ?",
            [&request.request_id],
            |row| row.get::<_, i32>(0),
        )
        .optional()?
        .is_some()
    {
        return Err(GateError::rejected("replayed_request"));
    }
    let high_water: i64 = db.query_row("SELECT high_water FROM ledger", [], |row| row.get(0))?;
    if request.sequence <= high_water {
        return Err(GateError::rejected("sequence_not_increasing"));
    }
    Ok(())
}

pub fn event(db: &Connection, record: &Value) -> Result<()> {
    db.execute("INSERT INTO events (timestamp, request_id, command, stage, receipt) VALUES (?, ?, ?, ?, ?)",
               params![record["timestamp"].as_str(), record["request_id"].as_str(),
                       record["command"].as_str(), record["stage"].as_str(), record.to_string()])?;
    Ok(())
}

pub fn consume(
    db: &Connection,
    request: &Approval,
    record: &Value,
    approval_hash: &str,
) -> Result<()> {
    db.execute(
        "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?)",
        params![
            request.request_id,
            request.sequence,
            request.target,
            request.manifest_digest,
            record["expected_image_id"].as_str(),
            approval_hash,
            PRINCIPAL,
            record["timestamp"].as_str()
        ],
    )?;
    db.execute(
        "UPDATE ledger SET high_water = ? WHERE singleton = 1",
        [request.sequence],
    )?;
    event(db, record)
}
