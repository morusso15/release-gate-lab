use chrono::{DateTime, Datelike, NaiveDateTime, Timelike, Utc};
use serde::Deserialize;
use sha2::{Digest, Sha256};
use std::fs::OpenOptions;
use std::io::{self, Read};
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;

pub const PRINCIPAL: &str = "release-approver";
pub const NAMESPACE: &str = "lab-release-v1";
pub const PLATFORM: &str = "linux/amd64";
pub const POLICY_FILES: [&str; 3] = [
    "policy/target.json",
    "deploy/compose.yaml",
    "policy/allowed_signers",
];

#[derive(Debug)]
pub struct GateError {
    pub reason: &'static str,
    pub code: u8,
}

pub type Result<T> = std::result::Result<T, GateError>;

impl GateError {
    pub fn rejected(reason: &'static str) -> Self {
        Self { reason, code: 2 }
    }

    pub fn infrastructure(reason: &'static str) -> Self {
        Self { reason, code: 3 }
    }

    pub fn unresolved(reason: &'static str) -> Self {
        Self { reason, code: 4 }
    }
}

impl From<io::Error> for GateError {
    fn from(_: io::Error) -> Self {
        Self::infrastructure("state_unavailable")
    }
}

impl From<rusqlite::Error> for GateError {
    fn from(_: rusqlite::Error) -> Self {
        Self::infrastructure("state_unavailable")
    }
}

pub fn timestamp() -> String {
    Utc::now().format("%Y-%m-%dT%H:%M:%SZ").to_string()
}

pub fn digest(data: &[u8]) -> String {
    format!("sha256:{:x}", Sha256::digest(data))
}

pub fn lower_hex(data: &str) -> bool {
    data.bytes()
        .all(|byte| byte.is_ascii_digit() || matches!(byte, b'a'..=b'f'))
}

pub fn is_digest(value: &str) -> bool {
    value
        .strip_prefix("sha256:")
        .is_some_and(|hex| hex.len() == 64 && lower_hex(hex))
}

pub fn read_regular(path: &Path, limit: u64) -> io::Result<Vec<u8>> {
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)?;
    let metadata = file.metadata()?;
    if !metadata.is_file() || metadata.len() > limit {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::new();
    file.take(limit + 1).read_to_end(&mut bytes)?;
    if bytes.len() as u64 > limit {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Policy {
    pub target: String,
    pub repository: String,
    pub docker_binary: String,
    pub docker_host: String,
    pub project: String,
    pub service: String,
    pub health_url: String,
    pub health_timeout_ms: u64,
    pub minimum_free_bytes: u64,
}

fn matches(pattern: &str, value: &str) -> bool {
    regex::Regex::new(pattern)
        .expect("static regex")
        .is_match(value)
}

fn valid_port(address: &str) -> bool {
    address
        .split(':')
        .nth(1)
        .and_then(|tail| tail.split('/').next())
        .is_some_and(|port| port.parse::<u16>().is_ok())
}

impl Policy {
    fn valid(&self) -> bool {
        let patterns = [
            (r"\A[a-z0-9-]+/[a-z0-9-]+\z", &self.target),
            (
                r"\A127\.0\.0\.1:[1-9][0-9]{0,4}/[a-z0-9]+(?:-[a-z0-9]+)*\z",
                &self.repository,
            ),
            (r"\A/[A-Za-z0-9_./ -]+\z", &self.docker_binary),
            (r"\Aunix:///[A-Za-z0-9_./-]+\z", &self.docker_host),
            (r"\A[a-z0-9][a-z0-9_-]*\z", &self.project),
            (r"\A[a-z0-9][a-z0-9_-]*\z", &self.service),
            (
                r"\Ahttp://127\.0\.0\.1:[1-9][0-9]{0,4}/healthz\z",
                &self.health_url,
            ),
        ];
        patterns
            .into_iter()
            .all(|(pattern, value)| matches(pattern, value))
            && valid_port(&self.repository)
            && valid_port(self.health_url.trim_start_matches("http://"))
            && (50..=60_000).contains(&self.health_timeout_ms)
            && self.minimum_free_bytes <= i64::MAX as u64
            && !self.docker_host.contains("REPLACE_WITH_WORKER_UID")
    }
}

pub struct Bundle {
    pub policy: Policy,
    pub revision: String,
    pub compose: Vec<u8>,
    pub signers: Vec<u8>,
}

impl Bundle {
    pub fn load(root: &Path) -> Result<Self> {
        let unavailable = || GateError::infrastructure("policy_unavailable");
        let mut framed = b"release-gate-policy-v1\n".to_vec();
        let mut files = Vec::new();
        for name in POLICY_FILES {
            let data = read_regular(&root.join(name), 65536).map_err(|_| unavailable())?;
            if data.is_empty() {
                return Err(unavailable());
            }
            for bytes in [name.as_bytes(), &data] {
                framed.extend_from_slice(&(bytes.len() as u64).to_be_bytes());
                framed.extend_from_slice(bytes);
            }
            files.push(data);
        }
        let [policy, compose, signers]: [Vec<u8>; 3] =
            files.try_into().map_err(|_| unavailable())?;
        let policy: Policy = serde_json::from_slice(&policy).map_err(|_| unavailable())?;
        if !policy.valid() {
            return Err(unavailable());
        }
        Ok(Self {
            policy,
            revision: digest(&framed),
            compose,
            signers,
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Approval {
    pub schema_version: i64,
    pub request_id: String,
    pub target: String,
    pub repository: String,
    pub manifest_digest: String,
    pub platform: String,
    pub sequence: i64,
    pub issued_at: String,
    pub expires_at: String,
    pub policy_revision: String,
}

fn parse_utc(value: &str) -> Option<DateTime<Utc>> {
    if !matches(
        r"\A[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\z",
        value,
    ) {
        return None;
    }
    let parsed = NaiveDateTime::parse_from_str(value, "%Y-%m-%dT%H:%M:%SZ").ok()?;
    (parsed.year() >= 1970 && parsed.nanosecond() == 0).then(|| parsed.and_utc())
}

impl Approval {
    pub fn parse(raw: &[u8]) -> Result<(Self, DateTime<Utc>, DateTime<Utc>)> {
        let invalid = || GateError::rejected("invalid_approval");
        let item: Self = serde_json::from_slice(raw).map_err(|_| invalid())?;
        if item.sequence < 1
            || !matches(
                r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\z",
                &item.request_id,
            )
            || item.request_id == "00000000-0000-0000-0000-000000000000"
            || item.target.is_empty()
            || item.repository.is_empty()
            || !is_digest(&item.manifest_digest)
            || !is_digest(&item.policy_revision)
        {
            return Err(invalid());
        }
        let issued = parse_utc(&item.issued_at).ok_or_else(invalid)?;
        let expires = parse_utc(&item.expires_at).ok_or_else(invalid)?;
        if item.schema_version != 1 {
            return Err(GateError::rejected("unsupported_schema"));
        }
        Ok((item, issued, expires))
    }
}

pub fn check_time(issued: DateTime<Utc>, expires: DateTime<Utc>) -> Result<()> {
    if !(1..=1800).contains(&(expires - issued).num_seconds()) {
        return Err(GateError::rejected("invalid_lifetime"));
    }
    let now = Utc::now();
    if now < issued {
        return Err(GateError::rejected("not_yet_valid"));
    }
    if now >= expires {
        return Err(GateError::rejected("expired"));
    }
    Ok(())
}
