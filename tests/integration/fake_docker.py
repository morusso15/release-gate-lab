"""Protocol fixture for Docker arguments, ledger ordering and restart tests."""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

directory = Path(__file__).parent
control = directory / "docker.json"
state = json.loads(control.read_bytes())
assert sys.argv[1::2][:2] == ["--config", "--host"], sys.argv
assert sys.argv[4] == "unix:///tmp/disposable-docker.sock", sys.argv
args = sys.argv[5:]
project = "releasegate"
service = "app"


def emit(value):
    print(json.dumps(value))


if args[:2] == ["image", "pull"]:
    assert args[2:4] == ["--platform", "linux/amd64"], args
    assert args[4].split("@")[1] in state["images"]
    if state.get("pull_delay"):
        time.sleep(state["pull_delay"])
elif args[:2] == ["image", "inspect"]:
    assert args[2:4] == ["--format", "{{json .}}"]
    image = state["images"][args[4].split("@")[1]]
    emit({"Id": image, "Os": "linux", "Architecture": state.get("architecture", "amd64"),
          "Variant": state.get("variant", "")})
elif args[0] == "compose":
    assert args[1:4] == ["--project-name", project, "--project-directory"], args
    assert args[5:8] == ["--env-file", "/dev/null", "--file"], args
    assert Path(args[8]).parent == Path(args[4]), args
    image = os.environ["GATE_IMAGE"]
    candidate = image.split("@")[1]
    if args[9:] == ["config", "--format", "json"]:
        emit({"name": project, "services": {service: {"image": image, "platform": "linux/amd64"}}})
    else:
        assert args[9:] == ["up", "-d", "--pull", "never", "--no-build", "--no-deps", service], args
        with sqlite3.connect(directory / "state" / "gate.sqlite") as ledger:
            row = ledger.execute("SELECT stage, manifest_digest FROM attempts WHERE resolved = 0").fetchone()
            assert row == ("pending", candidate), row
        state["mutations"] += 1
        state["container"] = f"{state['mutations'] + 1:064x}"
        state["actual_image"] = state.get("force_image", state["images"][candidate])
        temp = control.with_suffix(".new")
        temp.write_text(json.dumps(state))
        temp.replace(control)
        if state.get("pause"):
            deadline = time.monotonic() + 20
            while not (directory / "release-pause").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
        if state.get("compose_fails"):
            sys.exit(1)
elif args[:2] == ["container", "ls"]:
    assert args[2:] == ["--all", "--no-trunc", "--quiet", "--filter",
                        f"label=com.docker.compose.project={project}", "--filter",
                        f"label=com.docker.compose.service={service}"]
    if state.get("docker_unreachable"):
        sys.exit(1)
    print(state["container"])
    if state.get("extra_container"):
        print("a" * 64)
elif args[:2] == ["container", "inspect"]:
    assert args[2:] == ["--format", "{{json .}}", state["container"]]
    emit({"Id": state["container"], "Image": state["actual_image"],
          "State": {"Running": not state.get("stopped")},
          "Config": {"Labels": {"com.docker.compose.project": project,
                                "com.docker.compose.service": service}}})
else:
    raise AssertionError(args)
