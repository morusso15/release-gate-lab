# Verification report

## Real Docker rehearsal

The owner followed the guide with assistance on a fresh Debian 13.8 amd64 guest. The guest had 2 GiB RAM, no virtual NIC, Docker Engine 29.10.2, Compose 5.8.1 and a private loopback registry. A separate Unix account published the fixtures. The owner handled operator and approver actions.

- A signed v1 approval deployed the exact image and passed an independent Docker and HTTP check.
- Publishing v2, submitting it unsigned and changing signed bytes each left v1's container and image IDs unchanged.
- An exact signed v2 approval deployed the expected image. Independent Docker inspection matched the receipt's container ID and config digest, and HTTP returned healthy v2.
- Replaying the exact v2 approval was refused and left the v2 IDs unchanged. The ledger ended at sequence 2 without an unresolved request.
- Targeted Compose teardown removed the application container and project network. Default networks and the listed images and volumes were unchanged.

The first rollout attempt failed closed. Docker's containerd image store reported a manifest digest where this project expects the config digest. There was no container and the ledger stayed at zero. The successful run used rootless Docker with its classic image store. See the [learner guide](learner-guide.md) for the compatibility check.

## Earlier lab evidence

Python and Rust each passed live approval, exact-image verification, replay rejection, and rollback with a fresh higher-sequence approval. The isolated recovery exercise covered interrupted deployments, unhealthy or stopped workloads, and SQLite restore. The final integrity check passed and the clone ended healthy without an unresolved request.

## Paired benchmark

The completed run recorded 460 correct outcomes in 460 trials, with 50 read pairs for each workload and 30 warm rollout pairs.

| Workload | Python median | Rust median |
| --- | ---: | ---: |
| Status | 52.57 ms | 1.93 ms |
| Validate approval | 58.55 ms | 6.97 ms |
| Reject invalid approval | 64.13 ms | 10.47 ms |
| Reject replay | 64.42 ms | 11.03 ms |
| Warm rollout | 10,707.37 ms | 10,654.87 ms |

Docker apply took about 98% of warm rollout wall time. The 52.50 ms (0.49%) median difference fell below the 15% and 100 ms switch threshold, so Python remains the demo default. The run used seed 271126 and Rust 1.90.0. Cold rollout was unmeasured, and start/end host load readings are unconfirmed. See the [benchmark procedure](../bench/README.md).

## Fixture coverage

The Python fixture entry points cover 13 integration checks and 4 recovery checks with simulated Docker, real OpenSSH signatures and SQLite.
