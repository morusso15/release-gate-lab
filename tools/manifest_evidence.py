#!/usr/bin/env python3
"""Read exact registry manifest bytes and report the two Docker identities."""

import argparse
import hashlib
import json
import re
import urllib.request
from pathlib import Path

MEDIA = {
    "application/vnd.oci.image.manifest.v1+json": "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json": "application/vnd.docker.container.image.v1+json",
}
DIGEST = r"sha256:[0-9a-f]{64}"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def evidence(port, ref, repository="release-demo"):
    if not 1 <= port <= 65535 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", repository):
        raise ValueError("invalid loopback registry endpoint")
    if not re.fullmatch(rf"(?:{DIGEST}|[A-Za-z0-9_][A-Za-z0-9_.-]{{0,127}})", ref):
        raise ValueError("invalid reference")
    url = f"http://127.0.0.1:{port}/v2/{repository}/manifests/{ref}"
    headers = {"Accept": ", ".join([*MEDIA, "application/vnd.oci.image.index.v1+json",
                                    "application/vnd.docker.distribution.manifest.list.v2+json"])}
    client = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
    with client.open(urllib.request.Request(url, headers=headers), timeout=5) as response:
        content_type = response.headers.get_content_type()
        declared_digest = response.headers.get("Docker-Content-Digest")
        raw = response.read(1048577)
    if len(raw) > 1048576:
        raise ValueError("manifest exceeds 1 MiB")
    manifest_digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    if declared_digest != manifest_digest or (ref.startswith("sha256:") and ref != manifest_digest):
        raise ValueError("manifest digest did not match the response bytes")
    manifest = json.loads(raw)
    if content_type not in MEDIA or "manifests" in manifest:
        raise ValueError(f"unsupported manifest type {content_type}")
    if manifest.get("mediaType", content_type) != content_type or manifest.get("schemaVersion") != 2:
        raise ValueError("invalid manifest")
    config = manifest["config"]
    if config["mediaType"] != MEDIA[content_type] or not re.fullmatch(DIGEST, config["digest"]):
        raise ValueError("invalid config descriptor")
    return {
        "reference": ref,
        "manifest_digest": manifest_digest,
        "media_type": content_type,
        "expected_image_id": config["digest"],
    }, raw


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("reference")
    parser.add_argument("--port", type=int, default=5000)
    parser.add_argument("--repository", default="release-demo")
    parser.add_argument("--raw", type=Path)
    args = parser.parse_args()
    try:
        report, raw = evidence(args.port, args.reference, args.repository)
        if args.raw:
            with args.raw.open("xb") as output:
                output.write(raw)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"manifest evidence failed: {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
