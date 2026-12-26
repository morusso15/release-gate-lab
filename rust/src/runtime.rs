use crate::contract::{
    GateError, PLATFORM, Policy, Result, digest, is_digest, lower_hex, read_regular,
};
use serde::de::{self, MapAccess, SeqAccess, Visitor};
use serde::{Deserialize, Deserializer};
use serde_json::{Map, Value};
use std::fmt;
use std::io::{self, Read, Write};
use std::os::fd::RawFd;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::thread;
use std::time::{Duration, Instant};
use wait_timeout::ChildExt;

const SINGLE: [&str; 2] = [
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
];
const INDEXES: [&str; 2] = [
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
];

pub fn run(
    command: &[&str],
    timeout: Duration,
    stdin: Option<&[u8]>,
    image: Option<&str>,
    lock: Option<RawFd>,
) -> io::Result<(bool, Vec<u8>)> {
    let mut process = Command::new(command[0]);
    process
        .args(&command[1..])
        .env_clear()
        .env("PATH", "/usr/local/bin:/usr/bin:/bin")
        .env("LC_ALL", "C")
        .stdin(if stdin.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .process_group(0);
    if let Some(reference) = image {
        process.env("GATE_IMAGE", reference);
    }
    if let Some(fd) = lock {
        // Keep the lock in the mutating client if the controller dies.
        unsafe {
            process.pre_exec(move || {
                if libc::fcntl(fd, libc::F_SETFD, 0) == -1 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }
    let mut child = process.spawn()?;
    let mut stdout = child.stdout.take().expect("piped stdout");
    let mut input = child.stdin.take();
    thread::scope(|scope| {
        let output = scope.spawn(move || {
            let mut bytes = Vec::new();
            stdout.read_to_end(&mut bytes)?;
            Ok::<_, io::Error>(bytes)
        });
        if let Some(bytes) = stdin {
            scope.spawn(move || {
                if let Some(pipe) = input.as_mut() {
                    let _ = pipe.write_all(bytes);
                }
            });
        }
        let status = match child.wait_timeout(timeout) {
            Ok(Some(status)) => status,
            result => {
                // Kill the process group even when Compose is a Docker CLI plugin.
                unsafe { libc::kill(-(child.id() as libc::pid_t), libc::SIGKILL) };
                let _ = child.wait();
                return Err(result
                    .err()
                    .unwrap_or_else(|| io::ErrorKind::TimedOut.into()));
            }
        };
        Ok((
            status.success(),
            output.join().map_err(|_| io::ErrorKind::Other)??,
        ))
    })
}

fn checked(
    command: &[&str],
    reason: &'static str,
    timeout: Duration,
    image: Option<&str>,
    lock: Option<RawFd>,
) -> Result<Vec<u8>> {
    match run(command, timeout, None, image, lock) {
        Ok((true, output)) => Ok(output),
        _ => Err(GateError::infrastructure(reason)),
    }
}

fn http(
    url: &str,
    args: &[&str],
    seconds: f64,
    grace: f64,
    reason: &'static str,
) -> Result<Vec<u8>> {
    let max_time = format!("{seconds:.3}");
    let mut command = vec![
        "curl",
        "--disable",
        "--silent",
        "--noproxy",
        "*",
        "--proto",
        "=http",
        "--max-time",
        &max_time,
    ];
    command.extend(args);
    command.push(url);
    checked(
        &command,
        reason,
        Duration::from_secs_f64(seconds + grace),
        None,
        None,
    )
}

struct UniqueJson(Value);

impl<'de> Deserialize<'de> for UniqueJson {
    fn deserialize<D: Deserializer<'de>>(parser: D) -> std::result::Result<Self, D::Error> {
        parser.deserialize_any(UniqueObject).map(Self)
    }
}

struct UniqueObject;

impl<'de> Visitor<'de> for UniqueObject {
    type Value = Value;

    fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str("JSON without duplicate object keys")
    }

    fn visit_map<A: MapAccess<'de>>(self, mut map: A) -> std::result::Result<Value, A::Error> {
        let mut values = Map::new();
        while let Some((key, UniqueJson(value))) = map.next_entry()? {
            if values.insert(key, value).is_some() {
                return Err(de::Error::custom("duplicate object key"));
            }
        }
        Ok(Value::Object(values))
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut array: A) -> std::result::Result<Value, A::Error> {
        let mut values = Vec::new();
        while let Some(UniqueJson(value)) = array.next_element()? {
            values.push(value);
        }
        Ok(Value::Array(values))
    }

    fn visit_bool<E: de::Error>(self, value: bool) -> std::result::Result<Value, E> {
        Ok(Value::from(value))
    }

    fn visit_i64<E: de::Error>(self, value: i64) -> std::result::Result<Value, E> {
        Ok(Value::from(value))
    }

    fn visit_u64<E: de::Error>(self, value: u64) -> std::result::Result<Value, E> {
        Ok(Value::from(value))
    }

    fn visit_f64<E: de::Error>(self, value: f64) -> std::result::Result<Value, E> {
        Ok(Value::from(value))
    }

    fn visit_str<E: de::Error>(self, value: &str) -> std::result::Result<Value, E> {
        Ok(Value::from(value))
    }

    fn visit_unit<E: de::Error>(self) -> std::result::Result<Value, E> {
        Ok(Value::Null)
    }
}

pub fn manifest(policy: &Policy, signed_digest: &str) -> Result<String> {
    let (host, repository) = policy
        .repository
        .split_once('/')
        .expect("validated repository");
    let url = format!("http://{host}/v2/{repository}/manifests/{signed_digest}");
    let accept = format!("Accept: {}", [SINGLE, INDEXES].concat().join(", "));
    let data = http(
        &url,
        &[
            "--fail",
            "--max-filesize",
            "1048576",
            "--header",
            &accept,
            "--write-out",
            "\n%{http_code}\n%{content_type}",
        ],
        5.0,
        1.0,
        "registry_unavailable",
    )?;
    let invalid = || GateError::rejected("invalid_manifest");
    let mut response = data.rsplitn(3, |byte| *byte == b'\n');
    let media_type = response.next().ok_or_else(invalid)?;
    if response.next() != Some(b"200") {
        return Err(GateError::infrastructure("registry_unavailable"));
    }
    let body = response.next().ok_or_else(invalid)?;
    if body.len() > 1048576 {
        return Err(invalid());
    }
    if digest(body) != signed_digest {
        return Err(GateError::rejected("manifest_digest_mismatch"));
    }
    let header = String::from_utf8_lossy(media_type);
    let media = header.split(';').next().unwrap_or_default().trim();
    if INDEXES.contains(&media) {
        return Err(GateError::rejected("unsupported_manifest"));
    }
    let UniqueJson(shape) = serde_json::from_slice(body).map_err(|_| invalid())?;
    let object = shape.as_object().ok_or_else(invalid)?;
    if object.contains_key("manifests") || !SINGLE.contains(&media) {
        return Err(GateError::rejected("unsupported_manifest"));
    }
    let config_type = if media == SINGLE[0] {
        "application/vnd.oci.image.config.v1+json"
    } else {
        "application/vnd.docker.container.image.v1+json"
    };
    let config = &shape["config"];
    let image = config["digest"].as_str().ok_or_else(invalid)?;
    if shape["schemaVersion"].as_u64() != Some(2)
        || object.get("mediaType").is_some_and(|value| value != media)
        || !shape["layers"].is_array()
        || config["mediaType"] != config_type
        || !is_digest(image)
    {
        return Err(invalid());
    }
    Ok(image.to_owned())
}

pub struct Observation {
    pub reason: &'static str,
    pub image: Option<String>,
    pub container: Option<String>,
    pub health: &'static str,
}

impl Observation {
    fn new(reason: &'static str) -> Self {
        Self {
            reason,
            image: None,
            container: None,
            health: "not_checked",
        }
    }
}

pub struct Docker<'a> {
    policy: &'a Policy,
    job: &'a Path,
    config: PathBuf,
}

impl<'a> Docker<'a> {
    pub fn new(policy: &'a Policy, job: &'a Path) -> Result<Self> {
        let config = job.join("docker-config");
        std::fs::create_dir(&config)?;
        Ok(Self {
            policy,
            job,
            config,
        })
    }

    fn invoke(
        &self,
        args: &[&str],
        reason: &'static str,
        seconds: u64,
        image: Option<&str>,
        lock: Option<RawFd>,
    ) -> Result<Vec<u8>> {
        let config = self
            .config
            .to_str()
            .ok_or_else(|| GateError::infrastructure("state_unavailable"))?;
        let mut command = vec![
            self.policy.docker_binary.as_str(),
            "--config",
            config,
            "--host",
            &self.policy.docker_host,
        ];
        command.extend(args);
        checked(&command, reason, Duration::from_secs(seconds), image, lock)
    }

    pub fn stage(&self, reference: &str, expected: &str) -> Result<()> {
        self.invoke(
            &["image", "pull", "--platform", PLATFORM, reference],
            "pull_failed",
            120,
            None,
            None,
        )?;
        let reason = "image_inspect_failed";
        let bytes = self.invoke(
            &["image", "inspect", "--format", "{{json .}}", reference],
            reason,
            7,
            None,
            None,
        )?;
        let value: Value =
            serde_json::from_slice(&bytes).map_err(|_| GateError::infrastructure(reason))?;
        if !value.is_object() {
            return Err(GateError::infrastructure(reason));
        }
        if value["Id"].as_str() != Some(expected) {
            return Err(GateError::infrastructure("local_image_mismatch"));
        }
        if (value["Os"].as_str(), value["Architecture"].as_str()) != (Some("linux"), Some("amd64"))
            || !(value["Variant"].is_null() || value["Variant"] == "" || value["Variant"] == "v1")
        {
            return Err(GateError::infrastructure("image_platform_mismatch"));
        }
        Ok(())
    }

    fn compose(
        &self,
        args: &[&str],
        reference: &str,
        reason: &'static str,
        seconds: u64,
        lock: Option<RawFd>,
    ) -> Result<Vec<u8>> {
        let template = self.job.join("compose.yaml");
        let mut command = vec![
            "compose",
            "--project-name",
            &self.policy.project,
            "--project-directory",
            self.job
                .to_str()
                .ok_or_else(|| GateError::infrastructure(reason))?,
            "--env-file",
            "/dev/null",
            "--file",
            template
                .to_str()
                .ok_or_else(|| GateError::infrastructure(reason))?,
        ];
        command.extend(args);
        self.invoke(&command, reason, seconds, Some(reference), lock)
    }

    pub fn render(&self, reference: &str) -> Result<()> {
        let reason = "compose_config_invalid";
        let bytes = self.compose(&["config", "--format", "json"], reference, reason, 7, None)?;
        let value: Value =
            serde_json::from_slice(&bytes).map_err(|_| GateError::infrastructure(reason))?;
        let services = &value["services"];
        let service = &services[&self.policy.service];
        if value["name"] != self.policy.project
            || services.as_object().map(|map| map.len()) != Some(1)
            || service["image"] != reference
            || service["platform"] != PLATFORM
        {
            return Err(GateError::infrastructure(reason));
        }
        Ok(())
    }

    pub fn apply(&self, reference: &str, lock: RawFd) -> Result<()> {
        self.compose(
            &[
                "up",
                "-d",
                "--pull",
                "never",
                "--no-build",
                "--no-deps",
                &self.policy.service,
            ],
            reference,
            "compose_failed",
            45,
            Some(lock),
        )?;
        Ok(())
    }

    fn inspect_inner(&self) -> Option<Observation> {
        let project_label = format!("label=com.docker.compose.project={}", self.policy.project);
        let service_label = format!("label=com.docker.compose.service={}", self.policy.service);
        let reason = "container_inspect_failed";
        let list = self
            .invoke(
                &[
                    "container",
                    "ls",
                    "--all",
                    "--no-trunc",
                    "--quiet",
                    "--filter",
                    &project_label,
                    "--filter",
                    &service_label,
                ],
                reason,
                7,
                None,
                None,
            )
            .ok()?;
        let text = std::str::from_utf8(&list).ok()?;
        if !text.is_ascii() {
            return None;
        }
        let mut ids = text.split_ascii_whitespace();
        let container = match ids.next() {
            Some(id) if ids.next().is_none() => id,
            _ => return Some(Observation::new("container_count")),
        };
        if container.len() != 64 || !lower_hex(container) {
            return None;
        }
        let item = self
            .invoke(
                &["container", "inspect", "--format", "{{json .}}", container],
                reason,
                7,
                None,
                None,
            )
            .ok()?;
        let item: Value = serde_json::from_slice(&item).ok()?;
        let image = item["Image"].as_str()?;
        let labels = &item["Config"]["Labels"];
        if item["Id"] != container
            || !is_digest(image)
            || labels["com.docker.compose.project"] != self.policy.project
            || labels["com.docker.compose.service"] != self.policy.service
            || labels["com.docker.compose.oneoff"]
                .as_str()
                .is_some_and(|v| v.eq_ignore_ascii_case("true"))
        {
            return None;
        }
        let running = item["State"]["Running"].as_bool()?;
        let mut observation = Observation::new(if running {
            "running"
        } else {
            "container_not_running"
        });
        observation.container = Some(container.to_owned());
        observation.image = Some(image.to_owned());
        Some(observation)
    }

    pub fn inspect(&self) -> Observation {
        self.inspect_inner()
            .unwrap_or_else(|| Observation::new("container_inspect_failed"))
    }

    pub fn observe(&self, expected: &str) -> Observation {
        let mut first = self.inspect();
        if first.reason != "running" {
            return first;
        }
        if first.image.as_deref() != Some(expected) {
            first.reason = "runtime_image_mismatch";
            return first;
        }
        let deadline = Instant::now() + Duration::from_millis(self.policy.health_timeout_ms);
        let http_args = [
            "--max-filesize",
            "65536",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
        ];
        let mut healthy = false;
        while let Some(remaining) = deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
        {
            let seconds = remaining.as_secs_f64().min(1.0);
            if http(
                &self.policy.health_url,
                &http_args,
                seconds,
                0.25,
                "unhealthy",
            )
            .is_ok_and(|response| response == b"200")
                && Instant::now() <= deadline
            {
                healthy = true;
                break;
            }
            thread::sleep(
                deadline
                    .saturating_duration_since(Instant::now())
                    .min(Duration::from_millis(250)),
            );
        }
        let mut current = self.inspect();
        if current.reason != "running" {
            return current;
        }
        if current.container != first.container || current.image != first.image {
            current.reason = "runtime_changed";
            return current;
        }
        current.health = if healthy { "passed" } else { "failed" };
        current.reason = if healthy {
            "runtime_verified"
        } else {
            "unhealthy"
        };
        current
    }
}

pub fn free_bytes(path: &Path) -> Result<u64> {
    fs2::available_space(path).map_err(Into::into)
}

pub fn read_and_verify(approval: &Path, signature: &Path, job: &Path) -> Result<Vec<u8>> {
    use crate::contract::{NAMESPACE, PRINCIPAL};
    let raw =
        read_regular(approval, 16384).map_err(|_| GateError::rejected("approval_unreadable"))?;
    let detached =
        read_regular(signature, 16384).map_err(|_| GateError::rejected("signature_unreadable"))?;
    let signature = job.join("approval.sig");
    let signers = job.join("allowed_signers");
    std::fs::write(&signature, detached)?;
    let verifier = || GateError::infrastructure("signature_verifier_failed");
    let command = [
        "ssh-keygen",
        "-Y",
        "verify",
        "-f",
        signers.to_str().ok_or_else(verifier)?,
        "-I",
        PRINCIPAL,
        "-n",
        NAMESPACE,
        "-s",
        signature.to_str().ok_or_else(verifier)?,
    ];
    let (valid, _) =
        run(&command, Duration::from_secs(5), Some(&raw), None, None).map_err(|_| verifier())?;
    if !valid {
        return Err(GateError::rejected("bad_signature"));
    }
    Ok(raw)
}
