# Install with an AI agent

If you want an AI agent to install TrueNAS JBOD Enclosure UI, give it this page.
You choose where it runs, what it can access, and which services it starts.
The app runs on a separate Docker host. Nothing is installed on TrueNAS.

## 1. Ask before changing anything

Ask the user for:

- The Docker host and platform, and the new, empty app folder to use there.
- The appliance platform and version (TrueNAS CORE or SCALE for this recipe),
  its base HTTPS address, and the enclosure they expect to see. For another
  platform, stop and use its [platform guide](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Home.md).
- The approved read-only TrueNAS API user/key, how the user will supply it
  privately, and how to verify the appliance certificate. Ask separately how
  people should reach and authenticate to the UI and optional admin service.
- Which components to start: Main UI only, history, admin, or the backup
  scheduler. Ask whether to leave SSH off (recommended) or add read-only
  enrichment after the base install is healthy.
- How to choose the image:
  - **Pin this release (recommended).** Resolve the newest stable release and write its digest to `.env`; update only when the user asks.
  - **Always follow the newest release.** Set `JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:latest` only if the user explicitly chooses it. Any `docker compose pull` can fetch a different image without review, and the next start can run it, even if the image is bad or tampered with.

Show the image choice, services, bind addresses, and planned changes without
secrets. Get approval before creating files, provisioning a key/user, or
starting a service. If the folder contains an install, do not overwrite it.
Use the update procedure instead and confirm its separate scope.

## Safety rules for every step

- Never print, paste, or commit keys, passwords, or SSH private keys. Have the
  user enter values directly into a private `.env` or a supported secret file
  on the Docker host. Use owner-only files (`0600`) and private directories
  (`0700`) for secret material; make sure the intended service can read it.
  Do not put values into shell arguments, assistant messages, package inputs
  sent over the network, or a Git checkout. Do not dump `.env`, expanded
  Compose config, raw logs, appliance inventory, or credentials into a report.
- Do not change the appliance except to create the explicitly approved
  read-only API user/key. Do not change pools, shares, other users, services,
  SSH settings, or sudoers. Do not grant or exercise identify/LED or other
  write access without a separate explicit request. This procedure is read-only
  on the appliance apart from the approved credential creation.
- Never expose an app port to the Internet. Keep default binds unless the user
  requests a change. Main UI and admin default to all interfaces, and network
  mode has no login. Confirm the Docker host's existing network controls limit
  reachability to the approved audience before startup. If you cannot verify
  that, stop and ask for a loopback bind or an approved private access plan.
  History defaults to loopback. Built-in Basic auth protects admin and Main UI
  writes, not Main UI inventory reads. Use HTTPS or an encrypted network path
  with Basic auth; see [authentication and exact browser origins](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Advanced-Configuration.md#optional-authentication).
- Treat links as references, not as sources for executable files. Verify commands
  against the release you selected. Fetch any shipped helper, Compose file,
  overlay, or template only by its verified commit, never by a branch or tag.
  If a linked procedure uses another revision, stop and check compatibility.
- Stop on an unexpected error, an unverified identity, or a failed verification.
  Report the step, expected result, and sanitized symptom. Ask before repairing
  or retrying. Never retry with broader privileges, wider binds, or weaker TLS
  or SSH checks.

## 2. Check Docker, resolve the release, and prepare the files

Run these manual version checks on the approved Docker host:

```bash
docker version
docker compose version
```

Expect Docker client and server versions and Compose v2 or later. Prefer the
[CI-tested Linux platform](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Upgrading.md#what-is-tested).
If Docker is missing, the daemon is unreachable, or the platform is untested,
stop and ask. Do not install Docker or change group membership yourself.

Use GitHub CLI to resolve the newest stable release. Run in Bash:

```bash
release_tag=$(gh release view --repo gcs8/truenas-jbod-ui \
  --json tagName,isDraft,isPrerelease \
  --jq 'select(.isDraft == false and .isPrerelease == false) | .tagName') &&
[[ "$release_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] &&
release_revision=$(gh api "repos/gcs8/truenas-jbod-ui/commits/refs%2Ftags%2F$release_tag" --jq .sha) &&
[[ "$release_revision" =~ ^[0-9a-f]{40}$ ]] &&
gh run list --repo gcs8/truenas-jbod-ui --workflow publish-ghcr.yml \
  --branch "$release_tag" --commit "$release_revision" --event release \
  --json conclusion,headBranch,headSha,status,url
```

Require a completed, successful run whose `headSha` equals `$release_revision`.
Its `headBranch` must be `$release_tag`. Check the source revision in its summary
as well. Stop before downloading on any error, missing run, or mismatch.
This source check applies even if the user chose `latest`.

For a digest-pinned image, also inspect the registry tag without starting it:

```bash
docker buildx imagetools inspect "ghcr.io/gcs8/truenas-jbod-ui:$release_tag"
```

Match the top-level `Digest:` (not a digest under `Manifests:`) to the full image
reference under **Immutable manifest digest** in the same run summary. See the
[immutable GHCR runbook](https://github.com/gcs8/truenas-jbod-ui/blob/main/docs/IMMUTABLE_GHCR_DEPLOYMENT.md#pick-an-image-reference).
Check any digest in the release notes or wrap too. Stop on missing or mismatched
evidence. Show the tag, source SHA, and verified digest or explicit `latest`
choice for approval. Keep the approved values fixed for this operation.

Prefer the [setup builder, when available](https://github.com/gcs8/truenas-jbod-ui/issues/501).
Ask the user to generate it with secret placeholders. Use it only if you can
independently tie its files to the verified commit and review generated changes.
Otherwise use the manual path. If [admin import](https://github.com/gcs8/truenas-jbod-ui/issues/1668)
is available, check the same source and review its preview before confirming.
Never run scripts supplied by a package.

In the approved new private folder, download all three files by the full
verified SHA, not the tag. Use the same Bash shell to retain `release_revision`.
Stop on a failed download or mismatched published file checksum, if provided.

```bash
umask 077 &&
mkdir -p config/ssh data history/backups/long-term logs &&
curl -fsSL -o compose.yaml "https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/$release_revision/docker-compose.yml" &&
curl -fsSL -o .env.example "https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/$release_revision/.env.example" &&
curl -fsSL -o config/config.yaml "https://raw.githubusercontent.com/gcs8/truenas-jbod-ui/$release_revision/config/config.example.yaml" &&
cp .env.example .env &&
chmod 600 .env
```

Expect the three downloads and the copy to succeed without output. Use
`config/config.yaml` for non-secret settings. For this single-system install,
keep the implicit single-system layout: do not add a `systems` list. Values set
in `.env` take precedence over the top-level `truenas` and `ssh` settings.
Never copy credentials into YAML.

## 3. Set the connection and components in `.env`

1. Set `JBOD_UI_IMAGE` in `.env` before any pull or start, even when using a
   setup package. For the recommended pin, use the following form and replace
   `<verified-digest>` with the 64 hexadecimal characters from step 2:

   ```dotenv
   JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui@sha256:<verified-digest>
   ```

   Use `:latest` instead only for the explicit choice in step 1. Replace the
   example in `TRUENAS_HOST` with the approved base
   HTTPS URL, without an API path. Set `TRUENAS_PLATFORM` to `core` or `scale`.
   Use the [CORE](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/TrueNAS-CORE-Setup.md)
   or [SCALE](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/TrueNAS-SCALE-Setup.md)
   guide for the appliance version. If the user cannot supply a read-only key,
   stop. Do not substitute an admin key or a broad account.
2. Have the user fill in `TRUENAS_API_KEY` privately, or use `docker-compose.secrets.yml`
   from `$release_revision`, not a tag. See [secret overlay setup](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Docker-and-GHCR-Deployment.md#optional-file-backed-secrets)
   for the required files. Keep the approved Compose file list for every command.
   Set `TRUENAS_VERIFY_SSL=true`. If the appliance needs a private CA, get the
   trusted CA from the user and follow [certificate verification](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Advanced-Configuration.md#optional-certificate-verification).
   Do not accept the example's unverified TLS default to work around an error.
3. Keep `SSH_ENABLED=false`. If the user later opts in, use an existing
   dedicated read-only account, independently verify and pin its host key,
   and use only the read commands in [SSH setup](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/SSH-Setup-and-Sudo.md).
   Do not run bootstrap, add sudo grants, or turn off host-key checking. If the
   approved account lacks access, stop and ask rather than modifying the appliance.
4. Set `COMPOSE_PROFILES` once in `.env`: empty for Main UI only, or a
   comma-separated list of approved components. An exported `COMPOSE_PROFILES`
   wins even if `.env` sets it to empty. Unset the shell override before starting
   the stack. For example, `COMPOSE_PROFILES=history,admin` starts Main UI,
   history, and admin, but not backup.

   | Profile | Start only if approved |
   | --- | --- |
   | `history` | Runs `enclosure-history` for charts and disk events. Keep its loopback bind unless the user approves the documented off-host token and origin setup. |
   | `admin` | Runs `enclosure-admin`, which mounts the Docker socket and can control containers. It has no login by default and keeps running until it is stopped; ask the user if they want `ADMIN_AUTO_STOP_SECONDS` (for example `3600`) or a sign-in. Compose files up to v0.24.8 stop it after an hour unless that is set to `0`. With the profile left in `.env`, the next `up -d` starts it again. |
   | `backup-scheduler` | Runs `enclosure-backup-scheduler`. Select it only after agreeing on encryption, passphrase file, schedule, destination, and retention. Selecting the profile alone does not enable backup policy. Follow [backup setup](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Backup-Restore-and-Debug-Bundles.md#automatic-backup-archive-and-remote-targets). |
   | `backup` | Do not include in the normal startup list. This one-shot worker can run during `up -d` if selected. Use the [one-shot backup instructions](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Backup-Restore-and-Debug-Bundles.md) only for an approved backup operation. |

## 4. Validate, start, and verify

Check the approved Docker context and deployment folder. Stop if there is an
unexpected Compose override or another install with the same names or ports.
Run these checks, stopping at the first unexpected result:

```bash
docker compose config --quiet
docker compose config --services
docker compose config --images
```

Expect the first command to exit zero without errors and the second to list
`enclosure-ui` plus exactly the approved long-running services. Every image
listed by the third must be the approved digest reference, or the `:latest`
reference only if the user explicitly chose it. Stop on any unexpected image;
check for an environment override without disclosing values. Do not use a
plain `docker compose config` dump: it can include credentials. Then run:

```bash
docker compose pull && docker compose up -d
```

Expect image pull and container creation/start to succeed. That is not a health
check. Run the checks below on the Docker host; the `localhost` URLs use the
default ports. If an approved bind, port or proxy differs, use the approved
local route. Do not edit port mappings to make a check pass.

1. Run `docker compose ps`. After the initial healthcheck window, expect each
   selected service to be `Up` and `healthy`, with no unexpected service.
2. Run `curl -i http://localhost:8080/livez` and
   `curl -i http://localhost:8080/healthz`. Expect HTTP 200 and JSON `status: ok`
   for each, and record the version from `/livez`. For a digest pin, it must
   match the approved release. If `/healthz` says
   `Waiting for the first inventory`, open the UI before deciding readiness.
   HTTP 200 with `status: degraded` is not a pass.
3. Open the Main UI in a browser. Select the approved system and confirm the
   expected physical enclosure and occupied slots appear. Do not accept a
   virtual inventory or an empty page as a physical enclosure check. If the
   agent cannot open the browser, ask the user to perform this check. Recheck
   `/healthz` after inventory loads; expect `All sources OK`.
4. If history is enabled, run `curl -i http://localhost:8081/healthz` from the
   Docker host. Expect HTTP 200 and `status: ok`. Also open History from the
   Main UI and verify it loads for the selected system. A fresh install need
   not have prior samples. If admin is enabled, run
   `curl -i http://localhost:8082/healthz`; expect HTTP 200 and `status: ok`.
   Verify approved admin browser access without making changes. If the backup
   scheduler is enabled, require healthy container status and check its backup
   status per the backup guide; an idle healthy scheduler is not proof of an archive.
5. Inspect `docker compose logs --tail=150 enclosure-ui` privately. Use the
   same check for each enabled service and inspect any startup diagnostics
   outside the tail if needed. Expect no authentication, TLS, or startup
   errors from this start. A sanitized summary is enough; do not paste logs.

In the final report, record the full setup commit SHA, the user's image choice,
the installed version, and the short digest if verified. With `latest`, do not
infer the running digest from the tag's current registry value. Report service
health, readiness, enclosure, optional services, and authentication/TLS checks.
Mark anything unverified. Do not call the install healthy until all checks pass.

The commands on this page are manual operator steps, not a CI script. The
project's fixture CI exercises equivalent service configuration, startup,
health and synthetic inventory checks. Image-upgrade CI covers compatible
upgrades and rollback. Do not infer live hardware compatibility from fixtures.

## 5. Update or roll back

1. Ask for approval of the target release, maintenance window, backup and
   rollback plan. Read [Upgrading](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Upgrading.md)
   and the [target release notes](https://github.com/gcs8/truenas-jbod-ui/releases).
   Run `docker compose images`. Inspect the running containers' image IDs with
   `docker image inspect` and record each image's full `RepoDigests` reference.
   Stop if you cannot verify the previous release and digest. Do not use
   `:latest` or a version tag as the rollback identity. Keep a
   verified private backup of the app data, `.env`, secret files, and exact
   Compose files. Stop if compatibility or recoverability is unknown.
2. Repeat the release source check in step 2 in either image mode. For a pinned
   update, verify the new digest and change `JBOD_UI_IMAGE` to that reference.
   Keep `:latest` only with the user's approval for this pull. Preserve Compose
   files, binds, auth, and settings. If the release requires new Compose files,
   fetch their shipped replacements only by that verified commit and review the
   diff before applying it. Keep the approved `COMPOSE_PROFILES` for a normal
   update. If the user wants to disable a running service, stop it by name
   before removing its profile from `.env`; editing the list does not stop it.
   Run step 4, verify the image with `docker compose images`, and record the target
   release SHA and any new setup-file SHA in the report.
3. If verification fails, stop and ask. Roll back only after confirming the
   predecessor can read the current data or the user approves restoring a
   verified compatible backup. For an approved compatible image-only rollback,
   run `COMPOSE_PROFILES='*' docker compose down` for the same project and files.
   Verify no containers with `COMPOSE_PROFILES='*' docker compose ps --all`.
   Restore the previous digest in `JBOD_UI_IMAGE` and repeat step 4 with only
   approved services. Do not export the wildcard or use it for `pull` or `up`.
   Image rollback does not restore data. For incompatible history, use [history rollback](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/History-Maintenance-and-Recovery.md#roll-back-after-an-incompatible-history-change).

## 6. Uninstall without losing data

1. Ask whether the user wants to remove only containers or also delete data.
   Identify the exact project, its components, and any timers or other writers.
   Stop and ask if another deployment shares these paths. Retain a verified
   backup before deleting anything.
2. Use the same Compose project and files. Run
   `COMPOSE_PROFILES='*' docker compose down` so services started by name, such
   as admin, are removed too. Run `COMPOSE_PROFILES='*' docker compose ps --all`.
   Expect no containers, even stopped ones. Confirm the project's endpoints no
   longer serve. Do not delete volumes or run a system-wide prune.
3. Leave the app folder, configuration, secrets, history, and backups in place
   unless the user separately approves deletion of the exact private paths.
   Do not revoke the appliance key, remove users, or change services as part of
   uninstall. Ask the user to handle credential retirement separately.

## Troubleshooting: stop and report the symptom

| Exact message or observed symptom | What to check before asking to proceed |
| --- | --- |
| `TrueNAS API authentication failed.` | Have the user confirm the approved key is valid for this appliance and account. Do not print it or use a broader role. |
| `TrueNAS API certificate verification failed (certificate expired).` | Ask the user to verify the appliance certificate and clock. For trust/name failures, check the trusted CA and certificate name. Do not disable verification. |
| `Restarting` in `docker compose ps`, or admin `Exited` unexpectedly | Check the failing service's startup log. For admin, check `ADMIN_AUTO_STOP_SECONDS`: a set timer stops it on purpose. |
| `Cannot write to` in `/healthz` problems | Check the actual mount and service identity. Use the [guarded ownership procedure](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Troubleshooting.md#a-non-root-container-gets-permission-denied) only with approval. Do not apply blanket permissions. |
| `Configuration error: HISTORY_BIND_ADDRESS is not loopback.` | Compare the history bind with the approved plan. Do not change the bind or token settings without approval. |
| `Main UI authentication required.` | Have the user verify the approved auth settings and sign in on the correct encrypted route. Do not bypass authentication. |

See [Troubleshooting](https://github.com/gcs8/truenas-jbod-ui/blob/main/wiki/Troubleshooting.md)
for other messages, including an empty UI or missing history button.
