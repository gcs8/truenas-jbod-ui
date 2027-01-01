# Operations, logging, and metrics

Use these procedures to update containers, check service health, inspect logs, ship syslog, and monitor Prometheus metrics.

For installation, see [[Quick Start|Quick-Start]]. For service roles, see [[Architecture and Services|Architecture-and-Services]].

## Common commands

| Task | Command or setting |
| --- | --- |
| Check that the main UI process is alive | `curl http://your-docker-host:8080/livez` |
| Read cached readiness and dependency state | `curl http://your-docker-host:8080/healthz` |
| Update a published-image deployment | `docker compose pull && docker compose up -d` |
| Show deployed images | `docker compose images` |
| Follow all service logs | `docker compose logs -f` |
| Disable metrics endpoints | `METRICS_ENABLED=false` |
| Bind history off-host | `HISTORY_BIND_ADDRESS`, plus token mode, a token, and `HISTORY_PUBLIC_ORIGIN`; see [Scrape metrics](#scrape-metrics) |

## Update published images

For an unpinned `latest` deployment:

```bash
docker compose pull
docker compose up -d
```

For a pinned deployment, change `JBOD_UI_IMAGE` in `.env`, then pull and recreate the services:

```dotenv
JBOD_UI_IMAGE=ghcr.io/gcs8/truenas-jbod-ui:v0.22.2
```

```bash
docker compose pull
docker compose up -d
```

Run `docker compose images` to confirm the image in use. To go back to the
previous version, see
[[Rolling back a release|Docker-and-GHCR-Deployment#rolling-back-a-release]].

## Check service health

Use `/livez` for lightweight process health and Docker health checks:

```bash
curl http://your-docker-host:8080/livez
```

Use `/healthz` to inspect cached application readiness and dependency state:

```bash
curl http://your-docker-host:8080/healthz
```

`/healthz` does not force a full inventory refresh. It reports three levels in
`status`, with a one-line `summary` and a `problems` list:

- `ok` (HTTP 200): nothing to act on. Before the first read has finished, the
  summary is `Waiting for the first inventory`. `/healthz` shows the last read
  and never starts one: if no page is open and History doesn't run, look at
  `last_updated` to see how old that read is.
- `degraded` (HTTP 200): the TrueNAS API is unreachable or partial, SSH or BMC
  collection failed, the history service is unavailable or degraded, configured
  backup status files are missing or unreadable (`Backup status unavailable`),
  a backup or offsite target failed, an earlier History is missing, a restore
  was interrupted, or the UI cannot update a file used for automatic host-key
  pinning. Strict checking only needs read access to existing pins. An uptime
  monitor that only checks the HTTP code stays green; alert on `status` if you
  want to hear about these.
- `down` (HTTP 503): a local fault the container cannot operate through: its
  data or logs folder is not writable, or the UI cannot read a configured
  known-hosts file or create a missing one. `curl -f` and uptime checks trip
  on this.

The history probe is cached for 30 seconds after success and 10 seconds after a
failure. An unset `HISTORY_BACKEND_URL` is not probed, and the default
`enclosure-history` name not resolving (history profile off) is not reported; a
custom history host that does not resolve is. The Docker healthcheck for the main UI probes
`/livez`, not `/healthz`, so neither level restarts the container.

The history service and Admin service provide their own `/livez` and `/healthz`
endpoints while running. History `/healthz` answers HTTP 503 with
`status: down` when its database could not be opened or storage stays busy
for `HISTORY_READINESS_BUSY_GRACE_SECONDS` (default 900). Shorter lock waits,
collection failures and cleanup failures are `degraded` with HTTP 200.
Admin `/healthz` is `ok` while the process runs.

When several copies of History use one database, one of them collects. The
others stay `ok`, name that in `detail` and `collector.collector_standby_notice`,
and repeat the collecting copy's last times and readings in their status and
metrics, so the starter alerts follow the readings and not a copy that waits. If
no copy can collect, each one keeps reporting its own failure. See
[Running more than one copy](Troubleshooting.md#running-more-than-one-copy-on-the-same-folder).

## Read local logs

Follow all services:

```bash
docker compose logs -f
```

Follow one service:

```bash
docker compose logs -f enclosure-ui
docker compose logs -f enclosure-history
docker compose logs -f enclosure-admin
```

The default text format is suited to direct terminal use. For a collector that parses JSON, set:

```dotenv
LOG_FORMAT=json
```

## Correlate requests

The UI, history sidecar, and Admin service create a new 32-character lowercase hexadecimal request ID for every inbound HTTP request. The response returns it in `X-Request-ID`.

A caller-provided value never becomes the service's request ID. When valid, it can appear as `parent_request_id`, which lets you follow internal calls across services. Internal clients forward the server-issued ID in `X-Request-ID`.

An API error reply of any service is `{"ok": false, "detail": "...", "request_id": "..."}`, sometimes with extra fields such as `limit`. Quote its `request_id`, which is also in the `X-Request-ID` header, to find the request in the log.

Completion records contain:

- component and release
- request ID and optional parent request ID
- bounded HTTP method
- normalized route template
- response status
- duration
- exception class

They omit raw paths, query strings, bodies, cookies, authorization headers, user and system identifiers, credentials, exception messages, and stack traces. Request IDs are correlation values, not authentication or authorization tokens.

The raw Uvicorn access log is disabled to avoid duplicate records with unnormalized request targets. Uvicorn lifecycle and error logs remain enabled. Performance warnings reuse the same request ID and normalized route. Bounded stage timing remains in the response's `Server-Timing` header.

For an unhandled exception, the service writes an `http_request_error` record at `ERROR` immediately before the completion record. This error record contains the stack trace and the same request ID as the `500` response. The completion record remains free of stack traces.

## Inventory refresh waits

Pressing Refresh while a background refresh is running uses its result, even if the appliance read started before the press. Refresh allows the longer of five seconds and the worker's remaining time, but never more than 300 seconds from the first join. This does not extend the worker's publication deadline.

Refreshes of the same enclosure that arrive while a refresh is reading the appliance share that read, also from other tabs and from History. If the read fails, each of them shows the failure. A refresh asked for after a bay assignment, a Locate light press or a disk inventory sync waits for a read that started after the change.

When a refresh fails, the main page keeps the last known bays. The status line says when they were read, in the browser's time zone:

- Red: a source could not be read, for example `TrueNAS API and SSH couldn't be read.`
- Yellow: the last refresh was incomplete, or no newer inventory has reached the page for three refresh intervals (at least 5 minutes; at the standard settings at most 15).

The same failure makes `/healthz` report `degraded` with HTTP 200, with times in UTC. A host that has not answered since the app started is `degraded` too, with `last_updated` empty. A refresh that only takes longer than usual adds a warning to the page's warnings list and does not change health.

Check `truenas_jbod_ui_inventory_background_snapshot_refreshes_total` alongside the main UI log:

- `outcome="busy", reason="wait-timeout"`: the snapshot worker stopped waiting for a shared source read. The log says `Background snapshot refresh failed (reason=wait-timeout)`. This is not proof of an appliance outage.
- `outcome="failed", reason="trusted-fallback"`: the read was incomplete, so the last known bays were kept. Check the failing source in `/healthz`.
- `outcome="source-unavailable", reason="source-refresh-failed"`: the source worker finished without a bundle. Check the source refresh log for the failure.

History classifies the HTTP response, not these worker labels. An inventory 503 with an integer `Retry-After` remains `source_busy`, including when the joined refresh failed or produced no snapshot. History retries once when the delay is at most five seconds. A timeout waiting for the main UI itself is `source_timeout`.

## History collection failures

When a background history collection pass fails, the history sidecar logs `History collection pass failed` with `event=history_collection_failed` and these fields:

- `failure_stage`: one of `pass_start`, `inventory_read`, `scope_enumeration`, `slot_state_write`, `smart_read`, `metric_write`, `backup`, `retention`, `completion`, or `post_pass_status` (the pass finished but reading its status or row counts afterwards failed)
- `scope_id`: the saved system ID being recorded, when the stage belongs to one system
- `source_error_kind`: for a main-UI request failure, such as `source_timeout` or `source_rejected`
- `sqlite_errorcode`, `sqlite_errorname` and `sqlite_error_class`: for a SQLite error, its numeric code, its name (for example `SQLITE_BUSY`), and `busy_locked`, `full`, `io`, `corrupt` or `other`

The record still omits the exception message, SQL text, file paths and host names.

## Ship logs to syslog

To send container logs to a syslog receiver, create a local Compose override:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
```

Set the receiver in `.env`:

```dotenv
LOG_SYSLOG_ADDRESS=udp://syslog.example.test:514
LOG_SYSLOG_FORMAT=rfc5424micro
LOG_SYSLOG_FACILITY=local0
```

Then start the deployment normally:

```bash
docker compose up -d
```

Docker Compose loads `docker-compose.override.yml` beside the default Compose file.

UDP syslog sends logs without confidentiality, peer authentication, delivery guarantees, or tamper protection. Decide whether those risks are acceptable for the network path. If you have explicitly classified the path as a trusted, isolated logging network and accept the UDP risks, the example can send there directly. Otherwise, send local container logs through a host collector using an authenticated and encrypted transport. Configure that collector's server identity checks, certificates, queue, and retry behavior for your logging system, and keep a local copy until remote delivery is verified.

Adapt the override separately if you run `docker-compose.dev.yml` for source development. Parse and route the received records in your syslog, Splunk, ELK, Graylog, rsyslog, or syslog-ng configuration.

## Scrape metrics

The services expose Prometheus/OpenMetrics endpoints while metrics are enabled:

- main UI: `http://your-docker-host:8080/metrics`
- history sidecar: `http://your-docker-host:8081/metrics`
- Admin service: `http://your-docker-host:8082/metrics`

The history sidecar listens on loopback by default. A non-loopback bind
requires token-authenticated refreshes and one exact browser origin, so set the
four values together or the service exits at startup with
`Configuration error: HISTORY_BIND_ADDRESS is not loopback.` followed by the variables to set:

```dotenv
HISTORY_BIND_ADDRESS=0.0.0.0
HISTORY_REFRESH_AUTH_MODE=token
HISTORY_REFRESH_TOKEN=<a long random string>
HISTORY_PUBLIC_ORIGIN=http://your-docker-host:8081
```

Recreate the service with `docker compose up -d`. Prometheus
scrapes `/metrics` without the token; the token authenticates refresh requests.

Binding a service to `0.0.0.0` makes it reachable on every available interface unless host or network controls restrict it. Review that exposure before enabling the setting.

Exported metrics include:

- Python and process metrics from `prometheus_client`
- HTTP request count, in-flight request, and latency metrics
- build and version information
- history collector state, tracked-slot counts, and collection duration
- TrueNAS middleware call limits and calls in flight
- admin backup inspection and import counts and duration
- scheduled-backup status metrics
- locate-light retired-generation filter saturation rotations

Disable all metrics endpoints with:

```dotenv
METRICS_ENABLED=false
```

Change the endpoint path with:

```dotenv
METRICS_PATH=/metrics
```

### Admin backup metrics

| Metric | Labels | Meaning |
| --- | --- | --- |
| `truenas_jbod_ui_backup_operations_total` | `service`, `operation`, `outcome` | Completed backup inspection and import operations |
| `truenas_jbod_ui_backup_operation_duration_seconds` | `service`, `operation`, `outcome` | Operation duration, including bounded request streaming and private cleanup |

Allowed `operation` values: `inspect`, `import`, or `unknown`. Allowed `outcome` values: `success`, `rejected`, or `error`. Unexpected values use the bounded `unknown` or `error` buckets.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `truenas_jbod_ui_backup_7z_deadline_seconds` | `operation` | Deadline, in seconds, applied to the latest portable 7z create step in this process |
| `truenas_jbod_ui_backup_7z_input_bytes` | `operation` | Staged input bytes of that 7z create step |

The 7z create deadline is 600 seconds or the staged input divided by 512 KiB/s, whichever is longer, with no fixed upper limit. The only `operation` value is `create`. A process that does not serve `/metrics`, such as the scheduled backup job, logs the same values in its `Portable 7z create deadline` line instead.

On the main UI, when backup status files are expected (`SCHEDULED_BACKUP_STATUS_FILE`, a nondefault `BACKUP_ARCHIVE_STATUS_FILE`, or `BACKUP_SCHEDULER_SOCKET`), `truenas_jbod_ui_backup_status_available` reports `1` while all expected status files are readable and valid (requiring boolean `ok` on archive class, target, and grooming records) and `0` when one is missing, unreadable, or invalid. It is omitted when neither file is expected. `/healthz` names which report is missing or unreadable (without exposing file paths) and notes that the first backup may still be due on a new setup.

`truenas_jbod_ui_scheduled_backup_cleanup_error` is `1` when the [[one-shot backup job|Backup-Restore-and-Debug-Bundles#which-old-archives-the-one-shot-runner-removes]] made its latest backup but could not finish cleaning up older ones, and `0` when that worked. `truenas_jbod_ui_scheduled_backup_last_error` stays `0` then, because the backup itself is fine. The metric is omitted when the result is not known, for example when the backup scheduler makes the full backups.

Request IDs never become metric labels. Metric labels also omit paths, archive names, system identifiers, credentials, request content, and exception messages.

### TrueNAS middleware call metrics

The main UI and Admin service report how many middleware calls each has in
flight against each configured TrueNAS system. History reads through the main
UI, so it reports none.

| Metric | Labels | Meaning |
| --- | --- | --- |
| `truenas_jbod_ui_truenas_middleware_call_limit` | `role`, `system_id` | Calls this service may have in flight at once: its share of the appliance's `max_concurrent_calls` |
| `truenas_jbod_ui_truenas_middleware_call_budget` | `role`, `system_id` | The appliance's configured `max_concurrent_calls`, shared by every service |
| `truenas_jbod_ui_truenas_middleware_calls_in_flight` | `role`, `system_id` | Calls this service has in flight now |
| `truenas_jbod_ui_truenas_middleware_calls_in_flight_peak` | `role`, `system_id` | Most calls this service has had in flight at once since it started |

`role` is the service's `APP_SERVICE_ROLE` (`ui`, `history` or `admin`), or
`none` when it is unset. `system_id` is the configured system id. Systems that
point at the same appliance share one limit and report the same values. The
series appear after the service first contacts that system, and a system
removed from the configuration keeps its series until the service restarts.
Each service's peak stays at or below its limit, and from a budget of 3 upward
the limits add up to the budget.

### HTTP request labels

`truenas_jbod_ui_http_requests_total` and `truenas_jbod_ui_http_request_duration_seconds` accept these method labels:

- `GET`
- `HEAD`
- `POST`
- `PUT`
- `PATCH`
- `DELETE`
- `OPTIONS`

Every other method becomes `other`. The route label is the matched route template or `unmatched`. Completion logs use the same bounded method value.

### Locate-light retired-generation filter

The main UI keeps retired crawler lease generations in exact per-bay sets and a
2 MiB boot-local Bloom filter with four keyed bit positions per generation. A
fresh `ISSUE` can be refused by a Bloom collision, but the filter never
authorizes `IDENTIFY` or `CLEAR`. Before the filter rotates, its calculated
false-positive ceiling is one in 1,000,000: the set-bit share to the fourth
power stays below `0.000001`.

`truenas_jbod_ui_led_retired_generation_filter_saturations_total` has no
labels. It increments whenever the filter reaches that ceiling and rotates; the
same fail-closed rotation occurs if its bounded per-bay floor index exceeds
4,096 targets. Rotation clears the filter bits, but every bay represented in
the old filter enters a monotonic per-bay floor. Fresh generations for that bay
then fail closed until the next application boot epoch; active matching cleanup
may still finish. This bounded, conservative floor means rotation never reopens
a retired generation. A new application process creates both a new filter and a
new boot epoch, so delayed `IDENTIFY` calls from the previous process remain
refused.

### History health metrics

These gauges use only the `service` label:

| Metric | Meaning |
| --- | --- |
| `truenas_jbod_ui_history_collection_interval_seconds` | Configured background collection interval |
| `truenas_jbod_ui_history_collector_standby` | 1 while another copy of History collects for the same database, otherwise 0 |
| `truenas_jbod_ui_history_collection_consecutive_failures` | Current consecutive background failure count |
| `truenas_jbod_ui_history_collection_failure_backoff_seconds` | Retry delay after the latest failure |
| `truenas_jbod_ui_history_collection_failure_backoff_max_seconds` | Configured retry-delay limit |
| `truenas_jbod_ui_history_smart_failure_evidence_disks` | Deduplicated disks whose last SMART reading had failure or predictive-failure evidence, also when that reading is old |
| `truenas_jbod_ui_history_max_temperature_celsius` | Maximum disk temperature in the latest complete evidence pass |
| `truenas_jbod_ui_history_smart_evidence_timestamp_seconds` | Completion time of the evidence pass represented by the SMART and temperature gauges |

The collector deduplicates references to the same physical disk. The failed-disk count follows each disk's own last reading and survives a restart (see [Failed disks that cannot be read](History-Maintenance-and-Recovery.md#failed-disks-that-cannot-be-read)). It updates the maximum temperature and the evidence time only after a complete evidence pass. When a pass is partial, it retains the last complete values and timestamp instead of clearing failure evidence.

### Prometheus example

```yaml
scrape_configs:
  - job_name: truenas-jbod-ui
    static_configs:
      - targets:
          - your-docker-host:8080
          - your-docker-host:8082
  - job_name: truenas-jbod-history
    static_configs:
      - targets:
          - your-docker-host:8081
```

## Configure starter alerts

Copy `prometheus/rules/truenas-jbod-ui-alerts-v1.yml` into your Prometheus configuration and review every threshold. Keep the local copy outside the application checkout so updates do not overwrite site policy.

Load the file from `prometheus.yml`:

```yaml
rule_files:
  - /etc/prometheus/rules/truenas-jbod-ui-alerts-v1.yml
```

Add `truenas_jbod_ui_monitor: required` only to services that must remain available. The Admin service is optional and may be stopped or configured with `ADMIN_AUTO_STOP_SECONDS`, so label it `required` only if you intentionally keep it running.

```yaml
scrape_configs:
  - job_name: truenas-jbod-ui
    static_configs:
      - targets:
          - your-docker-host:8080
        labels:
          truenas_jbod_ui_monitor: required
  - job_name: truenas-jbod-history
    static_configs:
      - targets:
          - your-docker-host:8081
        labels:
          truenas_jbod_ui_monitor: required
```

Validate the rules, then reload Prometheus through your normal deployment procedure:

```bash
promtool check rules /etc/prometheus/rules/truenas-jbod-ui-alerts-v1.yml
```

### Routing ownership

The supplied rules use `owner: operator-configure`. Change that value in your local copy to the route name expected by Alertmanager. The application does not choose a paging destination or send notifications.

Route alerts with stable labels such as `owner` and `severity`. Do not add system IDs, enclosure IDs, slots, serials, device names, private addresses, or endpoint labels to notifications.

### Disable or tune a rule

Remove a rule from your local copy to disable it. To tune a rule, change its numeric expression or `for` duration, run `promtool check rules`, and reload Prometheus.

| Alert | Supplied threshold | Review before enabling |
| --- | --- | --- |
| `TrueNASJBODUIServiceUnavailable` | Required target down for 5 minutes | Required targets and expected maintenance duration |
| `TrueNASJBODUIHistoryCollectorStale` | No success for two collection intervals, then 5 minutes | `HISTORY_POLL_INTERVAL_SECONDS`, maintenance windows, and scrape delay |
| `TrueNASJBODUIHistoryCollectionFailures` | Three consecutive failures for 5 minutes | Expected transient API failures and escalation policy |
| `TrueNASJBODUIHistoryBackoffExhausted` | Retry delay reaches `HISTORY_FAILURE_BACKOFF_MAX_SECONDS` for 5 minutes | Backoff setting and escalation policy |
| `TrueNASJBODUISmartFailureEvidence` | One or more disks with SMART failure evidence for 5 minutes | Platform SMART support and response urgency |
| `TrueNASJBODUIHighTemperature` | Maximum observed temperature at or above 55°C for 15 minutes | Vendor limits, airflow, ambient temperature, and normal baseline |

## Import Grafana dashboards

Import the dashboards from `grafana/dashboards/`:

- `TrueNAS JBOD UI - Backend Overview`
- `TrueNAS JBOD UI - History & Data`

They show request performance, service health, collector state, and data freshness. They do not provide per-disk or per-system business metrics beyond the exported series.

The dashboard files refer to a Prometheus datasource named `Prometheus Lab`. Remap the datasource during import if your Grafana instance uses another name.

## Related pages

- [[Docker and GHCR Deployment|Docker-and-GHCR-Deployment]]
- [[Architecture and Services|Architecture-and-Services]]
- [[History and Snapshot Export|History-and-Snapshot-Export]]
- [[Admin UI and System Setup|Admin-UI-and-System-Setup]]
- [[Troubleshooting]]
