import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass

from .contract import GateError, PLATFORM, digest, is_digest, strict_json

SAFE_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C"}
SINGLE_MANIFESTS = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
INDEXES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)


def run(argv, *, timeout, stdin=None, env=None, lock_fd=None):
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=SAFE_ENV | (env or {}),
        start_new_session=True, pass_fds=() if lock_fd is None else (lock_fd,),
    ) as proc:
        try:
            stdout, _ = proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise
        return proc.returncode, stdout


def checked(argv, reason, *, timeout, env=None, lock_fd=None):
    try:
        code, output = run(argv, timeout=timeout, env=env, lock_fd=lock_fd)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GateError(reason, 3) from error
    if code:
        raise GateError(reason, 3)
    return output


def http(url, arguments, seconds):
    return ["curl", "--disable", "--silent", "--noproxy", "*", "--proto", "=http",
            "--max-time", f"{seconds:.3f}", *arguments, url]


def manifest(policy, signed_digest):
    host, repository = policy["repository"].split("/", 1)
    url = f"http://{host}/v2/{repository}/manifests/{signed_digest}"
    args = ["--fail", "--max-filesize", "1048576", "--header",
            "Accept: " + ", ".join(SINGLE_MANIFESTS + INDEXES),
            "--write-out", "\n%{http_code}\n%{content_type}"]
    result = checked(http(url, args, 5), "registry_unavailable", timeout=6)
    try:
        body, status, media_type = result.rsplit(b"\n", 2)
    except ValueError as error:
        raise GateError("registry_unavailable", 3) from error
    if status != b"200":
        raise GateError("registry_unavailable", 3)
    if len(body) > 1048576:
        raise GateError("invalid_manifest")
    if digest(body) != signed_digest:
        raise GateError("manifest_digest_mismatch")
    media_type = media_type.split(b";", 1)[0].strip().decode("ascii", errors="replace")
    if media_type in INDEXES:
        raise GateError("unsupported_manifest")
    try:
        item = strict_json(body)
        if not isinstance(item, dict):
            raise ValueError("manifest is not an object")
        if "manifests" in item or media_type not in SINGLE_MANIFESTS:
            raise GateError("unsupported_manifest")
        if (item.get("mediaType", media_type) != media_type
                or type(item.get("schemaVersion")) is not int or item["schemaVersion"] != 2
                or not isinstance(item.get("layers"), list)):
            raise ValueError("invalid manifest type")
        config = item["config"]
        config_type = ("application/vnd.oci.image.config.v1+json" if media_type == SINGLE_MANIFESTS[0]
                       else "application/vnd.docker.container.image.v1+json")
        if config["mediaType"] != config_type or not is_digest(config["digest"]):
            raise ValueError("invalid image config")
        return config["digest"]
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise GateError("invalid_manifest") from error


@dataclass
class Observation:
    reason: str
    image: str | None = None
    container: str | None = None
    health: str = "not_checked"


class Docker:
    def __init__(self, policy, job):
        self.policy = policy
        self.job = job
        config = job / "docker-config"
        config.mkdir()
        self.command = [policy["docker_binary"], "--config", str(config),
                        "--host", policy["docker_host"]]

    def invoke(self, args, reason, *, timeout=7, env=None, lock_fd=None):
        return checked(self.command + args, reason, timeout=timeout, env=env, lock_fd=lock_fd)

    def stage(self, reference, expected):
        self.invoke(["image", "pull", "--platform", PLATFORM, reference],
                    "pull_failed", timeout=120)
        output = self.invoke(["image", "inspect", "--format", "{{json .}}", reference],
                             "image_inspect_failed")
        try:
            image = json.loads(output)
            if not isinstance(image, dict):
                raise ValueError("invalid image inspect")
        except ValueError as error:
            raise GateError("image_inspect_failed", 3) from error
        if image.get("Id") != expected:
            raise GateError("local_image_mismatch", 3)
        if ((image.get("Os"), image.get("Architecture")) != ("linux", "amd64")
                or image.get("Variant") not in (None, "", "v1")):
            raise GateError("image_platform_mismatch", 3)

    def compose(self, args, reference, reason, *, timeout=7, lock_fd=None):
        prefix = ["compose", "--project-name", self.policy["project"],
                  "--project-directory", str(self.job), "--env-file", "/dev/null",
                  "--file", str(self.job / "compose.yaml")]
        return self.invoke(prefix + args, reason, timeout=timeout, env={"GATE_IMAGE": reference}, lock_fd=lock_fd)

    def render(self, reference):
        output = self.compose(["config", "--format", "json"], reference, "compose_config_invalid")
        try:
            project = json.loads(output)
            services = project["services"]
            service = services[self.policy["service"]]
            if (project["name"] != self.policy["project"] or len(services) != 1
                    or service["image"] != reference or service["platform"] != PLATFORM):
                raise ValueError("unexpected rendered service")
        except (ValueError, KeyError, TypeError) as error:
            raise GateError("compose_config_invalid", 3) from error

    def apply(self, reference, lock_fd):
        self.compose(["up", "-d", "--pull", "never", "--no-build", "--no-deps",
                      self.policy["service"]], reference, "compose_failed", timeout=45, lock_fd=lock_fd)

    def inspect(self):
        project = self.policy["project"]
        service = self.policy["service"]
        label = "com.docker.compose."
        try:
            output = self.invoke(["container", "ls", "--all", "--no-trunc", "--quiet",
                                  "--filter", f"label={label}project={project}",
                                  "--filter", f"label={label}service={service}"],
                                 "container_inspect_failed")
            ids = output.decode("ascii").split()
            if len(ids) != 1:
                return Observation("container_count")
            container = ids[0]
            if not (len(container) == 64 and all(c in "0123456789abcdef" for c in container)):
                raise ValueError("invalid container ID")
            output = self.invoke(["container", "inspect", "--format", "{{json .}}", container],
                                 "container_inspect_failed")
            item = json.loads(output)
            image = item["Image"]
            labels = item["Config"]["Labels"]
            if (item["Id"] != container or not is_digest(image)
                    or labels[f"{label}project"] != project or labels[f"{label}service"] != service
                    or str(labels.get(f"{label}oneoff", "")).lower() == "true"
                    or type(item["State"]["Running"]) is not bool):
                raise ValueError("unexpected container inspect")
            reason = "running" if item["State"]["Running"] else "container_not_running"
            return Observation(reason, image, container)
        except (GateError, ValueError, KeyError, TypeError):
            return Observation("container_inspect_failed")

    def observe(self, expected):
        first = self.inspect()
        if first.reason != "running":
            return first
        if first.image != expected:
            first.reason = "runtime_image_mismatch"
            return first
        deadline = time.monotonic() + self.policy["health_timeout_ms"] / 1000
        healthy = False
        while (remaining := deadline - time.monotonic()) > 0:
            seconds = min(1, remaining)
            args = ["--max-filesize", "65536", "--output", "/dev/null", "--write-out", "%{http_code}"]
            try:
                answer = checked(http(self.policy["health_url"], args, seconds),
                                 "unhealthy", timeout=seconds + 0.25)
                if answer == b"200" and time.monotonic() <= deadline:
                    healthy = True
                    break
            except GateError:
                pass
            time.sleep(max(0, min(0.25, deadline - time.monotonic())))
        final = self.inspect()
        if final.reason != "running":
            return final
        if final.container != first.container or final.image != first.image:
            final.reason = "runtime_changed"
            return final
        final.health = "passed" if healthy else "failed"
        final.reason = "runtime_verified" if healthy else "unhealthy"
        return final
