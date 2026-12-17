import base64
from celery.exceptions import MaxRetriesExceededError, Retry
from celery.utils.log import get_task_logger
import datetime as dt
import filecmp
from functools import wraps
import importlib
import ipaddress
import magic
import mimetypes
import os
import re
from pathlib import Path
import shutil
import tempfile
import time
import urllib3
from uuid import uuid4
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib.parse import urlsplit
import zlib

from task_manager.worker import app as app

# Import shared utilities
from shared import get_valkey_client, apply_filters, MatchContext, incr_counter

LOGGER = get_task_logger(__name__)

CONTAINER_DATA_PATH = os.getenv("CONTAINER_DATA_PATH", "/data")  # this needs checking

STATUS_SUCCESS = "SUCCESS"
STATUS_FAILED = "FAILED"
STATUS_SKIPPED = "SKIPPED"
STATUS_PENDING = "PENDING"
STATUS_VALID_CONDITIONS = [STATUS_SUCCESS, STATUS_FAILED, STATUS_SKIPPED, STATUS_PENDING]
try:
    VALKEY_TTL_SECONDS = int(os.getenv("VALKEY_TTL_SECONDS", 3600))
    # Celery time limits are not enforced by the threads pool, so downloads enforce their own
    DOWNLOAD_MAX_SECONDS = int(os.getenv("DOWNLOAD_MAX_SECONDS", 1800))
    # The lock must outlive the longest download: the deadline is checked per chunk and a read may block 60 s more
    LOCK_EXPIRE = max(int(os.getenv("VALKEY_MESSAGE_LOCK", 300)), DOWNLOAD_MAX_SECONDS + 120)
    DOWNLOAD_MAX_BYTES = int(os.getenv("DOWNLOAD_MAX_BYTES", 10 * 1024 ** 3))  # 0 = no limit, default 10 GB
    DOWNLOAD_MIN_FREE_BYTES = int(os.getenv("DOWNLOAD_MIN_FREE_BYTES", 1024 ** 3))  # 1GB
except Exception as e:
    LOGGER.error(f"Error getting environment variables {e}")
    raise e
CACHE_EXCLUDE_LIST = [x.strip() for x in os.getenv("GC_EXCLUDE", "").split(",") if x.strip()]

# A copy waiting for the lock retries this often until the lock could have expired
LOCK_RETRY_SECONDS = 30
# Delete the lock only if this worker still holds it
_RELEASE_LOCK = "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0"


def _release_lock(valkey_client, key: str, token: str) -> None:
    try:
        valkey_client.eval(_RELEASE_LOCK, 1, key, token)
    except Exception as e:
        LOGGER.error("Could not release lock %s: %s", key, e)


ALLOWED_HASH_METHODS = ("sha256", "sha384", "sha512", "sha3_256",
                        "sha3_384", "sha3_512")

RETRYABLE_HTTP_CODES = frozenset({429, 500, 502, 503, 504})
HTTP_MAX_RETRIES = 5

# Opt-in for deployments that download from caches on private networks
DOWNLOAD_ALLOW_PRIVATE_ADDRESSES = os.getenv("DOWNLOAD_ALLOW_PRIVATE_ADDRESSES", "false").lower() == "true"
# Skip notifications without properties.integrity (default); false saves them unverified
DOWNLOAD_REQUIRE_INTEGRITY = os.getenv("DOWNLOAD_REQUIRE_INTEGRITY", "true").lower() != "false"
# Allowance over the declared link length: 5%, at least 64 KiB
_LENGTH_TOLERANCE_MIN = 64 * 1024
# Embedded gzip content is inflated to disk this many bytes at a time
_INFLATE_CHUNK = 1024 * 1024


class BlockedAddressError(Exception):
    """Download host is not a public address (SSRF guard)."""


def _check_public_peer(sock) -> None:
    """Close *sock* and raise BlockedAddressError unless its peer is a public address."""
    ip = ipaddress.ip_address(sock.getpeername()[0])
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if not ip.is_global or ip.is_multicast:
        sock.close()
        raise BlockedAddressError(f"{ip} is not a public address")


class _PublicPeerMixin:
    """Check the peer after connecting, so DNS names, rebinding and redirects are all covered."""

    def _new_conn(self):
        sock = super()._new_conn()
        if not DOWNLOAD_ALLOW_PRIVATE_ADDRESSES:
            _check_public_peer(sock)
        return sock


class _PublicHTTPConnection(_PublicPeerMixin, HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicPeerMixin, HTTPSConnection):
    pass


class _PublicHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


# Keep an idle connection per download thread (worker concurrency is at most 24); the default keeps 1
_pool = urllib3.PoolManager(maxsize=32)
_pool.pool_classes_by_scheme = {"http": _PublicHTTPConnectionPool, "https": _PublicHTTPSConnectionPool}
hash_module = importlib.import_module("hashlib")


def _build_auth_headers(credentials: dict | None) -> dict:
    if not credentials:
        return {}
    if credentials.get("type") == "basic":
        raw = f"{credentials['username']}:{credentials['password']}"
        encoded = base64.b64encode(raw.encode()).decode()
        return {"Authorization": f"Basic {encoded}"}
    if credentials.get("type") == "bearer":
        return {"Authorization": f"Bearer {credentials['token']}"}
    return {}


DOWNLOAD_CHUNK_SIZE = int(os.getenv("DOWNLOAD_CHUNK_SIZE", str(64 * 1024)))  # 64 KB per chunk
_PROGRESS_LOG_INTERVAL = 1 * 1024 * 1024  # log a progress line every 50 MB


TRACKER = "wis2:notifications:data:tracker"

mimetypes.add_type('application/bufr', '.bufr')
mimetypes.add_type('application/grib', '.grib')

DEFAULT_ACCEPTED_MEDIA_TYPES = [
    'image/gif', 'image/jpeg', 'image/png', 'image/tiff',
    'application/pdf', 'application/postscript',
    'application/bufr', 'application/grib',
    'application/x-hdf', 'application/x-hdf5', 'application/x-netcdf', 'application/x-netcdf4',
    'text/plain', 'text/html', 'text/xml', 'text/csv', 'text/tab-separated-values',
    'application/octet-stream',
]

DEFAULT_FILTER = {
    "name": "default",
    "rules": [
        {
            "id": "default-media-type",
            "order": 1,
            "match": {"all": [
                {"media_type": {"exists": True}},
                {"media_type": {"not_in": DEFAULT_ACCEPTED_MEDIA_TYPES}},
            ]},
            "action": "reject",
            "reason": "Media type not in default allowed list",
        }
    ]
}


def set_status(key, type, status, pubtime=None, path=None):
    if key in (None, ''):
        return  # e.g. no integrity hash: nothing to track
    if type not in ('by-msg-id', 'by-hash', 'by-data-id'):
        LOGGER.warning(f"Invalid type {type}")
        return
    if status not in STATUS_VALID_CONDITIONS:
        LOGGER.warning(f"Invalid status '{status}' for {key} ({type})")
    tracker_id = f"{TRACKER}:{type}:{key}"
    fields = {'status': status}
    if pubtime:
        fields['pubtime'] = pubtime
    if path:
        fields['path'] = path

    try:
        valkey_client = get_valkey_client()
        valkey_client.hset(tracker_id, mapping=fields)
        valkey_client.expire(tracker_id, VALKEY_TTL_SECONDS)  # Set expiration
    except Exception as e:
        LOGGER.error(f"Valkey error in set_status: {e}")


def get_pubtime(data_id):
    """Return the pubtime of the last successfully processed version of data_id."""
    try:
        value = get_valkey_client().hget(f"{TRACKER}:by-data-id:{data_id}", 'pubtime')
        return value.decode('utf-8') if value else None
    except Exception as e:
        LOGGER.error(f"Valkey error in get_pubtime: {e}")
        return None


def get_saved_path(data_id):
    """Return the path last saved for data_id (kept for VALKEY_TTL_SECONDS)."""
    try:
        value = get_valkey_client().hget(f"{TRACKER}:by-data-id:{data_id}", 'path')
        return value.decode('utf-8') if value else None
    except Exception as e:
        LOGGER.error(f"Valkey error in get_saved_path: {e}")
        return None


def _parse_pubtime(value):
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    # WNM pubtime is UTC
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def _is_newer(pubtime, previous) -> bool:
    """True unless both pubtimes parse and pubtime is not after previous."""
    new, old = _parse_pubtime(pubtime), _parse_pubtime(previous)
    if new is None or old is None:
        return True
    return new > old


def get_status(key, type):
    status = None
    if key in (None, ''):
        LOGGER.warning("No key provided")
        return status
    if type not in ('by-msg-id', 'by-hash', 'by-data-id'):
        LOGGER.warning(f"Invalid type {type}")
        return status

    tracker_id = f"{TRACKER}:{type}:{key}"

    try:
        valkey_client = get_valkey_client()
        if valkey_client.hexists(tracker_id, 'status'):
            status = valkey_client.hget(tracker_id, 'status')
            status = status.decode('utf-8')
            if status not in STATUS_VALID_CONDITIONS:
                LOGGER.warning(f"Invalid status '{status}' for {key}")
    except Exception as e:
        LOGGER.error(f"Valkey error in get_status: {e}")

    return status


def guess_file_type(data):
    mime = magic.from_buffer(data, mime=True)
    if mime == 'application/octet-stream':  # we need to manually guess for BUFR, GRIB, etc
        if len(data) >= 4:
            header = data[0:4].decode('utf-8', errors='ignore')
            if header == 'BUFR':
                mime = 'application/bufr'
            elif header == 'GRIB':
                mime = 'application/grib'
    ext = mimetypes.guess_extension(mime)
    return mime, ext


def _inflate(data: bytes):
    """Yield gzip-decompressed *data* in chunks of at most _INFLATE_CHUNK bytes."""
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    while not decompressor.eof:
        chunk = decompressor.decompress(data, _INFLATE_CHUNK)
        data = decompressor.unconsumed_tail
        if not chunk and not data:
            break
        yield chunk
    if not decompressor.eof:
        raise ValueError("incomplete gzip stream")


def _write_embedded_content(content: dict | None, dest_path: str, hasher,
                            limit: int | None) -> tuple[int, str] | None:
    """Decode WNM properties.content (utf-8, base64 or gzip) into *dest_path*, updating *hasher*.

    gzip is inflated in chunks and stopped once past the declared size (or *limit* when no size is
    given), so memory stays bounded. size is optional here although the WNM schema requires it.
    Returns (size, media type), or None if the content is absent or invalid (file and hash then unusable).
    """
    if not content:
        return None
    encoding, value, size = content.get('encoding'), content.get('value'), content.get('size')
    encoding = encoding.lower() if isinstance(encoding, str) else encoding  # spec text writes UTF-8
    if size is not None and (not isinstance(size, int) or isinstance(size, bool) or size < 0):
        LOGGER.warning("Embedded content has invalid size %r", size)
        return None
    if size is not None and limit is not None and size > limit:
        LOGGER.warning("Embedded content size %d exceeds DOWNLOAD_MAX_BYTES (%d)", size, limit)
        return None
    if not isinstance(value, str):
        LOGGER.warning("Embedded content value is not a string")
        return None
    cap = size if size is not None else limit
    written, head = 0, b''
    try:
        if encoding == 'utf-8':
            chunks = iter([value.encode('utf-8')])
        elif encoding == 'base64':
            chunks = iter([base64.b64decode(value, validate=True)])
        elif encoding == 'gzip':
            chunks = _inflate(base64.b64decode(value, validate=True))
        else:
            LOGGER.warning("Embedded content has unsupported encoding %r", encoding)
            return None
        with open(dest_path, "wb") as fh:
            for chunk in chunks:
                written += len(chunk)
                if cap is not None and written > cap:
                    what = "declared size" if size is not None else "limit"
                    raise ValueError(f"decoded content exceeds {what} {cap}")
                if len(head) < 8192:
                    head += chunk[:8192 - len(head)]
                fh.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)
    except (ValueError, zlib.error) as e:
        LOGGER.warning("Could not decode embedded content: %s", e)
        return None
    if size is not None and written != size:
        LOGGER.warning("Embedded content size %d does not match declared %d", written, size)
        return None
    mime_type, _ = guess_file_type(head)
    return written, mime_type


class DownloadTimeoutError(Exception):
    pass


class DownloadTooLargeError(Exception):
    pass


def _declared_length(value) -> int | None:
    """The link's length if it is a non-negative integer, else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _size_limit(expected_length: int | None) -> int | None:
    """Byte limit for one download: DOWNLOAD_MAX_BYTES, tightened by the declared length."""
    limit = DOWNLOAD_MAX_BYTES or None
    if expected_length is not None:
        allowed = expected_length + max(expected_length // 20, _LENGTH_TOLERANCE_MIN)
        limit = allowed if limit is None else min(limit, allowed)
    return limit


def _has_free_space(directory: Path, needed: int) -> bool:
    """True if *needed* bytes fit while keeping DOWNLOAD_MIN_FREE_BYTES free."""
    return shutil.disk_usage(directory).free - needed >= DOWNLOAD_MIN_FREE_BYTES


_UNSAFE_NAME_CHARS = re.compile(r'[^A-Za-z0-9._+-]')
# Leaves room for the collision suffix (_alt_path) within the usual 255-byte limit
MAX_NAME_LENGTH = 200


def _clean_name(name: str) -> str:
    """Keep [A-Za-z0-9._+-] (others become _), no leading dot, at most MAX_NAME_LENGTH (extension kept)."""
    name = _UNSAFE_NAME_CHARS.sub('_', name).lstrip('.')
    if len(name) > MAX_NAME_LENGTH:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = stem[:MAX_NAME_LENGTH - len(ext)] + ext
    return name


def _file_name(data_id: str | None, download_url: str | None) -> str:
    """Saved file name: the last part of data_id, the same from every cache and broker.

    An extension missing from data_id is taken from the URL; the URL name is used only without a data_id.
    Returns '' when neither gives a name.
    """
    url_name = _clean_name(os.path.basename(urlsplit(download_url).path)) if download_url else ''
    name = _clean_name((data_id or '').rstrip('/').rsplit('/', 1)[-1])
    if not name:
        return url_name
    if not os.path.splitext(name)[1] and os.path.splitext(url_name)[1]:
        name += os.path.splitext(url_name)[1]
    return name


def _alt_path(path: Path, data_id: str) -> Path:
    """Name owned by data_id, used when another notification holds *path*."""
    tag = hash_module.sha256(data_id.encode()).hexdigest()[:12]
    return path.with_name(f"{path.stem}.{tag}{path.suffix}")


def _save_file(tmp_path: str, path: Path, data_id: str | None, overwrite: bool) -> tuple[Path | None, str | None]:
    """Move *tmp_path* into place; returns (saved path, None) or (None, reason it was not saved).

    *path* (the URL basename) is replaced only by an update for the data_id that saved it.
    If another notification holds it, the file is saved under _alt_path instead.
    """
    owned_primary = bool(data_id) and get_saved_path(data_id) == str(path)
    candidates = [(path, owned_primary)]
    if data_id:
        candidates.append((_alt_path(path, data_id), True))
    for candidate, owned in candidates:
        if overwrite and owned:
            os.replace(tmp_path, candidate)
            return candidate, None
        try:
            os.link(tmp_path, candidate)
            Path(tmp_path).unlink(missing_ok=True)
            return candidate, None
        except FileExistsError:
            if filecmp.cmp(tmp_path, candidate, shallow=False):
                Path(tmp_path).unlink(missing_ok=True)
                return None, f"Identical file already saved as {candidate}"
    Path(tmp_path).unlink(missing_ok=True)
    return None, f"A different file is already saved as {candidates[-1][0]}"


def _stream_response_to_file(
    response,
    dest_path: str,
    hasher,
    download_url: str,
    deadline: float | None = None,
    limit: int | None = None,
) -> tuple[int, str]:
    """Stream *response* body to *dest_path*.

    Writes DOWNLOAD_CHUNK_SIZE bytes at a time, updating *hasher* (a hashlib
    hash object, or None) incrementally and logging progress every
    _PROGRESS_LOG_INTERVAL bytes.

    Returns (total_bytes_written, detected_mime_type).
    Raises DownloadTimeoutError if time.monotonic() passes *deadline*,
    DownloadTooLargeError once more than *limit* (decoded) bytes arrive,
    OSError on disk errors or urllib3 exceptions on network errors.
    The caller is responsible for calling response.release_conn().
    """
    actual_size = 0
    last_log_at = 0
    mime_type = "application/octet-stream"
    first_chunk = True

    with open(dest_path, "wb") as fh:
        for chunk in response.stream(DOWNLOAD_CHUNK_SIZE):
            if deadline is not None and time.monotonic() > deadline:
                raise DownloadTimeoutError(f"Download time limit exceeded after {actual_size} bytes")
            if not chunk:
                continue
            if limit is not None and actual_size + len(chunk) > limit:
                raise DownloadTooLargeError(f"Download exceeded {limit} bytes")
            if first_chunk:
                mime_type, _ = guess_file_type(chunk[:8192])
                first_chunk = False
            fh.write(chunk)
            if hasher is not None:
                hasher.update(chunk)
            actual_size += len(chunk)
            if actual_size - last_log_at >= _PROGRESS_LOG_INTERVAL:
                LOGGER.info(
                    "Downloading %s: %.1f MB received",
                    download_url,
                    actual_size / (1024 * 1024),
                )
                last_log_at = actual_size

    if actual_size > 0:
        LOGGER.debug(
            "Download complete: %.1f MB from %s",
            actual_size / (1024 * 1024),
            download_url,
        )
    return actual_size, mime_type


def _apply_job_filter(filter_config: dict, ctx: MatchContext) -> tuple[str, str | None]:
    """Evaluate the filter for a job context.

    Delegates to the rule-based engine when a filter is configured.
    No filter means accept everything.

    Returns ('accept', reason | None) or ('reject', reason).
    """
    return apply_filters(filter_config or DEFAULT_FILTER, ctx)


def _select_download_link(links):
    """
    Prefers 'update' (overwrite=True), otherwise 'canonical' (overwrite=False).
    Returns (download_url, expected_length, overwrite)
    """
    download_url = None
    expected_length = None
    overwrite = False
    for link in links:
        rel = link.get('rel')
        if rel == 'update':
            download_url = link.get('href')
            expected_length = link.get('length')
            overwrite = True
            break
        if rel == 'canonical' and download_url is None:
            download_url = link.get('href')
            expected_length = link.get('length')
    return download_url, expected_length, overwrite


def _now_utc_str() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def metrics_collector(func):
    """Collect metrics for each notification processed.

    Metrics collected:
    - wis2downloader_notifications_total: Count by status (success/failed/skipped)
    - wis2downloader_downloads_total: Successful downloads by cache, media_type and verified
    - wis2downloader_downloads_bytes_total: Bytes downloaded by cache and media_type
    - wis2downloader_skipped_total: Skipped notifications by reason
    - wis2downloader_failed_total: Failed downloads by cache and reason
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        result = func(*args, **kwargs)

        # Celery's received/success/retry lines are dropped (worker.DropRoutineLines); keep failures visible
        if result.get('status') == STATUS_FAILED:
            LOGGER.warning(
                "Download failed: %s: %s (id=%s, data_id=%s, cache=%s, url=%s)",
                result.get('error_class'), result.get('reason'), result.get('id'),
                result.get('data_id'), result.get('global_cache'), result.get('download_url'),
            )

        status_code = result.get('status', '')
        global_cache = result.get('global_cache', '') or 'unknown'
        error_class = result.get('error_class', '') or 'unknown'
        file_size = result.get('actual_filesize', 0)
        media_type = result.get('media_type', '') or 'unknown'

        try:
            # Always count the notification by final status
            incr_counter('notifications_total', {'status': status_code.lower()})

            if status_code == STATUS_SKIPPED:
                incr_counter('skipped_total', {'reason': error_class})

            if status_code == STATUS_FAILED:
                incr_counter('failed_total', {'cache': global_cache, 'reason': error_class})

            if status_code == STATUS_SUCCESS:
                verified = 'true' if result.get('valid_hash') else 'false'
                incr_counter('downloads_total', {'cache': global_cache, 'media_type': media_type, 'verified': verified})
                incr_counter('downloads_bytes_total', {'cache': global_cache, 'media_type': media_type}, file_size)
                incr_counter('disk_downloads_bytes', {}, file_size)

        except Exception as e:
            LOGGER.error(f"Error collecting metrics: {e}", exc_info=True)

        return result
    return wrapper


# Results are reported via metrics and the tracker, nothing reads them from the result backend
# max_retries=None: each retry path sets its own limit (Celery's default is 3)
@app.task(bind=True, ignore_result=True, max_retries=None)
@metrics_collector
def download_from_wis2(self, job):
    # set up return dict
    result = {
        'id': None,
        'data_id': None,
        'topic': None,
        'broker': None,
        'global_cache': None,
        'centre_id': None,
        'metadata_id': None,
        'received': None,
        'queued': None,
        'download_start': None,
        'download_end': None,
        'download_url': None,
        'processed': None,
        'status': None,
        'reason': None,
        'error_class': None,
        'filepath': None,
        'media_type': None,
        'save': False,
        'expected_hash': None,
        'actual_hash': None,
        'hash_method': None,
        'valid_hash': None,
        'expected_filesize': None,
        'actual_filesize': None
    }

    # get output directory
    target_directory = job.get("target", "")

    # now get topic
    topic = job.get("topic")
    result['topic'] = topic

    if topic is None:
        result['status'] = STATUS_FAILED
        result['reason'] = "Notification message is missing 'topic'"
        result['error_class'] = "MissingTopicError"
        return result

    # decompose topic to get centre-id
    topic_parts = topic.split('/')
    centre_id = topic_parts[3] if len(topic_parts) > 3 and topic_parts[2] == 'wis2' else 'unknown'
    result['centre_id'] = centre_id

    media_type = 'unknown'
    result['media_type'] = media_type

    # get identifiers (incl. file hash if present)
    message_id = job.get('payload', {}).get('id')
    result['id'] = message_id

    data_id = job.get('payload', {}).get('properties', {}).get('data_id')
    result['data_id'] = data_id

    filehash = job.get('payload', {}).get('properties', {}).get('integrity', {}).get('value')  # noqa
    result['filehash'] = filehash

    metadata_id = job.get('payload', {}).get('properties', {}).get("metadata_id")
    result['metadata_id'] = metadata_id

    geometry = job.get('payload', {}).get('geometry')  # GeoJSON geometry dict or None

    result['broker'] = job['_broker']
    result['received'] = job['_received']
    result['queued'] = job['_queued']

    pubtime = job.get('payload', {}).get('properties', {}).get('pubtime')
    _, _, is_update = _select_download_link(job.get('payload', {}).get('links', []))

    # deduplication step
    for key, type in [(message_id, 'by-msg-id'), (data_id, 'by-data-id'), (filehash, 'by-hash')]:
        if key:
            # An update keeps the original data_id (WNM 1.8); accept it if newer
            if type == 'by-data-id' and is_update:
                previous = get_pubtime(data_id)
                if previous and not _is_newer(pubtime, previous):
                    result['status'] = STATUS_SKIPPED
                    result['reason'] = f"Update for '{data_id}' not newer than processed version ({previous})"
                    result['error_class'] = "OutdatedUpdate"
                    set_status(message_id, 'by-msg-id', STATUS_SKIPPED)
                    return result
                continue
            status = get_status(key, type)
            if status and status == STATUS_SUCCESS:
                LOGGER.debug(f"ID '{key}' ({type}) previously processed with status '{status}'")
                result['status'] = STATUS_SKIPPED
                result['reason'] = f"ID '{key}' ({type}) previously processed with status '{status}'"
                result['error_class'] = "PreviouslyProcessed"
                # Record the skip only for message_id (unique per notification)
                # so callers polling by-msg-id can observe the result.
                # data_id and filehash must keep their existing SUCCESS status
                # so that future duplicate messages are still caught by dedup.
                set_status(message_id, 'by-msg-id', STATUS_SKIPPED)
                return result

    # One worker per file: copies of this notification (e.g. from other brokers) wait, then
    # see the dedup result. The token makes sure only the holder releases the lock.
    lock_key_identifier = filehash or data_id or message_id
    lock_key = f"wis2:notification:data:lock:{lock_key_identifier}"
    lock_token = uuid4().hex
    valkey_client = get_valkey_client()
    lock_acquired = valkey_client.set(lock_key, lock_token, nx=True, ex=LOCK_EXPIRE)
    if not lock_acquired:  # lock acquired by another worker
        LOGGER.debug("Could not acquire lock for %s, retrying in %d seconds", lock_key_identifier, LOCK_RETRY_SECONDS)
        try:
            raise self.retry(countdown=LOCK_RETRY_SECONDS, max_retries=-(-LOCK_EXPIRE // LOCK_RETRY_SECONDS))
        except MaxRetriesExceededError:
            result['status'] = STATUS_FAILED
            result['reason'] = f"Could not acquire lock for {lock_key_identifier} after max retries"
            result['error_class'] = "LockAcquisitionError"
            return result

    # At this point, we have not seen the ID before, and we have lock on ID.
    # Now attempt download
    try:
        # Now parse download URL from payload link
        download_url, expected_length, overwrite = _select_download_link(job.get('payload', {}).get('links', {}))
        expected_length = _declared_length(expected_length)
        result['download_url'] = download_url
        result['expected_filesize'] = expected_length

        # Data embedded in the notification needs no link
        content = job.get('payload', {}).get('properties', {}).get('content')
        if not download_url and not content:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "No download URL or embedded content in notification message"
            result['error_class'] = "MissingDownloadURLError"
            return result

        filename = _file_name(data_id, download_url)
        if not filename:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "No file name in the data_id or download URL"
            result['error_class'] = "MissingFileNameError"
            return result

        # prepare filepath
        today = dt.date.today()
        target_directory = Path(CONTAINER_DATA_PATH) / job.get("target", "") / f"{today:%Y/%m/%d}"
        # Before mkdir: a symlinked directory below the data root must not lead outside it
        if not target_directory.resolve().is_relative_to(Path(CONTAINER_DATA_PATH).resolve()):
            result['status'] = STATUS_FAILED
            result['reason'] = f"Target directory {target_directory} resolves outside {CONTAINER_DATA_PATH}"
            result['error_class'] = "InvalidTargetDirectory"
            LOGGER.error("%s (symlink?)", result['reason'])
            return result
        target_directory.mkdir(exist_ok=True, parents=True)
        output_path = target_directory / filename
        # Check for directory traversal
        if target_directory.resolve() != output_path.resolve().parent:
            result['status'] = STATUS_FAILED
            result['reason'] = f"Invalid target directory {target_directory}"
            result['error_class'] = "InvalidTargetDirectory"
            return result

        # store output path in result
        result['filepath'] = str(output_path)

        # extract cache
        result['global_cache'] = urlsplit(download_url).hostname if download_url else None

        if result['global_cache'] in CACHE_EXCLUDE_LIST:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "Global cache black listed, skipped"
            result['error_class'] = "GlobalCacheBlacklisted"
            LOGGER.debug(f"File {output_path} skipped from blacklisted cache")
            return result

        # Pre-download filter: evaluate rules against what is known before fetching.
        # Rules that depend on media_type or actual size won't fire here (those
        # fields are None at this point) and will be re-evaluated post-download.
        filter_config = job.get('filter') or {}
        notification_props = job.get('payload', {}).get('properties', {})
        pre_ctx = MatchContext(
            topic=topic,
            centre_id=centre_id if centre_id != 'unknown' else None,
            data_id=data_id,
            metadata_id=metadata_id,
            href=download_url,
            size=expected_length,
            geometry=geometry,
            properties=notification_props,
        )
        pre_action, pre_reason = _apply_job_filter(filter_config, pre_ctx)
        if pre_action == 'reject':
            result['status'] = STATUS_SKIPPED
            result['reason'] = pre_reason or "Rejected by pre-download filter"
            result['error_class'] = "FilterRejected"
            LOGGER.info(f"File {output_path} rejected pre-download: {pre_reason} (filter: {filter_config})")
            return result

        # Skip without downloading when both names this notification could use are taken
        if (not overwrite and output_path.exists()
                and (not data_id or _alt_path(output_path, data_id).exists())):
            result['status'] = STATUS_SKIPPED
            result['reason'] = "File already exists and overwrite is not requested"
            result['error_class'] = "FileExistsError"
            LOGGER.debug(f"File {output_path} already exists, skipping")
            return result

        if DOWNLOAD_MAX_BYTES and expected_length is not None and expected_length > DOWNLOAD_MAX_BYTES:
            result['status'] = STATUS_SKIPPED
            result['reason'] = f"Declared length {expected_length} exceeds DOWNLOAD_MAX_BYTES ({DOWNLOAD_MAX_BYTES})"
            result['error_class'] = "DownloadTooLargeError"
            return result

        if not _has_free_space(target_directory, expected_length or 0):
            result['status'] = STATUS_FAILED
            result['reason'] = f"Not enough free disk space (DOWNLOAD_MIN_FREE_BYTES={DOWNLOAD_MIN_FREE_BYTES})"
            result['error_class'] = "InsufficientDiskSpaceError"
            return result

        # Validate hash method before downloading to avoid wasting bandwidth on
        # an unsupported method.
        hash_props = job.get('payload', {}).get('properties', {}).get('integrity') or {}
        hash_expected = hash_props.get('value')
        # Always hash the file: the notification's method, else sha512
        hash_method = hash_props.get('method') or 'sha512'
        result['hash_method'] = hash_method
        result['expected_hash'] = hash_expected

        if not hash_expected and DOWNLOAD_REQUIRE_INTEGRITY:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "Notification has no integrity value and DOWNLOAD_REQUIRE_INTEGRITY is set"
            result['error_class'] = "MissingIntegrityError"
            return result

        sanitized_method = hash_method.replace('-', '_')
        if sanitized_method not in ALLOWED_HASH_METHODS:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "Invalid hash method"
            result['error_class'] = "InvalidHashMethod"
            LOGGER.warning(
                "File %s skipped, invalid hash method '%s'", output_path, sanitized_method)
            return result
        hash_fn = getattr(hash_module, sanitized_method, None)
        if not hash_fn:
            result['status'] = STATUS_SKIPPED
            result['reason'] = "Hash method not found"
            result['error_class'] = "InvalidHashMethod"
            LOGGER.warning(
                "File %s skipped, hash method '%s' not found", output_path, sanitized_method)
            return result
        hasher = hash_fn()

        # Use data embedded in the notification if valid, otherwise stream the
        # download to a temp file. The hash is computed incrementally and the MIME
        # type is detected from the first chunk.
        result['status'] = STATUS_PENDING
        result['download_start'] = _now_utc_str()
        embedded = None
        if content:
            fh, tmp_path = tempfile.mkstemp(dir=target_directory, prefix='.tmp_')
            os.close(fh)
            try:
                embedded = _write_embedded_content(content, tmp_path, hasher, DOWNLOAD_MAX_BYTES or None)
            except OSError as e:
                Path(tmp_path).unlink(missing_ok=True)
                result['status'] = STATUS_FAILED
                result['reason'] = "Failed to write embedded content, see logs"
                result['error_class'] = str(e.__class__.__name__)
                LOGGER.error("Disk error writing embedded content to %s: %s", tmp_path, e)
                return result
            if embedded is None:
                # Invalid: discard the partial file and hash, then use the link if there is one
                Path(tmp_path).unlink(missing_ok=True)
                hasher = hash_fn()
        if embedded is not None:
            actual_size, mime_type = embedded
        elif not download_url:
            result['status'] = STATUS_FAILED
            result['reason'] = "Embedded content is invalid and the notification has no download URL"
            result['error_class'] = "InvalidEmbeddedContentError"
            return result
        elif job.get('credentials') and urlsplit(download_url).scheme != 'https':
            # Never send credentials in clear text (redirects are covered by urllib3, which drops
            # Authorization when the scheme or host changes)
            result['status'] = STATUS_FAILED
            result['reason'] = "Subscription has credentials but the download URL is not https"
            result['error_class'] = "InsecureCredentialsError"
            return result
        else:
            deadline = time.monotonic() + DOWNLOAD_MAX_SECONDS
            limit = _size_limit(expected_length)
            response = None
            tmp_path = None
            completed = False
            try:
                try:
                    response = _pool.request(
                        'GET', download_url,
                        headers=_build_auth_headers(job.get('credentials')),
                        preload_content=False,
                        timeout=urllib3.Timeout(connect=5.0, read=60.0),
                    )
                except urllib3.exceptions.ConnectTimeoutError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Connection timeout from {result['global_cache']}: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result
                except urllib3.exceptions.ReadTimeoutError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Read timeout from {result['global_cache']}: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result
                except urllib3.exceptions.MaxRetryError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Maximum retries downloading from {result['global_cache']} exceeded: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result
                except BlockedAddressError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Download blocked: {e}"
                    result['error_class'] = "BlockedAddressError"
                    return result
                except Exception as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Error while downloading from {result['global_cache']}: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result

                if response.status != 200:
                    # Counted in the job: Celery's retry counter also includes waits for the lock
                    http_retries = job.get('_http_retries', 0)
                    if response.status in RETRYABLE_HTTP_CODES and http_retries < HTTP_MAX_RETRIES:
                        countdown = min(2 ** http_retries * 5, 300)
                        LOGGER.warning(
                            "HTTP %d from %s, retry %d in %ds",
                            response.status, result['global_cache'], http_retries + 1, countdown,
                        )
                        raise self.retry(args=({**job, '_http_retries': http_retries + 1},), countdown=countdown)
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"HTTP {response.status} response from {result['global_cache']}"
                    result['error_class'] = "HTTPError"
                    return result

                # Content-Length may be absent or wrong; the stream limit is what counts
                content_length = response.headers.get('Content-Length', '')
                if limit is not None and content_length.isdigit() and int(content_length) > limit:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Content-Length {content_length} exceeds limit of {limit} bytes"
                    result['error_class'] = "DownloadTooLargeError"
                    return result

                # Stream response body to a temp file.
                fh, tmp_path = tempfile.mkstemp(dir=target_directory, prefix='.tmp_')
                os.close(fh)
                try:
                    actual_size, mime_type = _stream_response_to_file(
                        response, tmp_path, hasher, download_url, deadline, limit
                    )
                    completed = True
                except DownloadTooLargeError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Download from {result['global_cache']} too large: {e}"
                    result['error_class'] = "DownloadTooLargeError"
                    return result
                except DownloadTimeoutError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Download from {result['global_cache']} exceeded {DOWNLOAD_MAX_SECONDS}s: {e}"
                    result['error_class'] = "DownloadTimeoutError"
                    return result
                except urllib3.exceptions.ReadTimeoutError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Read timeout during download from {result['global_cache']}: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result
                except OSError as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = "Failed to write file during download, see logs"
                    result['error_class'] = str(e.__class__.__name__)
                    LOGGER.error("Disk error streaming %s to %s: %s", download_url, tmp_path, e)
                    return result
                except Exception as e:
                    result['status'] = STATUS_FAILED
                    result['reason'] = f"Error during download from {result['global_cache']}: {e}"
                    result['error_class'] = str(e.__class__.__name__)
                    return result

            finally:
                if response is not None:
                    if not completed:
                        # Drop the connection rather than reuse it with an unread (maybe huge) body
                        response.close()
                    response.release_conn()
                # Clean up any partial temp file on failure
                if result.get('status') == STATUS_FAILED and tmp_path:
                    Path(tmp_path).unlink(missing_ok=True)
                    tmp_path = None

        result['download_end'] = _now_utc_str()
        result['actual_filesize'] = actual_size
        result['media_type'] = mime_type
        if expected_length is not None and actual_size != expected_length:
            LOGGER.warning("Size of %s is %d bytes, link declared %d", download_url, actual_size, expected_length)

        # Post-download filter: re-evaluate with full context (media_type and actual size now known).
        post_ctx = MatchContext(
            topic=topic,
            centre_id=centre_id if centre_id != 'unknown' else None,
            data_id=data_id,
            metadata_id=metadata_id,
            href=download_url,
            media_type=mime_type,
            size=actual_size,
            geometry=geometry,
            properties=notification_props,
        )
        post_action, post_reason = _apply_job_filter(filter_config, post_ctx)
        if post_action == 'reject':
            Path(tmp_path).unlink(missing_ok=True)
            result['status'] = STATUS_SKIPPED
            result['reason'] = post_reason or "Rejected by post-download filter"
            result['error_class'] = "FilterRejected"
            LOGGER.info(
                "File %s rejected post-download: %s (filter: %s, media_type: %s)",
                output_path, post_reason, filter_config, mime_type,
            )
            return result

        # Hash verification using the incrementally computed digest.
        hash_base64 = base64.b64encode(hasher.digest()).decode()
        result['actual_hash'] = hash_base64
        if hash_expected:
            result['valid_hash'] = (hash_base64 == hash_expected)
            if not result['valid_hash']:
                Path(tmp_path).unlink(missing_ok=True)
                LOGGER.warning("Hash verification failed for %s (%s)", download_url, data_id)
                result['status'] = STATUS_SKIPPED
                result['reason'] = f"Hash verification failed for {download_url}"
                result['error_class'] = "HashVerificationError"
                return result

        # Name still without an extension: use the detected media type's
        if not output_path.suffix and (ext := mimetypes.guess_extension(mime_type or '')):
            output_path = output_path.with_name(output_path.name + ext)
            result['filepath'] = str(output_path)

        # Atomically move temp file to its final location.
        try:
            saved_path, not_saved_reason = _save_file(tmp_path, output_path, data_id, overwrite)
            if saved_path is None:
                result['status'] = STATUS_SKIPPED
                result['reason'] = not_saved_reason
                result['error_class'] = "FileExistsError"
                LOGGER.debug("%s not saved: %s", download_url, not_saved_reason)
                return result
            result['filepath'] = str(saved_path)
            if saved_path != output_path:
                LOGGER.info("%s is held by another notification, saved %s as %s",
                            output_path.name, data_id, saved_path.name)
        except OSError as e:
            Path(tmp_path).unlink(missing_ok=True)
            result['status'] = STATUS_FAILED
            result['reason'] = "Failed to write file, see logs"
            result['error_class'] = str(e.__class__.__name__)
            LOGGER.error("Failed to move %s to %s: %s", tmp_path, output_path, e)
            return result

        result['save'] = True
        result['status'] = STATUS_SUCCESS
        if not result['valid_hash']:
            LOGGER.info("Saved %s without integrity check (no integrity in notification)", result['filepath'])

        LOGGER.debug(result)
        return result

    except Retry:
        raise
    except Exception as e:
        LOGGER.error(f"Error processing job {message_id}: {e}", exc_info=True)
        result['status'] = STATUS_FAILED
        result['reason'] = f"Error processing job {message_id}, see logs"
        result['error_class'] = str(e.__class__.__name__)
        return result

    finally:
        if lock_acquired:
            _release_lock(valkey_client, lock_key, lock_token)
        final_status = result.get('status', STATUS_FAILED)
        set_status(message_id, 'by-msg-id', final_status)
        success = final_status == STATUS_SUCCESS
        set_status(data_id, 'by-data-id', final_status,
                   pubtime=pubtime if success else None,
                   path=result['filepath'] if success else None)
        # The notification's hash, else the one computed from the file
        set_status(filehash or result['actual_hash'], 'by-hash', final_status)
