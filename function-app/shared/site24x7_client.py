"""Site24x7 API client with rate limiting, circuit breaker, and log upload.

Provides methods to:
- Query supported Azure log types from Site24x7
- Create Azure log types (returns sourceConfig)
- Parse and upload logs using the proven log_sender.py flow
"""

import os
import re
import sys
import gzip
import json
import time
import hashlib
import logging
import calendar
import datetime
import traceback
import urllib.error
import urllib.parse
import urllib.request
from base64 import b64decode
from typing import Optional, Dict, List, Any, Tuple

logger = logging.getLogger(__name__)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects on requests that carry the Device Key: urllib would
    resend the key (header or query) to whatever host a 3xx names, even over
    plain HTTP. A redirect surfaces as an HTTPError instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_KEYED_OPENER = urllib.request.build_opener(_NoRedirect())

# Site24x7 refused the payload itself; resending the same records cannot succeed.
# 413 is split by the caller first; 401/403 (Device Key) are retried, as every upload fails alike,
# and so is a 400 when Site24x7's API refuses the Device Key too (device_key_refused).
REJECTED_UPLOAD_STATUSES = frozenset({400, 404, 413, 415, 422})
# A log upload never waits longer than this, nor past the run's deadline.
UPLOAD_TIMEOUT_SEC = 120
# Below this much time left in the run, an upload is not started.
MIN_UPLOAD_SEC = 5


def _require_https(url: str) -> str:
    """Requests that carry the Device Key go over HTTPS only."""
    if not url.lower().startswith("https://"):
        raise ValueError("Site24x7 endpoint must use HTTPS")
    return url


class CircuitBreaker:
    """Persistent circuit breaker — state survives across function invocations.

    State is saved to blob storage so that if Site24x7 is down, the circuit
    stays open across the 2-minute timer cycles instead of resetting each time.

    States:
        closed    — normal operation, all requests allowed
        open      — S247 unreachable, requests blocked until cooldown expires
        half_open — cooldown expired, one test request allowed

    Cooldown: when circuit opens, it stays open for `recovery_timeout` seconds
    (default 15 min = 900s). This prevents hammering a dead endpoint every 2 min.
    """

    BLOB_NAME = "config/circuit-breaker-state.json"

    def __init__(self, failure_threshold: int = 8, recovery_timeout: int = 300):
        self.failure_threshold = failure_threshold
        self.recovery_timeout = recovery_timeout
        self.failure_count = 0
        self.last_failure_time = 0.0
        self.state = "closed"
        self._load_state()

    def _load_state(self):
        """Load persisted state from blob storage."""
        try:
            from shared.storage_clients import runtime_blob_service
            blob_service = runtime_blob_service()
            if blob_service is None:
                return
            blob_client = blob_service.get_blob_client("s247-config", self.BLOB_NAME)
            stream = blob_client.download_blob()
            self._etag = getattr(stream.properties, "etag", None)
            data = json.loads(stream.readall())
            self.state = data.get("state", "closed")
            self.failure_count = data.get("failure_count", 0)
            self.last_failure_time = data.get("last_failure_time", 0.0)
            if self.state == "open":
                logger.info(
                    "Circuit breaker loaded: OPEN (failures=%d, cooldown remaining=%.0fs)",
                    self.failure_count,
                    max(0, self.recovery_timeout - (time.time() - self.last_failure_time)),
                )
        except Exception:
            self._etag = None  # No persisted state yet — start fresh

    def _save_state(self):
        """Persist state to blob storage with ETag-based concurrency.

        On conflict, re-reads the remote state and merges by taking the
        higher failure_count + most recent last_failure_time, so concurrent
        BlobLogProcessor instances don't clobber each other's failure tallies
        (which could prevent the circuit from ever tripping).
        """
        try:
            from shared.storage_clients import runtime_blob_service
            from azure.core import MatchConditions
            blob_service = runtime_blob_service()
            if blob_service is None:
                return
            container_client = blob_service.get_container_client("s247-config")
            try:
                container_client.create_container()
            except Exception:
                pass
            blob_client = blob_service.get_blob_client("s247-config", self.BLOB_NAME)

            etag = getattr(self, "_etag", None)
            for attempt in range(5):
                payload = json.dumps({
                    "state": self.state,
                    "failure_count": self.failure_count,
                    "last_failure_time": self.last_failure_time,
                    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                })
                try:
                    if etag:
                        resp = blob_client.upload_blob(
                            payload, overwrite=True,
                            etag=etag,
                            match_condition=MatchConditions.IfNotModified,
                        )
                    else:
                        resp = blob_client.upload_blob(
                            payload, overwrite=True,
                            match_condition=MatchConditions.IfMissing,
                        )
                    self._etag = (resp or {}).get("etag") if isinstance(resp, dict) else None
                    return
                except Exception as e:
                    from shared.config_store import is_conflict
                    if is_conflict(e):
                        # Merge with remote state before retry.
                        try:
                            stream = blob_client.download_blob()
                            etag = getattr(stream.properties, "etag", None)
                            remote = json.loads(stream.readall())
                            if remote.get("failure_count", 0) > self.failure_count:
                                self.failure_count = remote["failure_count"]
                            if remote.get("last_failure_time", 0) > self.last_failure_time:
                                self.last_failure_time = remote["last_failure_time"]
                            # Remote "open" wins unless we're also open.
                            if remote.get("state") == "open" and self.state == "closed":
                                self.state = "open"
                        except Exception:
                            etag = None
                        time.sleep(0.05 * (attempt + 1))
                        continue
                    return  # non-conflict error — give up silently
        except Exception:
            pass

    def record_success(self):
        prev_state, prev_failures = self.state, self.failure_count
        self.failure_count = 0
        self.state = "closed"
        if prev_state != "closed":
            logger.info("Circuit breaker CLOSED — S247 recovered")
        if prev_state != "closed" or prev_failures:
            self._save_state()

    def record_failure(self):
        self.failure_count += 1
        self.last_failure_time = time.time()
        if self.failure_count < self.failure_threshold or self.state == "open":
            # Saved every time: a run with fewer failures than the threshold
            # would otherwise start the next run from zero, and never trip.
            self._save_state()
        if self.failure_count >= self.failure_threshold and self.state != "open":
            self.state = "open"
            logger.warning(
                "Circuit breaker OPEN after %d failures — "
                "cooldown %ds, no S247 requests until %.0f",
                self.failure_count,
                self.recovery_timeout,
                self.last_failure_time + self.recovery_timeout,
            )
            self._save_state()
            try:
                from shared.debug_logger import log_event
                log_event("error", "CircuitBreaker",
                          f"Circuit OPEN — S247 unreachable after {self.failure_count} failures. "
                          f"Auto-cooldown for {self.recovery_timeout}s.",
                          {"failure_count": self.failure_count,
                           "cooldown_seconds": self.recovery_timeout})
            except Exception:
                pass

    def can_execute(self) -> bool:
        if self.state == "closed":
            return True
        if self.state == "open":
            elapsed = time.time() - self.last_failure_time
            if elapsed > self.recovery_timeout:
                self.state = "half_open"
                logger.info("Circuit breaker HALF_OPEN — testing S247 connectivity")
                return True
            return False
        return True  # half_open — allow one test request


class RateLimiter:
    """Token bucket rate limiter."""

    def __init__(self, rate: int = 100, per: float = 1.0):
        self.rate = rate
        self.per = per
        self.tokens = float(rate)
        self.last_refill = time.time()

    def acquire(self):
        now = time.time()
        elapsed = now - self.last_refill
        self.tokens = min(self.rate, self.tokens + elapsed * (self.rate / self.per))
        self.last_refill = now
        if self.tokens < 1:
            sleep_time = (1 - self.tokens) / (self.rate / self.per)
            time.sleep(sleep_time)
            self.tokens = 0
        else:
            self.tokens -= 1


class Site24x7Client:
    """Site24x7 API client for Azure log type management and log upload."""

    def __init__(self):
        self.device_key = os.environ.get("SITE24X7_API_KEY", "")
        self.s247_base_url = os.environ.get(
            "SITE24X7_BASE_URL", "https://www.site24x7.com"
        )
        self.circuit_breaker = CircuitBreaker()
        self.rate_limiter = RateLimiter()
        # Why the last Site24x7 API call failed (None after a success); the scan
        # reports it so a rejected Device Key is not shown as "no log types".
        self.last_error: Optional[Dict] = None

    # Set once a Site24x7 server answers only the old GET form (no POST endpoints yet).
    _legacy_get = False

    def _make_s247_request(
        self, path: str, params: Optional[Dict] = None, method: str = "GET"
    ) -> Optional[Dict]:
        """Make an authenticated request to the Site24x7 AppLog servlet."""
        if not self.device_key:
            logger.error("SITE24X7_API_KEY not configured")
            self.last_error = {"path": path, "http_status": None,
                               "message": "Site24x7 Device Key is not configured."}
            return None

        fields = {"deviceKey": self.device_key, **(params or {})}
        post_path = _POST_FORMS.get(path) if method == "GET" else None

        def _send(req_path: str, use_post: bool):
            base = f"{self._get_api_base_url()}{req_path}"
            if use_post:
                # The Device Key goes in the form body, never in the URL.
                req = urllib.request.Request(_require_https(base), method="POST",
                                             data=urllib.parse.urlencode(fields).encode())
                req.add_header("Content-Type", "application/x-www-form-urlencoded")
            else:
                req = urllib.request.Request(_require_https(f"{base}?{urllib.parse.urlencode(fields)}"),
                                             method=method)
            req.add_header("Accept", "application/json")
            resp = _KEYED_OPENER.open(req, timeout=120)
            return resp, json.loads(resp.read().decode("utf-8"))

        try:
            if post_path and not Site24x7Client._legacy_get:
                try:
                    resp, result = _send(post_path, True)
                except urllib.error.HTTPError as e:
                    if e.code not in (400, 404, 405):
                        raise
                    # A Site24x7 server without the POST endpoints yet: the old GET form.
                    resp, result = _send(path, False)
                    Site24x7Client._legacy_get = True
                    logger.info("Site24x7 has no POST form of %s yet; using GET", path)
            else:
                resp, result = _send(path, False)
            if isinstance(result, dict) and str(result.get("status", "")).upper() in ("ERROR", "FAILURE", "FAILED"):
                self.last_error = {"path": path, "http_status": getattr(resp, "status", 200),
                                   "message": "Site24x7 rejected the API request."}
            else:
                self.last_error = None
            return result
        except Exception as e:
            self.last_error = _describe_api_error(path, e, self.s247_base_url, (self.device_key,))
            logger.error("Site24x7 API request failed (%s): %s", path, self.last_error["message"])
            try:
                from shared.debug_logger import log_event
                log_event("error", "Site24x7Client",
                          f"API request failed: {path} — {self.last_error['message']}",
                          {"url": path, "method": method, "error": str(e),
                           "error_type": type(e).__name__,
                           "http_status": self.last_error.get("http_status")})
            except Exception:
                pass
            return None

    # ─── Azure Log Type Management ───────────────────────────────────────

    # SITE24X7_BASE_URL uses www.* (user-facing), but servlet API calls
    # must go to plus.* (internal AppLog server).
    _API_DOMAIN_MAP = {
        "www.site24x7.com": "plus.site24x7.com",
        "www.site24x7.in": "plus.site24x7.in",
        "www.site24x7.eu": "plus.site24x7.eu",
        "www.site24x7.net.au": "plus.site24x7.net.au",
        "www.site24x7.cn": "plus.site24x7.cn",
        "www.site24x7.jp": "plus.site24x7.jp",
        "www.site24x7.ca": "plus.site24x7.ca",
        "www.site24x7.uk": "plus.site24x7.uk",
        "www.site24x7.sa": "plus.site24x7.sa",
        "www.site24x7.ae": "plus.site24x7.ae",
        "www.site24x7.sg": "plus.site24x7.sg",
    }

    # Upload domain mapping per Site24x7 data center.
    # SITE24X7_BASE_URL → upload subdomain used by _send_logs_to_s247().
    _UPLOAD_DOMAIN_MAP = {
        "site24x7.com": "logc.site24x7.com",
        "site24x7.in": "logc.site24x7.in",
        "site24x7.eu": "logc.site24x7.eu",
        "site24x7.net.au": "logc.site24x7.net.au",
        "site24x7.cn": "logc.site24x7.cn",
        "site24x7.jp": "logc.site24x7.jp",
        "site24x7.ca": "logc.site24x7.ca",
        "site24x7.uk": "logc.site24x7.uk",
        "site24x7.sa": "logc.site24x7.sa",
        "site24x7.ae": "logc.site24x7.ae",
        "site24x7.sg": "logc.site24x7.sg",
    }

    def _get_upload_domain(self) -> str:
        """Derive the log upload domain from SITE24X7_BASE_URL.

        Override with SITE24X7_UPLOAD_DOMAIN env var for local testing
        (e.g., pointing to a mock server).
        """
        override = os.environ.get("SITE24X7_UPLOAD_DOMAIN", "")
        if override:
            return override
        for base_domain, upload_domain in self._UPLOAD_DOMAIN_MAP.items():
            if base_domain in self.s247_base_url:
                return upload_domain
        return "logc.site24x7.com"

    def _get_api_base_url(self) -> str:
        """Derive the AppLog API base URL from SITE24X7_BASE_URL.

        Maps www.site24x7.* → plus.site24x7.* for servlet API calls.
        Falls back to SITE24X7_BASE_URL if no mapping found (e.g., local testing).
        """
        for www_domain, plus_domain in self._API_DOMAIN_MAP.items():
            if www_domain in self.s247_base_url:
                return self.s247_base_url.replace(www_domain, plus_domain)
        return self.s247_base_url

    def get_supported_log_types(self) -> Optional[Dict]:
        """Fetch supported Azure log types from Site24x7.

        Calls GET /applog/azure/logtype_supported?deviceKey=...

        Returns dict with 'supported_types' array containing
        {logtype, display_name, log_categories?} objects.
        """
        result = self._make_s247_request("/applog/azure/logtype_supported")
        if result and str(result.get("status", "")).upper() == "SUCCESS":
            return result
        logger.error("Failed to get supported log types: %s", result)
        return None

    def create_log_type(
        self, category: str, fallback_names: Optional[List[str]] = None,
    ) -> Optional[Dict]:
        """Create/check a single Azure log type via /applog/logtype.

        Calls GET /applog/logtype?deviceKey=...&logType={category}
        The server auto-creates the log type if it's a recognized Azure type.

        If the primary name fails and fallback_names are provided, tries each
        fallback in order (e.g., display_name variants).  This handles the case
        where the server knows the type under a different name.

        Returns a sourceConfig-compatible dict (with apiKey, uploadDomain,
        logType, jsonPath, dateFormat, dateField, filterConfig) ready for
        use by post_logs(), or None on failure.
        """
        import time

        try:
            from shared.debug_logger import log_event as _dbg
        except Exception:
            _dbg = lambda *a, **kw: None

        # Build the list of names to try: primary first, then fallbacks
        names_to_try = [category.replace("-", "").replace("_", "").replace(" ", "").lower()]
        if fallback_names:
            for fb in fallback_names:
                normalized_fb = fb.replace("-", "").replace("_", "").replace(" ", "").lower()
                if normalized_fb not in names_to_try:
                    names_to_try.append(normalized_fb)

        def _is_valid_logtype_response(r):
            if not r:
                return False
            if r.get("logType"):
                return True
            if str(r.get("status", "")).upper() == "SUCCESS":
                return True
            return False

        last_result = None
        for attempt_name in names_to_try:
            _dbg("info", "Site24x7Client",
                 f"create_log_type: trying '{attempt_name}' (raw='{category}')")

            t0 = time.time()
            result = self._make_s247_request(
                "/applog/logtype",
                params={"logType": attempt_name},
            )
            elapsed = time.time() - t0
            last_result = result

            _dbg("info", "Site24x7Client",
                 f"create_log_type: '{attempt_name}' took {elapsed:.1f}s, "
                 f"result_keys={list(result.keys()) if result else None}")

            if _is_valid_logtype_response(result):
                if not result.get("apiUpload"):
                    logger.warning("Log type '%s' does not allow API upload", attempt_name)
                    continue
                return self._build_source_config(result, attempt_name)

            # First attempt failed — retry once (server may auto-create on first call)
            _dbg("warning", "Site24x7Client",
                 f"create_log_type: '{attempt_name}' invalid, "
                 f"result={str(result)[:200]}. Retrying...")
            time.sleep(2)

            t1 = time.time()
            result = self._make_s247_request(
                "/applog/logtype",
                params={"logType": attempt_name},
            )
            elapsed2 = time.time() - t1
            last_result = result

            _dbg("info", "Site24x7Client",
                 f"create_log_type: '{attempt_name}' retry took {elapsed2:.1f}s, "
                 f"result_keys={list(result.keys()) if result else None}")

            if _is_valid_logtype_response(result):
                if not result.get("apiUpload"):
                    logger.warning("Log type '%s' does not allow API upload", attempt_name)
                    continue
                return self._build_source_config(result, attempt_name)

            logger.info(
                "Log type '%s' not recognized by server — trying next fallback",
                attempt_name,
            )

        # All names exhausted
        _dbg("error", "Site24x7Client",
             f"create_log_type: ALL attempts FAILED for '{category}' "
             f"(tried {names_to_try}), last_result={str(last_result)[:200]}")
        logger.error(
            "Failed to create/check log type for '%s' (tried %s): %s",
            category, names_to_try, last_result,
        )
        return None

    def _build_source_config(self, result: Dict, normalized: str) -> Dict:
        """Build a sourceConfig dict from a /applog/logtype response."""
        source_config = {
            "apiKey": self.device_key,
            "logType": result.get("logType", normalized),
            "uploadDomain": self._get_upload_domain(),
            "dateField": result.get("dateField", "time"),
            "dateFormat": result.get("dateFormat", "%Y-%m-%dT%H:%M:%S.%f"),
        }

        if "json_path" in result:
            source_config["jsonPath"] = result["json_path"]
        elif "jsonPath" in result:
            source_config["jsonPath"] = result["jsonPath"]

        if "filterConfig" in result:
            source_config["filterConfig"] = result["filterConfig"]
        if "masking" in result:
            source_config["maskingConfig"] = result["masking"]
        elif "maskingConfig" in result:
            source_config["maskingConfig"] = result["maskingConfig"]
        if "hashing" in result:
            source_config["hashingConfig"] = result["hashing"]
        elif "hashingConfig" in result:
            source_config["hashingConfig"] = result["hashingConfig"]
        if "derived" in result:
            source_config["derivedConfig"] = result["derived"]
        elif "derivedConfig" in result:
            source_config["derivedConfig"] = result["derivedConfig"]

        return source_config

    def create_log_types(
        self,
        categories: List[str],
        supported_types: Optional[Dict] = None,
    ) -> Optional[List[Dict]]:
        """Create/check multiple Azure log types via /applog/logtype.

        Uses parallel threads, since each call can take several seconds.
        When supported_types is provided, builds fallback names from the
        display_name so the server can match even if the primary name isn't
        recognized (e.g., 'joblogs' → fallback 'automationrunbookjobs').

        Returns list of dicts with 'category' (S247_{name}) and 'sourceConfig',
        plus 'errors' list with details of any failures.
        """
        if not categories:
            return []

        from concurrent.futures import as_completed
        from shared.log_context import thread_pool

        results = []
        errors = []

        def _fallback_names(category):
            """Build fallback name list from supported_types."""
            if not supported_types:
                return None
            normalized = category.replace("-", "").replace("_", "").replace(" ", "").lower()
            info = supported_types.get(normalized, {})
            display = info.get("display_name", "")
            if display:
                return [display]
            return None

        def _create_one(category):
            config = self.create_log_type(category, fallback_names=_fallback_names(category))
            if config:
                return {"category": f"S247_{category}", "sourceConfig": config, "error": None}
            error_detail = {
                "category": category,
                "message": f"Server did not recognize log type '{category}'",
            }
            logger.warning("Skipping category '%s' — no config returned", category)
            return {"category": None, "sourceConfig": None, "error": error_detail}

        with thread_pool(5) as executor:
            futures = {executor.submit(_create_one, cat): cat for cat in categories}
            for future in as_completed(futures):
                category = futures[future]
                try:
                    result = future.result()
                except Exception as e:
                    # Don't let one category's failure abort the whole batch
                    logger.error(
                        "create_log_types: uncaught exception for '%s': %s",
                        category, e,
                    )
                    errors.append({
                        "category": category,
                        "message": f"Unexpected error: {e}",
                    })
                    continue
                if result and result.get("sourceConfig"):
                    results.append(result)
                elif result and result.get("error"):
                    errors.append(result["error"])

        # Attach errors to the result for the caller to inspect.
        # If every create failed, still surface the errors via a sentinel
        # entry so the caller (DiagSettingsManager) can log them and
        # continue the scan without thinking the server is unreachable.
        if results:
            results[0]["_errors"] = errors
            return results
        if errors:
            return [{"category": None, "sourceConfig": None, "_errors": errors}]
        return None

    def register_collector(self, fields: Dict[str, str], timeout: float = 60) -> bool:
        """POST this collector's details to Site24x7 (see shared/registration.py).

        Unlike the GET helpers, the Device Key and function key go in the
        form body so they never appear in URLs or access logs.
        """
        if not self.device_key:
            logger.error("SITE24X7_API_KEY not configured")
            return False
        body = urllib.parse.urlencode({"deviceKey": self.device_key, **fields}).encode()
        req = urllib.request.Request(
            f"{self._get_api_base_url()}/applog/azure/register_collector",
            data=body, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "application/json"},
        )
        try:
            _require_https(req.full_url)
            with _KEYED_OPENER.open(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8"))
            if str(result.get("status", "")).lower() == "success":
                return True
            logger.error("Site24x7 collector registration rejected: %s",
                         str(result.get("message", ""))[:200])
            return False
        except urllib.error.HTTPError as e:
            logger.error("Site24x7 collector registration failed: HTTP %s", e.code)
            return False
        except Exception as e:
            logger.error("Site24x7 collector registration failed: %s", type(e).__name__)
            return False

    def preflight_check(self) -> Dict:
        """Quick connectivity check — call before a scan to validate the
        Site24x7 API path. Uses the supported-types endpoint because it
        only validates the device key + reachability and never returns
        "Log Type Not Found" for a probe value that may not exist on the
        server. Returns dict with 'ok' bool, 'latency_ms', and 'error'."""
        t0 = time.time()
        try:
            result = self._make_s247_request("/applog/azure/logtype_supported")
            latency = int((time.time() - t0) * 1000)
            if result and str(result.get("status", "")).upper() == "SUCCESS":
                return {"ok": True, "latency_ms": latency}
            return {
                "ok": False,
                "latency_ms": latency,
                "error": f"Unexpected response: {str(result)[:200]}",
            }
        except Exception as e:
            return {
                "ok": False,
                "latency_ms": int((time.time() - t0) * 1000),
                "error": f"{type(e).__name__}: {e}",
            }

    # ─── Log Upload (from log_sender.py) ─────────────────────────────────

    last_unparsed = 0
    # HTTP status of a batch Site24x7 refused for good (a retry cannot fix it), else 0.
    last_rejected = 0
    # True once Site24x7 refused the Device Key (401/403) during this client's lifetime.
    upload_refused = False
    # Last actual upload attempt only; config errors/empty runs are not connectivity probes.
    last_upload_status = None
    last_upload_http_status = None
    # time.monotonic() after which no upload may still be running (set by the processor).
    upload_deadline: Optional[float] = None

    def post_logs(self, source_config_b64: str, log_events: List[Dict]) -> bool:
        """Parse and POST logs to Site24x7 using the log_sender.py flow.

        Args:
            source_config_b64: Base64-encoded sourceConfig JSON
            log_events: Raw log event records from Azure diagnostic logs
        """
        self.last_rejected = 0
        self.last_upload_status = None
        self.last_upload_http_status = None
        if not self.circuit_breaker.can_execute():
            logger.warning("Circuit breaker OPEN — skipping log POST")
            return False

        self.rate_limiter.acquire()

        try:
            config = json.loads(b64decode(source_config_b64).decode("utf-8"))

            # Always use the live upload domain and API key (blob configs may
            # have stale values from an earlier scan or different environment)
            config["uploadDomain"] = self._get_upload_domain()
            config["apiKey"] = self.device_key

            # Prepare masking/hashing/derived configs
            masking_config = config.get("maskingConfig")
            hashing_config = config.get("hashingConfig")
            derived_eval = config.get("derivedConfig")
            derived_fields = None

            if derived_eval:
                derived_fields = {}
                for key in derived_eval:
                    derived_fields[key] = []
                    for values in derived_eval[key]:
                        derived_fields[key].append(
                            _compile_config_pattern(values.replace("\\\\", "\\").replace("?<", "?P<"))
                        )

            if masking_config:
                for key in masking_config:
                    masking_config[key]["regex"] = _compile_config_pattern(masking_config[key]["regex"])

            if hashing_config:
                for key in hashing_config:
                    hashing_config[key]["regex"] = _compile_config_pattern(hashing_config[key]["regex"])

            if "filterConfig" in config:
                for field in config["filterConfig"]:
                    temp = []
                    for value in config["filterConfig"][field]["values"]:
                        temp.append(_compile_config_pattern(value))
                    config["filterConfig"][field]["values"] = "|".join(
                        x.pattern for x in temp
                    )

            # Parse logs
            parsed_lines, log_size = _json_log_parser(
                log_events, config, masking_config, hashing_config, derived_fields
            )
            # Reported to the processor as dropped (they will never be sent).
            self.last_unparsed = _json_log_parser.unparsed

            if not parsed_lines:
                logger.info("No parsed lines to upload after filtering")
                self.circuit_breaker.record_success()
                return True

        except Exception as e:
            # The log type's own configuration is broken: only this batch waits (it is
            # re-read next run), and Site24x7 is not blamed, so other uploads go on.
            self._report_upload_failure(e, len(log_events), "configuration")
            return False

        timeout = UPLOAD_TIMEOUT_SEC
        if self.upload_deadline is not None:
            remaining = self.upload_deadline - time.monotonic()
            if remaining < MIN_UPLOAD_SEC:
                # Too little time left to finish: retried next run, not counted against Site24x7.
                logger.info("Run deadline reached — upload left for the next run")
                return False
            timeout = min(timeout, remaining)

        try:
            # Compress and upload
            gzipped = gzip.compress(json.dumps(parsed_lines).encode())
            upload_id = _send_logs_to_s247(config, gzipped, log_size, timeout)
        except urllib.error.HTTPError as e:
            # The upload server answers 400, not 401, to an unknown Device Key (a
            # rotated key, a reset account, another data centre). Dropping those
            # batches as malformed would lose every log; they are retried instead.
            key_refused = e.code in (401, 403) or (e.code == 400 and self.device_key_refused())
            self.last_upload_status = "refused" if key_refused else "failed"
            self.last_upload_http_status = e.code
            if key_refused:
                self.upload_refused = True
                self.circuit_breaker.record_failure()
            elif e.code in REJECTED_UPLOAD_STATUSES:
                self.last_upload_status = "rejected"
                # Site24x7 answered and refused this payload: it is reachable, so the
                # breaker is not tripped, and the caller drops (or splits) the batch.
                self.last_rejected = e.code
                self.circuit_breaker.record_success()
            else:
                self.circuit_breaker.record_failure()
            self._report_upload_failure(e, len(log_events), f"HTTP {e.code}")
            return False
        except Exception as e:
            self.last_upload_status = "failed"
            self.circuit_breaker.record_failure()
            self._report_upload_failure(e, len(log_events), "connection")
            return False

        self.circuit_breaker.record_success()
        self.last_upload_status = "ok"
        self.last_upload_http_status = 200
        logger.info("Uploaded %d log records to Site24x7 (log type %s, upload %s)",
                    len(parsed_lines), config.get("logType", ""), upload_id)
        return True

    # Checked once per client (one processing run): whether Site24x7 refuses this Device Key.
    _key_check: Optional[bool] = None

    def device_key_refused(self) -> bool:
        """Whether Site24x7's API refuses the Device Key. Asked when an upload
        answers 400, which the upload server also sends for an unknown key. True
        when the key is refused, and also when the answer is unknown (no answer):
        retrying a good batch costs a run, dropping it loses it."""
        if self._key_check is None:
            result = self._make_s247_request("/applog/azure/logtype_supported")
            accepted = bool(result) and str(result.get("status", "")).upper() == "SUCCESS"
            self._key_check = not accepted
            if self._key_check:
                logger.error("Site24x7 refuses the Device Key (or cannot be asked); uploads are retried")
        return self._key_check

    def _report_upload_failure(self, error: Exception, record_count: int, cause: str) -> None:
        logger.error("Failed to post logs to Site24x7 (%s): %s", cause, error)
        try:
            from shared.debug_logger import log_event
            log_event("error", "Site24x7Client",
                      f"Log upload failed ({cause}): {error}",
                      {"error": str(error), "error_type": type(error).__name__, "cause": cause,
                       "record_count": record_count,
                       "circuit_breaker_state": self.circuit_breaker.state})
        except Exception:
            pass

    def get_general_log_type_config(self) -> Optional[str]:
        """Get the general catch-all log type config (base64)."""
        return os.environ.get("S247_GENERAL_LOGTYPE")


# ─── Log Parsing Functions (extracted from log_sender.py) ────────────────


_ISO_TIMESTAMP = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$"
)


# The GET calls that carry the Device Key, and the POST form of each (key in the body).
_POST_FORMS = {
    "/applog/azure/logtype_supported": "/applog/azure/logtype_supported",
    "/applog/logtype": "/applog/azure/logtype",
}


def _describe_api_error(path: str, error: Exception, base_url: str, secrets=()) -> Dict:
    """Actionable, secret-free description of a failed Site24x7 API call."""
    from shared.redaction import redact_text

    status, body = None, ""
    if isinstance(error, urllib.error.HTTPError):
        status = error.code
        try:
            body = error.read(300).decode("utf-8", "replace").strip()
        except Exception:
            body = ""
    if "INVALID_DEVICE_KEY" in body.upper():
        message = (f"Site24x7 rejected the Device Key (INVALID_DEVICE_KEY). Use a Device Key "
                   f"from the Site24x7 data centre this collector points to ({base_url}).")
    elif status is not None:
        message = f"Site24x7 returned HTTP {status} for {path}" + (f": {body[:120]}" if body else "")
    else:
        message = f"Site24x7 API call to {path} failed: {type(error).__name__}"
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    return {"path": path, "http_status": status, "message": redact_text(message)}


def _parse_iso_timestamp(datetime_string) -> Optional[datetime.datetime]:
    """Azure emits ISO-8601 with 0-7 fraction digits; strptime %f needs 1-6."""
    match = _ISO_TIMESTAMP.match(str(datetime_string).strip())
    if not match:
        return None
    day, clock, fraction, zone = match.groups()
    zone = "+00:00" if zone in (None, "Z") else zone
    if ":" not in zone:
        zone = zone[:3] + ":" + zone[3:]
    fraction = ((fraction or "") + "000000")[:6]
    try:
        return datetime.datetime.fromisoformat(f"{day}T{clock}.{fraction}{zone}")
    except ValueError:
        return None


def _get_timestamp(datetime_string: str, format_string: str) -> int:
    """Epoch millis, or 0 when the value cannot be parsed (caller must not send 0)."""
    try:
        # ISO 8601 first, with its offset: cutting the string to 26 characters
        # for strptime dropped "+05:30" and read local time as UTC.
        datetime_data = _parse_iso_timestamp(datetime_string)
        if datetime_data is None:
            try:
                datetime_data = datetime.datetime.strptime(
                    datetime_string[:26], format_string
                )
            except (TypeError, ValueError):
                return 0
        timestamp = (
            calendar.timegm(datetime_data.utctimetuple()) * 1000
            + int(datetime_data.microsecond / 1000)
        )
        return int(timestamp)
    except Exception:
        return 0


def _get_json_value(obj, key, datatype=None):
    """Resolve literal or dotted diagnostic fields without depending on key casing."""
    if not isinstance(obj, dict):
        return None
    resolved_key = key if key in obj else next(
        (candidate for candidate in obj
         if isinstance(candidate, str) and candidate.lower() == key.lower()),
        None,
    )
    if resolved_key is not None:
        if datatype and datatype == "json-object":
            arr_json = []
            child_obj = obj[resolved_key]
            if isinstance(child_obj, str):
                try:
                    child_obj = json.loads(child_obj, strict=False)
                except Exception:
                    child_obj = json.loads(
                        child_obj.replace("\\", "\\\\"), strict=False
                    )
            for child_key in child_obj:
                arr_json.append({"key": child_key, "value": str(child_obj[child_key])})
            return arr_json
        else:
            return obj[resolved_key]
    elif "." in key:
        parent_key = key[: key.index(".")]
        child_key = key[key.index(".") + 1 :]
        child_obj = _get_json_value(obj, parent_key)
        if child_obj is None:
            return None
        if isinstance(child_obj, str):
            try:
                child_obj = json.loads(child_obj, strict=False)
            except Exception:
                child_obj = json.loads(
                    child_obj.replace("\\", "\\\\"), strict=False
                )
        return _get_json_value(child_obj, child_key, datatype)
    return None


# Longest filter / masking / hashing / derived-field pattern accepted from a log type's config.
# A longer one fails only that log type's batch, like an invalid pattern.
MAX_CONFIG_PATTERN_LEN = 2000


def _compile_config_pattern(pattern):
    if not isinstance(pattern, str) or len(pattern) > MAX_CONFIG_PATTERN_LEN:
        raise ValueError("log type pattern missing or longer than %d characters" % MAX_CONFIG_PATTERN_LEN)
    return re.compile(pattern)


def _is_filters_matched(formatted_line: Dict, config: Dict) -> bool:
    if "filterConfig" in config:
        for field in config["filterConfig"]:
            if field in formatted_line:
                if re.findall(
                    config["filterConfig"][field]["values"],
                    str(formatted_line[field]),
                ):
                    val = True
                else:
                    val = False
                if config["filterConfig"][field]["match"] ^ val:
                    return False
    return True


def _replace_matches(value: str, regex, replace) -> str:
    """Replace each capture group of every match (the whole match when the
    pattern has no groups) with ``replace(matched_text)``."""
    groups = range(1, regex.groups + 1) if regex.groups else (0,)
    spans = []
    for matcher in regex.finditer(value):
        for g in groups:
            if matcher.group(g):
                spans.append((matcher.start(g), matcher.end(g)))
    for start, end in sorted(set(spans), reverse=True):
        value = value[:start] + replace(value[start:end]) + value[end:]
    return value


def _transform_fields(formatted_line: Dict, rules: Dict, replace, fallback) -> int:
    """Apply masking/hashing rules field by field. Fails closed: if a rule
    cannot be applied, the whole field is replaced by ``fallback(value)`` so the
    original value is never sent. Returns the size change (old - new)."""
    adjust_total = 0
    for field, rule in rules.items():
        if field not in formatted_line:
            continue
        original = str(formatted_line[field])
        try:
            transformed = _replace_matches(original, rule["regex"], lambda text: replace(rule, text))
        except Exception as e:
            logger.warning("Masking/hashing rule for field %s failed (%s); field withheld",
                           field, type(e).__name__)
            transformed = fallback(rule, original)
        formatted_line[field] = transformed
        adjust_total += len(original) - len(transformed)
    return adjust_total


def _apply_masking(formatted_line: Dict, masking_config: Dict) -> int:
    return _transform_fields(
        formatted_line, masking_config,
        replace=lambda rule, text: str(rule.get("string", "")),
        fallback=lambda rule, text: str(rule.get("string", "")) if isinstance(rule, dict) else "",
    )


def _apply_hashing(formatted_line: Dict, hashing_config: Dict) -> int:
    sha = lambda text: hashlib.sha256(text.encode("utf-8")).hexdigest()  # noqa: E731
    return _transform_fields(
        formatted_line, hashing_config,
        replace=lambda rule, text: sha(text),
        fallback=lambda rule, text: sha(text),
    )


def _apply_derived_fields(
    formatted_line: Dict, derived_fields: Dict
) -> int:
    added_size = 0
    try:
        for items in derived_fields:
            for each in derived_fields[items]:
                if items in formatted_line:
                    match_derived = each.search(str(formatted_line[items]))
                    if match_derived:
                        match_derived_field = match_derived.groupdict(default="-")
                        formatted_line.update(match_derived_field)
                        for field_name in match_derived_field:
                            added_size += len(str(formatted_line[field_name]))
                        break
    except Exception:
        traceback.print_exc()
    return added_size


def _json_log_parser(
    log_events: List[Dict],
    config: Dict,
    masking_config: Optional[Dict],
    hashing_config: Optional[Dict],
    derived_fields: Optional[Dict],
) -> Tuple[List[Dict], int]:
    """Parse raw Azure diagnostic log events using jsonPath config.

    Events that cannot be parsed are counted in ``_json_log_parser.unparsed``
    of the last call (they are skipped: a retry cannot fix them)."""
    log_size = 0
    parsed_lines = []
    _json_log_parser.unparsed = 0
    date_format = config.get("dateFormat", "%Y-%m-%dT%H:%M:%S.%f")
    date_field = config.get("dateField", "time")
    # The log source in AppLogs is this collector's Function App, so the logs
    # one collector pushed can be queried on their own (s247agentuid="<app>").
    source = os.environ.get("WEBSITE_SITE_NAME", "").strip()

    for event_obj in log_events:
        try:
            formatted_line = {}
            json_log_size = 0

            for path_obj in config.get("jsonPath", []):
                key = path_obj.get("key") or path_obj.get("name", "")
                datatype = path_obj.get("type")
                value = _get_json_value(event_obj, key, datatype)
                if value is None and key.lower() == "time":
                    # Application Gateway firewall records carry only "timeStamp".
                    value = _get_json_value(event_obj, "timeStamp", datatype)
                if value is not None:
                    formatted_line[path_obj["name"]] = value
                    json_log_size += len(str(value))

            if not _is_filters_matched(formatted_line, config):
                continue

            log_size += json_log_size

            # Add timestamp
            event_time = _get_json_value(formatted_line, date_field)
            if event_time is None:
                event_time = _get_json_value(event_obj, date_field)
            if event_time is None and str(date_field).lower() == "time":
                event_time = _get_json_value(event_obj, "timeStamp")
            if event_time is not None:
                event_ms = _get_timestamp(event_time, date_format)
                if event_ms > 0:  # epoch 0 would file the record under 1970
                    formatted_line["_zl_timestamp"] = event_ms

            # Source = the Function App; outside Azure (no WEBSITE_SITE_NAME)
            # fall back to the record's resource group.
            if source:
                formatted_line["s247agentuid"] = source
            if "resourceId" in event_obj:
                parts = event_obj["resourceId"].split("/")
                if not source and len(parts) > 4:
                    formatted_line["s247agentuid"] = parts[4]
                event_obj["resourceId"] = event_obj["resourceId"].lower()

            # Apply transformations
            if masking_config:
                log_size -= _apply_masking(formatted_line, masking_config)
            if hashing_config:
                log_size -= _apply_hashing(formatted_line, hashing_config)
            if derived_fields:
                log_size += _apply_derived_fields(formatted_line, derived_fields)

            parsed_lines.append(formatted_line)

        except Exception as e:
            # Never log the record itself: it is customer data, not yet masked.
            logger.warning("Unable to parse event (%s)", type(e).__name__)
            _json_log_parser.unparsed += 1

    return parsed_lines, log_size


def _send_logs_to_s247(config: Dict, gzipped_data: bytes, log_size: int,
                       timeout: float = 120) -> str:
    """POST gzipped log data to Site24x7 upload endpoint; returns the upload id."""
    header_obj = {
        "X-DeviceKey": config["apiKey"],
        "X-LogType": config["logType"],
        "X-StreamMode": "1",
        # The records are already parsed. The upload server skips parsing when this header
        # is present (any value); it adds it itself for gzip JSON uploads, so this only
        # makes that explicit.
        "X-Parsed-Logs": "true",
        "Log-Size": str(log_size),
        "Content-Type": "application/json",
        "Content-Encoding": "gzip",
        "User-Agent": "AZURE-DiagLogs-Function",
    }
    upload_domain = config['uploadDomain']
    upload_url = f"https://{upload_domain}/upload"
    request = urllib.request.Request(upload_url, headers=header_obj)
    response = _KEYED_OPENER.open(request, data=gzipped_data, timeout=timeout)
    resp_headers = dict(response.getheaders())
    upload_id = resp_headers.get("x-uploadid", "unknown")

    if response.status != 200:
        # Only 200 means accepted; anything else must not advance the checkpoint.
        logger.error("%s: Upload failed — status=%d", upload_id, response.status)
        raise RuntimeError(f"Site24x7 upload answered HTTP {response.status}")
    return upload_id
