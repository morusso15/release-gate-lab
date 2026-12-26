mod contract;
mod runtime;
mod store;

use chrono::{DateTime, Utc};
use clap::{Parser, Subcommand};
use contract::{Approval, Bundle, GateError, PLATFORM, Result, check_time, digest, timestamp};
use runtime::{Docker, Observation, free_bytes, manifest, read_and_verify};
use serde_json::{Value, json};
use std::fs;
use std::os::fd::{AsRawFd, RawFd};
use std::path::{Path, PathBuf};
use std::process::ExitCode;
use std::time::Instant;
use store::Store;

#[derive(Parser)]
#[command(name = "release-gate", disable_help_subcommand = true)]
struct Args {
    #[arg(long)]
    bundle: PathBuf,
    #[arg(long)]
    state_dir: PathBuf,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    Status {
        #[arg(long)]
        initialize: bool,
    },
    Validate {
        approval: PathBuf,
        signature: PathBuf,
    },
    Apply {
        approval: PathBuf,
        signature: PathBuf,
    },
    Reconcile {
        #[arg(long, value_name = "REQUEST_ID")]
        acknowledge: Option<String>,
    },
}

impl Command {
    fn name(&self) -> &'static str {
        match self {
            Self::Status { .. } => "status",
            Self::Validate { .. } => "validate",
            Self::Apply { .. } => "apply",
            Self::Reconcile { .. } => "reconcile",
        }
    }

    fn initialize(&self) -> bool {
        matches!(self, Self::Status { initialize: true })
    }

    fn mutates(&self) -> bool {
        matches!(self, Self::Apply { .. } | Self::Reconcile { .. })
    }
}

fn receipt(command: &str) -> Value {
    json!({
        "receipt_version": 1, "command": command, "timestamp": timestamp(),
        "stage": "rejected", "reason": "state_unavailable", "request_id": null, "target": null, "policy_revision": null,
        "manifest_digest": null, "expected_image_id": null, "observed_image_id": null,
        "container_id": null, "health": "not_checked", "timings_ms": {},
    })
}

fn update(record: &mut Value, stage: Option<&str>, reason: &str) {
    record["stage"] = json!(stage);
    record["reason"] = json!(reason);
    record["timestamp"] = json!(timestamp());
}

fn update_error(record: &mut Value, error: &GateError) {
    update(
        record,
        Some(if error.code == 4 {
            "needs_reconciliation"
        } else {
            "rejected"
        }),
        error.reason,
    );
}

fn elapsed_ms(start: Instant) -> f64 {
    start.elapsed().as_micros() as f64 / 1000.0
}

fn measure<T>(record: &mut Value, field: &str, work: impl FnOnce(&mut Value) -> T) -> T {
    let start = Instant::now();
    let result = work(record);
    record["timings_ms"][field] = json!(elapsed_ms(start));
    result
}

struct Authorized {
    request: Approval,
    issued: DateTime<Utc>,
    expires: DateTime<Utc>,
    hash: String,
}

impl Authorized {
    fn check_time(&self) -> Result<()> {
        check_time(self.issued, self.expires)
    }
}

fn authenticate(
    approval: &Path,
    signature: &Path,
    job: &Path,
    bundle: &Bundle,
    record: &mut Value,
) -> Result<Authorized> {
    let raw = measure(record, "signature", |_| {
        read_and_verify(approval, signature, job)
    })?;
    measure(record, "policy", |record| {
        let (request, issued, expires) = Approval::parse(&raw)?;
        record["request_id"] = json!(request.request_id);
        record["manifest_digest"] = json!(request.manifest_digest);
        let checks = [
            (request.target == bundle.policy.target, "wrong_target"),
            (
                request.repository == bundle.policy.repository,
                "wrong_repository",
            ),
            (request.platform == PLATFORM, "wrong_platform"),
            (
                request.policy_revision == bundle.revision,
                "policy_revision_mismatch",
            ),
        ];
        for (allowed, reason) in checks {
            if !allowed {
                return Err(GateError::rejected(reason));
            }
        }
        check_time(issued, expires)?;
        Ok(Authorized {
            request,
            issued,
            expires,
            hash: digest(&raw),
        })
    })
}

fn seen(record: &mut Value, observation: Observation) {
    record["observed_image_id"] = json!(observation.image);
    record["container_id"] = json!(observation.container);
    record["health"] = json!(observation.health);
}

fn finish(store: &mut Store, record: &mut Value, resolved: bool) -> Result<()> {
    let start = Instant::now();
    store
        .finish(record, resolved)
        .map_err(|_| GateError::unresolved("completion_unrecorded"))?;
    record["timings_ms"]["receipt_commit"] = json!(elapsed_ms(start));
    Ok(())
}

fn apply(
    args: &Args,
    bundle: &Bundle,
    store: &mut Store,
    job: &Path,
    auth: Authorized,
    record: &mut Value,
    lock: RawFd,
) -> Result<u8> {
    let request = &auth.request;
    let policy = &bundle.policy;
    store::preflight(&store.0, request)?;
    if free_bytes(&args.state_dir)? < policy.minimum_free_bytes {
        return Err(GateError::infrastructure("insufficient_storage"));
    }
    let reference = format!("{}@{}", policy.repository, request.manifest_digest);
    let docker = Docker::new(policy, job)?;
    let expected = measure(record, "resolve", |record| {
        let expected = manifest(policy, &request.manifest_digest)?;
        record["expected_image_id"] = json!(expected);
        docker.stage(&reference, &expected)?;
        docker.render(&reference)?;
        Ok::<_, GateError>(expected)
    })?;
    {
        let tx = store.write()?;
        store::preflight(&tx, request)?;
        auth.check_time()?;
        update(record, Some("pending"), "apply_pending");
        store::consume(&tx, request, record, &auth.hash)
            .map_err(|_| GateError::unresolved("completion_unrecorded"))?;
        tx.commit()
            .map_err(|_| GateError::unresolved("completion_unrecorded"))?;
    }
    if let Err(error) = auth.check_time() {
        update(record, Some("rejected"), error.reason);
        finish(store, record, true)?;
        return Ok(error.code);
    }
    if measure(record, "docker_apply", |_| docker.apply(&reference, lock)).is_err() {
        let observation = measure(record, "runtime_check", |_| docker.inspect());
        seen(record, observation);
        update(record, Some("needs_reconciliation"), "compose_failed");
        finish(store, record, false)?;
        return Ok(4);
    }
    let observation = measure(record, "runtime_check", |_| docker.observe(&expected));
    let reason = observation.reason;
    let verified = reason == "runtime_verified";
    seen(record, observation);
    update(
        record,
        Some(if verified { "verified" } else { "failed" }),
        reason,
    );
    finish(store, record, verified)?;
    Ok(if verified { 0 } else { 4 })
}

fn reconcile(
    acknowledge: Option<&str>,
    store: &mut Store,
    docker: Docker<'_>,
    record: &mut Value,
) -> Result<u8> {
    let pending = store::unresolved(&store.0)?;
    if acknowledge.is_some() && pending.as_ref().map(|p| p.request_id.as_str()) != acknowledge {
        return Err(GateError::rejected("acknowledgment_mismatch"));
    }
    let recovering = pending.is_some();
    let item = if recovering {
        pending
    } else {
        store::last_verified(&store.0)?
    };
    let Some(item) = item else {
        update(record, None, "no_previous_release");
        return Ok(0);
    };
    record["request_id"] = json!(item.request_id);
    record["manifest_digest"] = json!(item.manifest_digest);
    record["expected_image_id"] = json!(item.expected_image_id);
    let observation = measure(record, "runtime_check", |_| {
        docker.observe(&item.expected_image_id)
    });
    let reason = observation.reason;
    seen(record, observation);
    if reason == "runtime_verified" {
        update(
            record,
            Some("verified"),
            if recovering {
                "recovered_verified"
            } else {
                reason
            },
        );
        if recovering {
            finish(store, record, true)?;
        } else {
            store::event(&store.0, record)?;
        }
        return Ok(0);
    }
    if acknowledge.is_some() && reason != "container_inspect_failed" {
        update(record, Some("failed"), "operator_acknowledged");
        record["observed_reason"] = json!(reason);
        finish(store, record, true)?;
        return Ok(0);
    }
    update(record, Some("needs_reconciliation"), reason);
    if recovering {
        finish(store, record, false)?;
    } else {
        store.drift(record, &item.request_id)?;
    }
    Ok(4)
}

fn execute(args: &Args, record: &mut Value) -> Result<u8> {
    let bundle = Bundle::load(&args.bundle)?;
    record["target"] = json!(bundle.policy.target);
    record["policy_revision"] = json!(bundle.revision);
    let initialize = args.command.initialize();
    let mutates = args.command.mutates();
    store::prepare(&args.state_dir, initialize)?;
    let lock = (initialize || mutates)
        .then(|| store::lock(&args.state_dir))
        .transpose()?;
    let mut store = Store::connect(&args.state_dir, initialize)?;
    let migration = initialize.then(|| args.bundle.join("state/001_initial.sql"));
    store.open_for(&bundle.policy.target, migration.as_deref())?;
    if matches!(args.command, Command::Status { .. }) {
        store.status(record)?;
        update(record, None, "status_ok");
        return Ok(0);
    }
    let temp = tempfile::Builder::new()
        .prefix("job-")
        .tempdir_in(&args.state_dir)?;
    let job = temp.path();
    fs::write(job.join("compose.yaml"), &bundle.compose)?;
    fs::write(job.join("allowed_signers"), &bundle.signers)?;
    let result = match &args.command {
        Command::Reconcile { acknowledge } => Docker::new(&bundle.policy, job)
            .and_then(|docker| reconcile(acknowledge.as_deref(), &mut store, docker, record)),
        Command::Apply {
            approval,
            signature,
        } => authenticate(approval, signature, job, &bundle, record).and_then(|auth| {
            apply(
                args,
                &bundle,
                &mut store,
                job,
                auth,
                record,
                lock.as_ref().expect("apply holds lock").as_raw_fd(),
            )
        }),
        Command::Validate {
            approval,
            signature,
        } => authenticate(approval, signature, job, &bundle, record)
            .and_then(|auth| store::preflight(&store.0, &auth.request))
            .map(|()| {
                update(record, None, "approval_valid");
                0
            }),
        Command::Status { .. } => unreachable!(),
    };
    match result {
        Ok(code) => Ok(code),
        Err(error) if error.reason == "completion_unrecorded" => Err(error),
        Err(error) => {
            update_error(record, &error);
            if mutates {
                store::event(&store.0, record)?;
            }
            Ok(error.code)
        }
    }
}

fn main() -> ExitCode {
    unsafe { libc::umask(0o077) };
    let mut args = Args::parse();
    let mut record = receipt(args.command.name());
    let code = match execute_absolute(&mut args, &mut record) {
        Ok(code) => code,
        Err(error) => {
            update_error(&mut record, &error);
            error.code
        }
    };
    println!("{record}");
    ExitCode::from(code)
}

fn execute_absolute(args: &mut Args, record: &mut Value) -> Result<u8> {
    args.bundle = std::path::absolute(&args.bundle)?;
    args.state_dir = std::path::absolute(&args.state_dir)?;
    execute(args, record)
}
