# Local CVAT Community pilot

Installed and exercised locally on 2026-11-08: **CVAT Community 2.82.0**,
source tag `v2.82.0`, commit `02bd74fde78e00f770b7dfc3c33761ad9ab00095`.
The ignored source checkout is `.toolchain/cvat/source/`. The adapted Compose
file is `compose.local.json`; image references are pinned to the seven actual
pulled repository digests in [`version.json`](version.json). The upstream MIT
notice is retained in [`UPSTREAM_LICENSE.txt`](UPSTREAM_LICENSE.txt).

The runtime is the existing **Ubuntu-24.04 WSL2** distribution with Ubuntu's
open-source **Docker Engine 29.1.3** and **Compose 2.40.3** packages. These tools
are independent of Docker Desktop. No Docker Desktop subscription, CVAT Online,
Enterprise feature, paid annotation, cloud storage, GPU device, NVIDIA runtime
or serverless model is required by this configuration.

## Start, review and stop

From `C:\Al Ain Traffic Data Collection`:

```powershell
.\scripts\start-cvat.ps1
# First install, or when deliberately fetching the same pinned digests:
.\scripts\start-cvat.ps1 -Pull
.\scripts\stop-cvat.ps1
```

The annotation UI is **http://localhost:8080**. Only `127.0.0.1:8080` is published;
the administrative Traefik dashboard and internal database/cache ports are not
published. This is a local pilot, with no remote-access deployment configured.
Use the generated local review login in the ignored file
`C:\Al Ain Traffic Data Collection\.toolchain\cvat\review-login.json`.
The password is not stored in source code, docs, test reports or this page.
The local database password is separately generated in ignored
`.toolchain/cvat/local.env`. Start/stop does not regenerate existing secrets.
Creating this local review account was a setup action; subsequent starts retain
the account in the CVAT database volume.

The startup script maintains one hidden, task-owned WSL foreground `sleep`
process because systemd services alone do not prevent WSL idle shutdown. Its
PID, creation time and distribution are recorded privately; stop validates
these before stopping that process. No global WSL settings or unrelated Windows
services are changed. After a Windows restart, rerun `start-cvat.ps1`.

Startup requests containers, not immediate readiness. Initial migrations,
static files, API startup and OPA policy download take time; the UI can load
before authenticated API operations are ready. Check `/api/server/about` and
an authenticated project operation before starting an annotation session.
Initial transient 502 responses during startup are expected. Persistent errors
require the scoped `alain-cvat` logs, not restarting the traffic application.

Stop only stops the `alain-cvat` Compose project and its owned WSL anchor.
It retains all named volumes. No destructive `down --volumes` or cleanup
command is part of the supplied workflow. A separate backup/restore procedure
must be validated before storing approved project footage. The verified pilot
stop/start retained project 1 and its synthetic track; that test is not a
disaster recovery or export-restore test.

## Isolation and resource policy

The CVAT database, media, keys, logs and caches use `alain-cvat_*` Docker volumes
inside WSL. They are separate from the traffic application's Windows PostgreSQL
and private training dataset directory. No host media directory is mounted.
The only host binding is Docker's local socket for the upstream routing model.
Images and source are fetched during setup; no source media is fetched from
the web. CVAT analytics, the analytics service stack, serverless inference and
Traefik anonymous usage/version checks are disabled in the pilot configuration.

There are twelve containers: PostgreSQL, Redis, Kvrocks, OPA, server, UI,
Traefik and five worker services (utilities, import, export, annotation, chunks).
Backend services use one process each and have local CPU/memory limits; the
server and each worker have a one-CPU cap and 1.5 GiB memory limit. Other services
have 0.5–1 CPU and 256–768 MiB caps. These limits are aggregate ceilings, not
reserved capacity or a guarantee of unaffected live FPS. Stop CVAT or avoid
heavy imports/exports while measuring live CPU inference. Extra parallel workers
are not the default performance improvement.

## License and component inventory

This inventory identifies top-level components and authoritative source notices.
It is not a complete container SBOM or approval of every bundled package. Keep
notices and review transitive components before redistributing a packaged system.

| Component actually used | Top-level license evidence | Notes |
| --- | --- | --- |
| CVAT server/UI 2.82.0 | [MIT source license](https://github.com/cvat-ai/cvat/blob/v2.82.0/LICENSE) | Exact source commit and image digests are pinned. |
| PostgreSQL 15.19, image originally `postgres:15-alpine` | [PostgreSQL license](https://www.postgresql.org/about/licence/) | CVAT-only internal database. |
| Redis 7.2.11 | [BSD source notice for this exact release](https://github.com/redis/redis/blob/7.2.11/COPYING) | Do not infer this release's terms from newer Redis releases. |
| Apache Kvrocks 2.15.0 | [Apache-2.0 source license](https://github.com/apache/kvrocks/blob/v2.15.0/LICENSE) | Persistent queue/cache service. |
| OPA 1.12.2 | [Apache-2.0 source license](https://github.com/open-policy-agent/opa/blob/v1.12.2/LICENSE) | Local authorization policies. |
| Traefik 3.6.25, image originally `traefik:v3.6` | [MIT source notice](https://github.com/traefik/traefik/blob/v3.6/LICENSE.md) | Image digest prevents mutable-tag drift. |
| Docker Engine Ubuntu package 29.1.3 | Installed `/usr/share/doc/docker.io/copyright`, upstream [Moby](https://github.com/moby/moby) | Main engine Apache-2.0; package notice lists additional licenses for bundled files. |
| Compose 2.40.3 | [Apache-2.0 source license](https://github.com/docker/compose/blob/v2.40.3/LICENSE) | CLI package from Ubuntu; no Desktop dependency. |

The CVAT server image reports PyAV 16.0.1 linked with libavcodec 62.11.100,
libavformat 62.3.100 and related FFmpeg libraries. No `ffmpeg` executable was
present on the container PATH. FFmpeg/PyAV and codec build notices need their
own distribution audit; the CVAT MIT notice does not cover all runtime binaries.
The synthetic source video was generated with the existing local FFmpeg only
for the private test and was not added to a training dataset.

## What was actually tested

Evidence remains under ignored `output/vision/annotation-qa/cvat-pilot/`:

- `roundtrip-result.json`: authenticated API created a synthetic project with
  six generic labels, uploaded a generated one-second 320×240 clip, saved a box
  track with eight attributes, and exported native project XML. All eight
  attributes matched exactly on each of the ten exported box locations.
- `native-project-export.xml` / `.zip`: real CVAT native artifacts from that
  synthetic API test. The native label type is `rectangle` in this pinned release.
- `restart-retention-result.json`: stopped and restarted only CVAT; the same
  project and one track with two authored keyframes remained available.
- `blind-import-result.json`: imported the exact engine-generated blind XML
  into a separate synthetic project/task. The same box geometry and two authored
  keyframes remained; previous study class, status, subtype and ambiguity were
  reset. The original synthetic task retained its LV/reviewed decision.
- `installed-images.json`: installed image IDs, repository digests, platform,
  creation time and size; `license-source-check.json` records source retrieval.

The generated scene is a red rectangle on black, not a traffic corpus. Tests
verify service wiring and metadata round-trip mechanics. They do not establish
human annotation quality, vehicle classifier accuracy, throughput on real clips,
training permission, full backup recovery or project readiness. No approved
project footage has been loaded and the live camera remains stopped.

Deployment checks caught and fixed missing upstream supervisor environment
defaults for `SMOKESCREEN_OPTS` and the utility scheduler's empty
`CVAT_REDIS_INMEM_PASSWORD`. The final utility container remained running with
zero restarts and its scheduler and queue worker active. Required supervisor
environment names were checked against the pinned entrypoint; queue/include
values are set by that entrypoint rather than duplicated in Compose.
