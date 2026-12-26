#!/usr/bin/env python3
"""Write an unsigned release proposal for a person to review and sign."""

import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("--digest", required=True)
    parser.add_argument("--policy-revision", required=True)
    parser.add_argument("--sequence", type=int, required=True)
    parser.add_argument("--target", default="lab/release-demo")
    parser.add_argument("--repository", default="127.0.0.1:5000/release-demo")
    parser.add_argument("--minutes", type=int, default=20)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    for value in (args.digest, args.policy_revision):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            parser.error("digests must use 64 lowercase hexadecimal characters")
    if not (1 <= args.sequence <= 2**63 - 1 and 1 <= args.minutes <= 30):
        parser.error("use a positive signed 64-bit sequence and a 1–30 minute lifetime")
    now = datetime.now(timezone.utc)
    expires = now + timedelta(minutes=args.minutes)
    approval = {
        "schema_version": 1,
        "request_id": str(uuid4()),
        "target": args.target,
        "repository": args.repository,
        "manifest_digest": args.digest,
        "platform": "linux/amd64",
        "sequence": args.sequence,
        "issued_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policy_revision": args.policy_revision,
    }
    with args.output.open("x", encoding="utf-8") as file:
        json.dump(approval, file, indent=2)
        file.write("\n")


if __name__ == "__main__":
    main()
