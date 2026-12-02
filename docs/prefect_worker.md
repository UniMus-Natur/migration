# Prefect Runbook (K8s Dev Worker)

This runbook describes the current Prefect workflow for rapid in-cluster development.

## Current Model

- `prefect-server` runs inside the namespace and exposes API/UI on port `4200`.
- `prefect-dev-worker` runs as a long-lived worker pod using work pool `dev-process` (`process` type).
- Deployments in `prefect.yaml` run `git_clone` on each flow run, so code is pulled from Git (branch `dev`) instead of baked `/app` source.

This means you do **not** need to rebuild the image for normal code changes; commit and push is enough.

## Required Components

1. Helm release with Prefect enabled and secret injection configured.
2. A `dev-process` work pool in Prefect.
3. Valid Oracle credentials in `secrets.existingSecret` (e.g. `specify-secret`).
4. **S3 report uploads:** Flows such as **Migrate Users** and **Migrate MUSIT Actors** only write `report.json` when **`S3_BUCKET`** is set (plus S3/MinIO credentials). Reports use **`S3_MIGRATION_REPORTS_PREFIX`** (default `migration-reports`), not **`S3_PREFIX`** / `oracle-schema`. If `S3_BUCKET` is absent, runs succeed but **`report_uploaded`** is **`false`** — see [Migration reports on S3](migration_s3_reports.md#troubleshooting-nothing-appeared-in-the-bucket).
5. Migration image containing runtime dependencies:
   - `prefect`
   - `python-oracledb` with Oracle Instant Client for thick mode

## Helm Configuration Notes

In `charts/unimus-specify/staging.values.yaml`:

- `prefect.server.enabled: true`
- `prefect.server.persistence.enabled: true` with `subPath: Prefect` on the shared RWX claim (same claim as MariaDB `subPath: MariaDB` and Specify `subPath: Specify`). This is Prefect's SQLite home (`PREFECT_HOME=/root/.prefect`). Without it, a server restart wipes deployments, the work pool, and run history.
- `prefect.devWorker.enabled: true`
- `prefect.devWorker.workPool: "dev-process"`
- `prefect.devWorker.image.*` points to your migration image tag.
- `prefect.devWorker.resources.limits.memory`: long specimen migrations (Django + Oracle + media uploads) need more than **1Gi**. Staging uses **4Gi** (namespace quota is **32G** with ~25Gi already allocated; **8Gi** cannot schedule). Limit/request ratio must be ≤ **2:1**.
- `prefect.devWorker.mediaSpool`: in-transit originals on the shared RWX claim (`subPath: MediaSpool`, mounted at `/var/unimus/media-spool`). The backfill deletes leftover `musit-media-*` files there when a run starts, and deletes each file after the asset server accepts it. Without the claim, downloads land on the container filesystem.
- `secrets.existingSecret` (and `specify7.secrets.existingSecret`) point to the env secret with Oracle and Prefect vars.

Helm release is **`specify7`** in namespace **`unimus-ns12130k`** (context **`nird`**). See [Kubernetes Deployment](kubernetes_deployment.md).

## Daily Dev Loop

1. Start API access (pins `--context=nird` and sets `PREFECT_API_URL`):

```bash
source scripts/port-forward.sh prefect
```

Equivalent hand-rolled forward:

```bash
kubectl --context=nird -n unimus-ns12130k port-forward svc/specify7-prefect-server 4200:4200
export PREFECT_API_URL=http://127.0.0.1:4200/api
```

2. Commit and push code changes to `dev` (the branch configured in `prefect.yaml`).

3. Register/update deployment:

```bash
prefect deploy --all
```

**Non-interactive deploys:** This repo includes a root [`prefect.toml`](../prefect.toml) with `[cli] prompt = false`, so Prefect loads **`PREFECT_CLI_PROMPT=false`** when your shell’s current working directory is the project root (see `prefect config view`). You should not get per-deployment confirmation prompts. If you run Prefect from elsewhere, either `cd` into the repo first, use an explicit flag, or set the variable for that shell:

```bash
prefect deploy --no-prompt --all
# or
PREFECT_CLI_PROMPT=false prefect deploy --all
```

To persist the setting in a **Prefect profile** instead of `prefect.toml`, use `prefect config set PREFECT_CLI_PROMPT=false` (writes to the active profile; see [Settings and profiles](https://docs.prefect.io/v3/concepts/settings-and-profiles)).

4. Run PROD connectivity check (Oracle + S3 preflight):

```bash
prefect deployment run "Infrastructure Prod Check/infrastructure-prod-check-dev"
```

Optional: run Oracle schema snapshot export (uploads JSON/CSV to S3):

```bash
prefect deployment run "Oracle Schema Snapshot/oracle-schema-snapshot-dev"
```

Schema snapshot artifacts include `schema_catalog.json`, CSV extracts, and `schema.dbml`.

Optional: sync Specify hierarchy from YAML (post-bootstrap, idempotent; default is dry run):

```bash
prefect deployment run "Sync Specify structure/sync-specify-structure-dev" --param dry_run=false
```

See [Specify structure sync](sync_specify_structure.md) for the YAML format and recorded outcomes.

Optional: migrate MUSIT **`ACTOR`** + **`PERSON_NAME`** into Specify **`Agent`** (Phase 1.1; default is dry run):

```bash
prefect deployment run "Migrate MUSIT Actors/migrate-musit-agents-dev"
```

See [MUSIT collection agents migration](migrate_musit_agents.md) for parameters and scope.

Import actors, detail fields, and name variants in **one** run (preferred after a clean agent wipe; default is dry run):

```bash
prefect deployment run "Migrate MUSIT Actors Full/migrate-musit-agents-full-dev" \
  -p dry_run=false
```

Optional: fill **`AgentVariant`** from alternate MUSIT **`PERSON_NAME`** rows (Phase 1.1b; requires agents already migrated; default is dry run):

```bash
prefect deployment run "Migrate MUSIT Agent Variants/migrate-musit-agent-variants-dev"
```

See [MUSIT agent name variants](migrate_musit_agent_variants.md).

Optional: fill remaining MUSIT **`ACTOR`** person-module fields (URL note / Wikidata, address, dates from note tags, …) onto existing Agents (Phase 1.1c; default is dry run):

```bash
prefect deployment run "Migrate MUSIT Agent Details/migrate-musit-agent-details-dev"
```

See [MUSIT agent details fill-in](migrate_musit_agent_details.md).

Optional: migrate application users from Oracle `USD_METADATA` into Specify **`SpecifyUser`** + **`Agent`** (Phase 1.4; default is dry run):

```bash
prefect deployment run "Migrate Users/migrate-users-dev" --param dry_run=false
```

See [User migration report](user_migration_report.md) for the report format and recorded outcomes.

Vascular herbarium loads (Phase 2) share `flows/migrate_oslo_vascular.py`. The Specify collection must already exist (`sync-specify-structure-dev` against `config/specify_structure/unimus_natur.yaml`). Default is `dry_run=true`. Oslo uploads media (`skip_media=false`); the other deployments default `skip_media=true`.

| Deployment | MUSIT filter | Specify collection |
|---|---|---|
| `Migrate Oslo Vascular Plants/migrate-oslo-vascular-dev` | `O` / `V` | `O-V` |
| `Migrate NTNU Vascular Plants/migrate-ntnu-vascular-dev` | `TRH` / `V` | `TRH-V` |
| `Migrate Bergen Nordic Vascular Plants/migrate-bergen-nordic-vascular-dev` | `BG` / `S`, catalog number below 2000000 (null counts as Nordic) | `BG-S` |
| `Migrate Bergen Global Vascular Plants/migrate-bergen-global-vascular-dev` | `BG` / `S`, catalog number at or above 2000000 | `BG-G` |
| `Migrate Tromso Vascular Plants/migrate-tromso-vascular-dev` | `TROM` / `V` | `TROM-V` |
| `Migrate Agder Vascular Plants/migrate-agder-vascular-dev` | `KMN` / `V` | `KMN-V` |
| `Migrate Stavanger Vascular Plants/migrate-stavanger-vascular-dev` | `SVG` / `V` | `SVG-V` |
| `Migrate Tromso Garden Herbarium/migrate-tromso-garden-dev` | `V` / `H` (catalog `V-H-…`; garden herbarium, not `TROM`/`V`) | `TROM-V-H` |
| `Migrate NHMO Entomology/migrate-nhmo-entomology-dev` | `MUSIT_ZOOLOGI_ENTOMOLOGI` parent object 9 (NHMO/ENT; no institution/collection view) | `NHMO-ENT` |

```bash
prefect deployment run "Migrate NTNU Vascular Plants/migrate-ntnu-vascular-dev" \
  -p oracle_env=PROD -p dry_run=false -p limit=100 -p skip_media=true
```

5. Inspect results:

```bash
prefect flow-run ls
prefect flow-run logs <FLOW_RUN_ID>
kubectl logs -f -l component=prefect-dev-worker
```

## Known Oracle Failure Patterns

- `DPY-6005 ... [Errno 111] Connection refused`  
  Network path or listener is not reachable from the cluster.

- `DPY-6001 ... service is not registered (ORA-12514-like)`  
  Host/port are reachable, but `ORACLE_*_SERVICE` is wrong for that listener.

- `DPY-3001 ... only supported in thick mode`  
  Server requires native network encryption/integrity; thick mode is required.

- `DPI-1047 ... cannot locate libclntsh.so`  
  Oracle Instant Client library is missing/invisible in image or stale image tag is still running.

- `S3 upload errors`  
  Verify `S3_BUCKET`, credentials, endpoint/region, and path-style settings in your secret.
  For MinIO/proxy setups with `XAmzContentSHA256Mismatch`, set `S3_PAYLOAD_SIGNING_ENABLED=false`.

- `git_clone` failed with `could not read Username for 'https://github.com'` / exit 128  
  This is **not** a migration code bug and usually **not** a GitHub outage. The worker clones `https://github.com/UniMus-Natur/migration.git` (branch `dev`, with `specify7` submodule) on every flow run. Anonymous HTTPS from cluster egress IPs often hits GitHub rate limits; Git then tries to prompt for credentials and fails in a non-interactive pod (`No such device or address`).  
  **Fix:** ensure `GITHUB_TOKEN` (read-only PAT, `public_repo` scope) is set in `specify-secret` on the prefect-dev-worker. `prefect.yaml` rewrites `https://github.com/` URLs to use it before `git_clone` (including the `specify7` submodule). Then `prefect deploy --all` and retry.

- `Process exited with status code -9` / `SIGKILL` / memory allocation message  
  The dev worker pod hit its cgroup memory limit (check `kubectl describe pod -l component=prefect-dev-worker` → Limits). Raise `prefect.devWorker.resources.limits.memory` in Helm and restart the deployment.

## Sync staging DB → test (SSH tunnel)

Flow: **Sync Specify DB to Test** / `sync-specify-db-to-test-dev`.

Streams a full logical dump of the in-cluster staging MariaDB into the test database through an SSH LocalForward on the prefect-dev-worker. **Hard-fails** unless SHA-256 fingerprints of `information_schema.COLUMNS` for the app schema match, unless you pass `force=true` (intentional wipe-and-replace when the target was bootstrapped with different DDL). After a live restore, fingerprints must still match. `spversion` is logged for diagnostics but not required on the target (empty cloud DBs are OK).

Dump omits `CREATE DATABASE` so source/target schema names may differ (e.g. staging `specify` → cloud `norway`); the restore client selects `TEST_DB_NAME`. The test DB user needs `ALL` on that schema only (not global `CREATE DATABASE`).

Does **not** copy S3 attachments, Redis, or Oracle. Default `dry_run=true`, `force=false`.

### Setup

1. Rebuild the migration image so it includes `openssh-client` (see root `Dockerfile`), roll the prefect-dev-worker.
2. Create a key secret and enable the Helm mount:

```bash
kubectl create secret generic specify-test-db-ssh --from-file=id_ed25519=./id_ed25519
```

In Helm values (`prefect.devWorker`):

```yaml
sshKeySecret: "specify-test-db-ssh"
sshKeySecretKey: "id_ed25519"
sshKeyMountPath: "/var/secrets/test-db-ssh"
```

3. Put bastion + test DB settings in `specify-secret` (see `example.env` section *Sync staging Specify DB → test*). The chart sets `TEST_DB_SSH_PRIVATE_KEY_PATH` when `sshKeySecret` is set.
4. Test DB user needs privileges to replace objects in `TEST_DB_NAME` (`DROP`/`CREATE` table, routines, etc.).

### Run

```bash
prefect deployment run "Sync Specify DB to Test/sync-specify-db-to-test-dev" -p dry_run=true
# first sync when test DDL differs from staging (empty Django bootstrap, etc.):
prefect deployment run "Sync Specify DB to Test/sync-specify-db-to-test-dev" \
  -p dry_run=false -p force=true
# later syncs once fingerprints already match:
prefect deployment run "Sync Specify DB to Test/sync-specify-db-to-test-dev" -p dry_run=false
```

## Normalize Feide provider key (staging + test)

Flow: **Normalize Feide Provider Key** / `normalize-feide-provider-key-dev`.

Renames `spuserexternalid.provider` from lowercase `feide` (any non-canonical casing) to **`Feide`** on both staging and test. If both casings exist for the same `providerid`, keeps `Feide` and deletes the duplicate. Aligns DB rows with Helm `specify7.specify.oauth.providers.Feide`. Default `dry_run=true`.

```bash
prefect deployment run "Normalize Feide Provider Key/normalize-feide-provider-key-dev" -p dry_run=true
prefect deployment run "Normalize Feide Provider Key/normalize-feide-provider-key-dev" -p dry_run=false
```

Run this (and Helm-upgrade staging so `OAUTH_LOGIN_PROVIDERS` uses the `Feide` key) **before** `sync-users-test-to-staging` when fixing the casing discrepancy.

## Sync users test → staging (SSH tunnel)

Flow: **Sync Users Test to Staging** / `sync-users-test-to-staging-dev`.

Selectively copies Specify users that exist on **test** into **staging** (same bastion tunnel as the DB sync). For each user it brings across the linked **Agent**, **`spuserexternalid`** (Feide SSO), and optionally **`spuserpolicy` / `spuserrole`** plus shared Sp6 group principals. Match key is `SpecifyUser.Name`. Users already on staging are skipped (SSO rows can still be backfilled when `update_existing_sso=true`).

Use this **before** a full `sync-specify-db-to-test` when accounts were created on test and should not be lost.

Requires the same `TEST_DB_*` / SSH setup as the full DB sync. Default `dry_run=true`.

```bash
prefect deployment run "Sync Users Test to Staging/sync-users-test-to-staging-dev" -p dry_run=true
# live pull of everyone only on test:
prefect deployment run "Sync Users Test to Staging/sync-users-test-to-staging-dev" -p dry_run=false
# or a named subset:
prefect deployment run "Sync Users Test to Staging/sync-users-test-to-staging-dev" \
  -p dry_run=false -p 'usernames=["alice","bob"]'
```

## Practical Tips

- Use explicit image tags (not only `latest`) for reproducibility.
- Keep `prefect.yaml` pull branch aligned with your active branch.
- If runs are stuck in `Scheduled`, verify worker health and in-namespace connectivity to `prefect-server:4200`.
