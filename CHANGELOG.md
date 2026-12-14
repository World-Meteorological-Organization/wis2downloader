# WIS2 Downloader Refactor - Progress Log

## 2026-12-11

### Download hardening

- Size limits: `DOWNLOAD_MAX_BYTES` (default 10 GiB, `0` = no limit), tightened to the link's declared `length` + 5% (at least 64 KiB). Checked against the declared length and `Content-Length` before reading, and on decoded bytes while streaming (so compressed bodies cannot inflate past it). Oversized downloads fail with `DownloadTooLargeError`; aborted connections are closed, not reused.
- Embedded content (`properties.content`) is written to disk as it is decoded: gzip is inflated in 1 MiB chunks and stopped once past the declared `size`, so a small payload cannot inflate to gigabytes in worker memory. Limited by `DOWNLOAD_MAX_BYTES` like downloads; invalid content falls back to the link with a fresh hash. `size` (the unencoded size, WNM 1.16) is checked when present but no longer required, and encoding names are case-insensitive (`UTF-8`, as the spec text writes it, is accepted).
- Notifications with embedded content but no link are saved (previously skipped with `MissingDownloadURLError`). With invalid content and no link they fail with `InvalidEmbeddedContentError`; with no name from the `data_id` or URL, `MissingFileNameError`.
- Credentials are sent only over https: a subscription with credentials fails `http://` downloads with `InsecureCredentialsError` (redirects to another scheme or host already drop `Authorization`).
- `DOWNLOAD_MIN_FREE_BYTES` (default 1 GiB): downloads that would leave less free space fail with `InsufficientDiskSpaceError`.
- Integrity: every file is hashed (the notification's method, else sha512) and the hash is recorded in the `by-hash` tracker, so a later notification carrying that hash is not downloaded again. Notifications without `properties.integrity` are saved unverified, logged, and counted with `verified="false"` on `wis2downloader_downloads_total`; `DOWNLOAD_REQUIRE_INTEGRITY=true` skips them (`MissingIntegrityError`). A size different from the declared `length` is logged.
- File names come from the last part of the `data_id` (was the URL basename), so they no longer depend on which cache served the file. Only `A-Za-z0-9._+-` are kept (others become `_`), leading dots are removed and names are cut to 200 characters, extension kept. A missing extension comes from the URL, else from the detected media type; the URL name is used only without a `data_id`.
- A name held by another notification is no longer skipped or overwritten. The file is saved as `<name>.<id>.<ext>` (`<id>` from the `data_id`), identical files are skipped, and `rel=update` replaces only the file saved for the same `data_id` (path kept in the `by-data-id` tracker).
- Download pool keeps up to 32 idle connections per cache (was 1, which logged "Connection pool is full" and reconnected under load); no warning for notifications without a hash to track.
- Celery's per-notification `Task ... received`, `succeeded` and `retry` lines are no longer logged for `download_from_wis2`; failures and HTTP retries are still logged as warnings, and the counts are in the metrics.
- Subscriber: TLS (certificate verified) on any broker port; `GLOBAL_BROKER_TLS=false` turns it off, e.g. for the test broker. Previously only ports 443/8883 used TLS.
- Subscriber flood guard: while Valkey memory use is at or above `QUEUE_MAX_VALKEY_MEMORY_PERCENT` (default 80) of `maxmemory` (`VALKEY_MAXMEMORY`), new notifications are dropped instead of queued, so a backlog cannot fill Valkey and block locks, deduplication and subscription writes. Checked at most once a second; one warning when dropping starts, one info line when it stops. Message size is left to the broker's MQTT limits.
- New metric `wis2downloader_notifications_dropped_total` (labels `broker`, `reason`: `valkey_memory`, `invalid_json`). `notifications_received_total` now also counts dropped messages.
- Download lock: each worker sets a unique token and releases the lock only if it still holds it (compare-and-delete script), so a worker can no longer remove another's lock. The lock lasts at least `DOWNLOAD_MAX_SECONDS` + 120 (`VALKEY_MESSAGE_LOCK` is now a minimum), so it no longer expires mid-download. A copy waiting for the lock retries every 30 s for as long as the lock can last, then sees the dedup result instead of failing after 100 s with `LockAcquisitionError`.
- HTTP retries (429/5xx, up to 5) are counted in the job (`_http_retries`) instead of by Celery, whose counter also includes lock waits; a copy that waited for the lock no longer fails on its first 5xx. The task's Celery `max_retries` is unset; each retry path sets its own limit.
- Subscription manager logs an error at startup for each stored filter that `validate_filter` rejects (stored before validation existed or edited by hand); the subscriptions are kept unchanged.
- Exposure check: a one-shot `preflight` service (`shared/preflight.py`, host network namespace, publishes nothing) runs before every other service, which all wait for it to succeed. It refuses `WIS2DOWNLOADER_BIND_ADDRESS` values that are not IP addresses; `0.0.0.0`/`::` unless `WIS2DOWNLOADER_ALLOW_ALL_INTERFACES=true`; and public addresses (a public bind address, or `0.0.0.0` on a host with a public address on its interfaces, IPv4 only for `0.0.0.0`) unless `WIS2DOWNLOADER_ALLOW_PUBLIC_ADDRESS=true`, for internal networks using public ranges (logged as a warning). It checks the configuration, not the network (port forwarding is not detected).
- Loki and Prometheus are published on 127.0.0.1 only: the Loki log driver pushes to localhost (logs were lost with a non-loopback bind address) and Prometheus has no login. CI compose ports (API, Mosquitto) are bound to 127.0.0.1 too.
- `setup.sh`: `.env` is created owner-only (mode 600, also enforced on reruns); the Grafana password prompt is hidden (`read -s`) and a generated password is no longer printed.
- Valkey runs with `--protected-mode yes` (the image defaults to `no`): with an empty `VALKEY_PASSWORD` it refuses other containers instead of serving them unauthenticated. The CI compose file publishes 6379 on 127.0.0.1 only.
- API responses carry `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a Content-Security-Policy (`script-src 'self'`, no `unsafe-eval`, `frame-ancestors 'none'`; inline styles and `data:` images allowed for Swagger UI). No HSTS until TLS (#44).
- Swagger UI is served by the API from `static/swagger-ui/` (swagger-ui-dist 5.36.0, was 5.11.0 from unpkg) instead of a CDN; the init script moved out of the page so inline scripts can be blocked, and the validator badge request to validator.swagger.io is disabled.
- Downloads fail with `InvalidTargetDirectory` if the target directory resolves outside the data root (e.g. through a symlinked directory); checked before any directory is created.
- API: filters are validated on create and update (`validate_filter` in `shared/filters.py`): same rule checks as the UI (`id`, `order`, `match`, `action`), plus limits of 100 rules, 500 conditions, nesting 10 deep, and `regex` patterns of 500 characters that must compile. Invalid filters get HTTP 400 naming the rule and problem. Request bodies are capped at 1 MiB (HTTP 413).

## 2026-10-05

### Release Process

- One version for all packages and images: `__version__` in `modules/shared/shared/__init__.py` (PEP 440, now `1.0.0b2`); tags are `v<version>`.
- `release.yml` runs on a version tag: checks the tag matches, runs lint/test/security, scans and pushes amd64/arm64 images to GHCR (with SBOM and provenance attestations), and publishes a GitHub Release with `docker-compose.images.yml` (digest-pinned images) and the install bundle `wis2downloader-<version>.tar.gz`. Replaces `publish.yml`.
- Weekly scan of the latest release's published images (`security.yml`, `trivy-release`): fixable HIGH/CRITICAL findings are tracked in one issue (label `release-vulnerabilities`), closed when clean. Not a gate; fixes ship as patch releases.
- Release bundles run the published images (`COMPOSE_FILE` set by `setup.sh`); `update.sh` moves to the newest patch release of the same version line.
- Valkey runs the upstream `valkey/valkey:9.1.2-alpine` image directly (`user: valkey`); `containers/valkey` and the unused `config/redis/redis.conf` removed. Dependabot tracks compose image tags.
- `WIS2DOWNLOADER_UID`/`GID` now set the container user at run time (`user:`) instead of being built into the images.

### UI Preferences

- Language, last view and collapsed sidebar are kept in browser cookies (`wis2_lang`, `wis2_view`, `wis2_nav_mini`), checked against the allowed values on each page load; they survive restarts and updates.
- Cookie pop-up (all six languages): cookies are only stored after Accept (`wis2_consent`). Decline stores nothing, not even the refusal, so the pop-up returns on the next visit; within the visit, a language change carries the preferences in the URL. Nothing is stored server-side, so `STORAGE_SECRET` is removed and the UI container now runs read-only like the backend.

### Build Context

- `.dockerignore` allowlists only what the Dockerfiles copy (keeps `.env`, data and virtualenvs out of the build context; tests and build artifacts excluded).
- UI image has a HEALTHCHECK (static asset); backend and docs images declare `HEALTHCHECK NONE` (backend checks are per service in compose; docs image never runs).

### Documentation

- Docs are no longer built into the UI: the Help item opens the online docs for the UI's version and language in a new tab (`WIS2DOWNLOADER_DOCS_VERSION`, set at release build; `latest` for local builds).
- Versioned docs on GitHub Pages: `/<version>/` and `/latest/` (newest final release; pre-releases until the first final); the root redirects to `latest/`. Published by `release.yml` with `GITHUB_TOKEN` (no `GH_PAT`); built on PRs that change `docs/`.
- Docs build image `containers/docs/Dockerfile` (`make docs`); fixed `build.sh` placing assets differently when the output directory already existed.
- Release-process changes (Compose 2.24+, release bundle download, run-time UID/GID, `update.sh` Updating section) translated into fr/es/ar/zh/ru.
- Fixed: the root docs index page was unstyled (wrong stylesheet path); misnumbered security checklist in the translated admin guides; translated admin and developer guides now use `docker compose` like English.

### Fixes

- API error responses no longer include exception text (CodeQL); details are logged instead.
- UI image: NiceGUI 3.17.1, Debian upgrades and pinned `anyio`/`lxml_html_clean` for CVE fixes; pip removed.

## 2026-09-29

### Subscriptions Saved to File (#15) - COMPLETE

- Subscriptions are written to `subscriptions/subscriptions.json` after every change and at startup; restored from it at startup if Redis has none.
- Credentials in the file are encrypted with `SUBSCRIPTIONS_ENCRYPTION_KEY` (Fernet, generated by `setup.sh`, required); file mode 0600.

### Redis Replaced with Valkey (#26) - COMPLETE

- `valkey/valkey:9.1.2`; service, container, volume, network, env vars (`VALKEY_*`), modules (`valkey_client`, `valkey_metrics`) and docs renamed.
- Celery broker/result URLs stay `redis://` and the client stays `redis-py`: kombu has no Valkey transport yet (celery/kombu#2246).
- Removed unused Sentinel container and `redis.conf`.

### Time and Memory Limits

- Downloads fail with `DownloadTimeoutError` after `DOWNLOAD_MAX_SECONDS` (default 1800). Enforced in the task: Celery time limits are ignored by the threads pool.
- Scheduler tasks: soft/hard Celery time limits of 3000/3600s.
- Memory limits on all services except Redis, overridable via `*_MEMORY_LIMIT` env vars.

### Embedded Content (WNM 1.16)

- Data in `properties.content` (`utf-8`, `base64`, `gzip`) is used instead of downloading from the link. Decoded size must match `content.size`; gzip output is capped at the declared size. Invalid content falls back to the link.

### Preferred Broker

- `QUEUE_DELAY_SECONDS` (per subscriber container, default 0) delays queuing so the preferred broker's copy of a notification wins deduplication; the delayed copy is skipped as `PreviouslyProcessed`. Set it (e.g. 2) on non-preferred brokers.

### Startup Configuration Check

- Each service validates its settings at startup (`shared/config_check.py`) and exits listing every problem; secret values are never echoed.
- No insecure defaults: `default.env` secrets are blank and generated by `setup.sh`, which also fills any missing ones in an existing `.env`. The UI `STORAGE_SECRET` is now required (was a hardcoded fallback).

### Fixes

- Subscribers stopped receiving notifications after reconnecting when the broker had dropped the MQTT session (e.g. after a long outage): they now resubscribe every topic on each connect. Reconnect backoff moved from a `sleep` in the paho network thread to `reconnect_delay_set` (1–120s), and failed reconnect attempts are logged.

- Subscriber restart dropped subscription credentials and queue; they are now restored from Redis.
- Credentials were logged in plain text when publishing subscription commands; they are now redacted.
- Log lines were printed twice where the root logger was also configured.
- `notifications_received_total` and `queue_errors_total` were recorded but not exposed at `/metrics`; now registered.
- Updates (`rel=update`, same `data_id` per WNM 1.8) were skipped as duplicates for `VALKEY_TTL_SECONDS` after the original. Updates now bypass the `data_id` check and are accepted if their `pubtime` is newer than the last processed version (`OutdatedUpdate` otherwise).

### Retention Cleanup Without File Scanning (#16) - COMPLETE

`clean_directory` previously called `getmtime`/`getsize` on every downloaded file every 10 minutes, which does not scale (~3M files at 100k files/day with 30-day retention).

- Files are always saved as `{target}/YYYY/MM/DD/filename`, so the cleaner now lists directories only and deletes whole day directories dated before `(now − retention).date()` (UTC). Unexpired day directories are never opened.
- Empty month/year directories are removed; target directories are kept.
- Runs daily at 00:15 UTC (crontab) instead of every 10 minutes.
- `disk_downloads_bytes` is decremented once per run by the total bytes freed.
- Retention is now per day directory: a file may be kept up to one day beyond `DOWNLOAD_RETENTION_PERIOD`.
- Files outside the `YYYY/MM/DD` layout are no longer deleted by the cleaner.
- Added unit tests: `modules/task_manager/tests/test_clean_directory.py`.

## 2026-02-20

### UI Module: Bug Fixes and Architecture Improvements - COMPLETE

**Bug Fixes:**
- Fixed `show_metadata` failing for records where the CMA GDC omits `channel` fields in links (e.g. Kazakhstan synop record). `show_metadata` now looks up the record directly from `merged_records()` rather than relying on a per-session flat index.
- Fixed `_build_merged_records()` discrepancy detection to also flag records where link sets differ between catalogues.
- Fixed `KeyError: 'datasets'` in `_insert_channel()` when a channel string is a prefix of another (e.g. `cache/a/wis2/centre` and `cache/a/wis2/centre/data/...`). Root cause was overwriting the `children` dict; fixed using `setdefault` for each level independently.
- Fixed catalogue search breaking after `render()` was incorrectly changed to `async def` — synchronous callers in `show_view()` cannot `await` it.
- Fixed confirmation dialog rendering too narrow (292 px). Root cause: `.dialog-confirm` class was on `ui.scroll_area` instead of `ui.card`, and buttons were inside the scroll area.

**Architecture:**
- `merged_records()` and `topic_hierarchy()` are now module-level caches in `data.py`, computed once at the end of `scrape_all()`. Previously `_build_merged_records()` was called on every `merged_records()` invocation.
- Added `get_datasets_for_channel(channel)` — strips trailing `/#`, navigates the topic hierarchy, and recursively collects all datasets from that node and its descendants.
- Removed `state.features` — the module-level `_topic_hierarchy` in `data.py` is now the single source of truth for channel→dataset mapping.
- `AppState` reduced to `selected_topics` only; `features`, `selected_datasets`, and `tree_widget` fields removed.
- Link merging: `_build_merged_records()` unions channel-bearing links from all GDCs onto the primary record, so channel data present in any catalogue is preserved on the merged record.

**New Features:**
- Subscription confirmation dialog: before sending to the subscription manager, a dialog shows the full JSON payload (pretty-printed) with Cancel / Confirm buttons.
- Catalogue dataset filter locks to the selected record and is non-editable when a dataset is selected from search results.
- Custom filters (derived from MQTT link metadata `filters` key) are shown in the right sidebar only when selecting from catalogue search results; hidden in tree view.
- Tree view: single-topic selection enforced via `on_select` (native NiceGUI/Quasar behaviour). Using `on_tick` was rejected as it requires a timer race to reset internal state.
- Tree view: topics sorted alphabetically at every level of the hierarchy.

**Changed Files:**
- `modules/ui/data.py` — added `_merged_records`, `_topic_hierarchy`, `_insert_channel()`, `_collect_datasets()`, `_build_topic_hierarchy()`, `get_datasets_for_channel()`, `topic_hierarchy()`; `scrape_all()` rebuilds both caches on completion
- `modules/ui/views/tree.py` — replaced `put_in_dicc` tree-builder with `_to_tree_nodes()`; switched to `on_select`; alphabetical sorting
- `modules/ui/views/catalogue.py` — removed `state.features` population; pass `dataset_id` to `on_topics_picked`; reverted `render` to `def`
- `modules/ui/views/shared.py` — removed `state.features` from `clean_page`; `on_topics_picked` accepts `dataset_id` param; `show_metadata` looks up from `merged_records()`; added `confirm_subscribe()` dialog
- `modules/ui/main.py` — `AppState` reduced to `selected_topics`
- `modules/ui/assets/base.css` — added `.dialog-scroll` and `.dialog-confirm` sizing rules

---

## 2026-02-02

### Phase 8: Security Hardening - COMPLETE

**Fixed Critical/High Issues:**
- Path traversal in downloaded filename - Added directory traversal check in `wis2.py:379-384`
- MQTT TLS certificate not validated - Using `certifi.where()` in `subscriber.py`
- Redis has no password protection - Added `--requirepass` and `REDIS_PASSWORD` required for all clients
- Flask debug mode enabled in production - Controlled by `FLASK_DEBUG` env var, default false
- Weak default Flask secret key - `FLASK_SECRET_KEY` now required, application fails if missing
- Dynamic hash algorithm selection - Whitelist `ALLOWED_HASH_METHODS` (SHA-256/384/512, SHA3 variants)
- Celery serialization not restricted - JSON-only serialization in `worker.py`
- Exception details exposed - Generic error messages, details logged server-side only

**Security Features Added:**
- Hash algorithm whitelist prevents arbitrary algorithm injection
- Path boundary checks prevent directory traversal attacks
- MQTT TLS validation via certifi CA bundle
- Redis authentication required for all connections
- Atomic file operations prevent partial/corrupt writes

### Phase 9: Production Readiness - COMPLETE

**Fixed Issues:**
- Missing graceful shutdown signal handlers - Added SIGTERM/SIGINT handlers in `manager.py`
- GLOBAL_BROKER_HOST not validated - Application exits with code 1 if not set
- Unsafe nested dictionary access - Using `.get()` chains throughout `wis2.py`
- CONTAINER_DATA_PATH/DATA inconsistency - Standardized on `CONTAINER_DATA_PATH`
- CACHE_EXCLUDE_LIST parsing bug - Fixed with list comprehension
- No Celery result expiration - Added `result_expires = 86400`
- TOCTOU race condition in file write - Atomic temp file + rename pattern
- Missing Docker healthchecks - Added healthchecks for all services in `docker-compose.yaml`
- Subscriber not resubscribing on restart - Added `load_persisted_subscriptions()` in `manager.py`
- Unvalidated environment variable type conversions - Added try/except validation

**Changes:**
- `modules/shared/shared/redis_client.py` - REDIS_PASSWORD now required, fails on startup if missing
- `modules/subscription_manager/subscription_manager/app.py` - FLASK_SECRET_KEY required
- `modules/task_manager/task_manager/worker.py` - JSON-only serialization, result expiration
- `modules/task_manager/task_manager/tasks/wis2.py` - Path traversal checks, hash whitelist, atomic writes
- `modules/subscriber/subscriber/manager.py` - Signal handlers, subscription reload
- `docker-compose.yaml` - Redis password, healthchecks for all services

---

## 2026-01-30

### Infrastructure Simplification - Single Redis Instance

**Removed:**
- Redis Sentinel cluster (3 sentinels)
- Redis replicas (2 replicas)
- Static IP network configuration (172.28.0.0/16)
- Sentinel-specific environment variables (`REDIS_SENTINEL_HOSTS`, `REDIS_PRIMARY_NAME`)
- Celery transport options (`CELERY_BROKER_TRANSPORT_OPTIONS`, `CELERY_RESULT_BACKEND_TRANSPORT_OPTIONS`)
- `/containers/redis-sentinel/` directory

**Changed:**
- `docker-compose.yaml` - Single Redis instance, simplified network
- `default.env` - Direct Redis connection variables
- `modules/shared/shared/redis_client.py` - Removed Sentinel support, direct connection only
- `modules/task_manager/task_manager/worker.py` - Direct Redis URLs
- All documentation updated to reflect single Redis architecture

**Rationale:**
Sentinel was over-engineered for most deployment scenarios. Single Redis provides:
- Simpler configuration and debugging
- Reduced resource usage (5 fewer containers)
- Faster startup time
- Easier local development

---

## 2026-01-27

### Phase 1: Subscriber/Subscription-Manager Separation - COMPLETE

**Problem:** Refactor was left incomplete 2 months ago. Services wouldn't start due to missing imports and undefined variables.

**Fixed:**
- `modules/subscriber/setup.py` - Created with entry point `subscriber_start`
- `modules/subscriber/subscriber/__init__.py` - Added exports
- `modules/subscriber/subscriber/manager.py` - Added `from uuid import uuid4`
- `modules/subscriber/subscriber/command_listener.py` - Added `import os`, uses shared Redis client
- `modules/subscription_manager/subscription_manager/__init__.py` - Removed broken subscriber imports
- `modules/subscription_manager/subscription_manager/app.py` - Fixed delete endpoint, added COMMAND_CHANNEL
- `containers/subscriber/Dockerfile` - Created new Dockerfile for subscriber service
- `docker-compose.yaml` - Updated subscriber-france to use new Dockerfile

### Phase 2: Redis HA Improvements - COMPLETE

**Problem:** Duplicated Redis client code across modules, no single Redis fallback.

**Fixed:**
- `modules/shared/` - Created shared module with `redis_client.py`
- `modules/shared/shared/redis_client.py` - Centralized Redis client with Sentinel support and single Redis fallback
- Updated all modules to import from shared
- Updated all Dockerfiles to install shared module

### Redis Sentinel Failover - COMPLETE

**Problem:** Sentinel failover not working in Docker Compose due to hostname resolution issues causing repeated tilt mode.

**Root Cause:** When a container stops, Docker DNS removes its hostname. Sentinel's `resolve-hostnames yes` caused constant resolution failures and tilt mode re-entry, blocking failover.

**Solution:** Implemented static IPs for all Redis components.

**Changes:**
- `docker-compose.yaml` - Added `redis-net` network with subnet 172.28.0.0/16
  - redis-primary: 172.28.0.10
  - redis-replica-1: 172.28.0.11
  - redis-replica-2: 172.28.0.12
  - redis-sentinel-1: 172.28.0.20
  - redis-sentinel-2: 172.28.0.21
  - redis-sentinel-3: 172.28.0.22
- `containers/redis-sentinel/sentinel.conf` - Uses static IP instead of hostname:
  ```
  sentinel monitor redis-primary 172.28.0.10 6379 2
  sentinel down-after-milliseconds redis-primary 5000
  sentinel failover-timeout redis-primary 60000
  protected-mode no
  ```

**Result:** Failover completes in ~2 seconds.

### Subscriber Reconnection Fix - COMPLETE

**Problem:** After Redis failover, subscriber's command_listener didn't reconnect properly.

**Root Cause:** `pubsub` object created once in `__init__`, connection error handler just slept and continued without recreating pubsub or resubscribing.

**Fix:** Added `_reconnect()` method to `command_listener.py`:
```python
def _reconnect(self):
    """Recreate pubsub and resubscribe after connection failure."""
    try:
        self.pubsub.close()
    except Exception:
        pass
    self.pubsub = self.redis.pubsub(ignore_subscribe_messages=True)
    self.pubsub.subscribe(self.channel)
    LOGGER.info(f"Reconnected and resubscribed to channel: {self.channel}")
```

**Result:** Subscriber auto-reconnects after failover.

---

## 2026-01-28

### Phase 3: Configuration Improvements - COMPLETE

**Fixed:**
- Subscription storage uses Redis only (removed SQLite)
- Cache blacklist made configurable via CACHE_BLACKLIST env var
- Celery worker configuration improved with proper JSON parsing
- Fixed broker/backend transport options JSON defaults

### Phase 4: Download Task Improvements - COMPLETE

**Fixed:**
- Improved file type detection
- Added STATUS_QUEUED constant
- Added centre_id extraction to result dict
- Added dataset field to result
- Added media-type filtering via subscription filters

**Media-type Filtering:**
- Subscriptions can now include `filters.media_types` (list of allowed types)
- Filter is applied early in workflow, before download
- Uses fnmatch for wildcard support (e.g., `application/x-grib*`)

### Phase 5: Metrics Improvements - COMPLETE

**Fixed:**
- All metrics renamed with `wis2_` prefix for consistency:
  - `wis2_notifications_received`
  - `wis2_notifications_skipped`
  - `wis2_downloads_failed`
  - `wis2_downloads_total`
  - `wis2_downloads_bytes_total`
  - `wis2_celery_queue_length`
- Fixed Prometheus multiprocess mode initialization
- Added `multiprocess_mode='livesum'` to Gauge metrics
- Fixed shared volume between celery and subscription-manager containers
- Added Grafana service with auto-provisioned Prometheus/Loki datasources

**Multiprocess Mode Fix:**
- subscription-manager clears `/tmp/prometheus_metrics/` on startup
- celery depends_on subscription-manager for proper startup order
- Both containers share prometheus-metrics-data volume

### Phase 6: Code Quality - COMPLETE

**Fixed:**
- Created centralized logging in `modules/shared/shared/logging.py`
- All modules updated to use `setup_logging()` from shared
- Removed unused imports across all modules
- Removed commented/dead code
- Fixed credential logging security issue (was logging passwords)
- Changed verbose log messages from WARNING to DEBUG

### Phase 7: Documentation - COMPLETE

**Added:**
- Main project `README.adoc` with architecture overview
- `docs/admin-guide.adoc` - Deployment, configuration, monitoring
- `docs/user-guide.adoc` - Subscriptions, filtering, common use cases
- `docs/api-reference.adoc` - REST API documentation
- `docs/developer-guide.adoc` - Architecture, modules, extending
- Module READMEs for shared, subscriber, subscription_manager, task_manager
- Apache 2.0 license to all modules and main repo

**Updated:**
- `openapi.yml` - Complete rewrite with filters, correct schemas, examples
- Wildcard support for media type filtering (fnmatch)
- Fixed WIS2 topic examples (correct centre-id format with ISO2C prefix)

**Cleaned up:**
- Removed duplicate `config/redis-sentinel/sentinel.conf`
- Fixed sentinel.conf permissions
- Fixed CRLF line endings
