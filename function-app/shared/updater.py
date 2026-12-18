"""Self-update logic for the Function App.

Checks a remote endpoint for newer versions and deploys updates
automatically using the Azure Management API (OneDeploy on the Flex
Consumption plan).

Supports these forms of UPDATE_CHECK_URL (HTTPS only):

1. **Direct version.json** on your own host (not on github.com) — a JSON file with:
   ``{"version": "1.1.0", "package_url": "https://<same host>/...", "sha256": "...",
   "published_at": "2026-01-01T00:00:00Z", "release_notes": "..."}``

2. **GitHub Releases API** — the ``/releases/latest`` endpoint, e.g.
   ``https://api.github.com/repos/owner/repo/releases/latest``
   The release tag must be ``vX.Y.Z`` and have a ``s247-function-app.zip``
   asset attached.  A ``version.json`` asset is also accepted.

3. **GitHub shorthand** — just ``owner/repo`` (e.g. ``site24x7/azure-log-collector``).
   Automatically expanded to the GitHub Releases latest API URL.
"""

import ast
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests
from azure.identity import DefaultAzureCredential

logger = logging.getLogger(__name__)

VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"


def get_local_version() -> str:
    """Read the current version from the VERSION file."""
    try:
        return VERSION_FILE.read_text().strip()
    except Exception:
        return "0.0.0"


def parse_version(version_str: str) -> Tuple[int, ...]:
    """Parse a semver string into a comparable tuple.

    Handles pre-release suffixes so that:
      * ``0.1.0-alpha.2`` < ``0.1.0-alpha.3``
      * ``0.1.0-alpha.9`` < ``0.1.0-beta.1`` (alpha < beta per semver)
      * ``0.1.0-beta.5`` < ``0.1.0-rc.1``   (beta < rc)
      * ``0.1.0-rc.3``   < ``0.1.0``        (release beats pre-release)

    Returns a 6-tuple ``(major, minor, patch, stability, label_rank, pre_num)``
    where:
      * stability: 0 = pre-release, 1 = full release
      * label_rank: 0 for dev/unknown, 1 alpha, 2 beta, 3 rc (0 when
        stability=1 since full release has no label)
      * pre_num: numeric suffix of the pre-release identifier (0 if absent)

    For "0.1.0-alpha.3" → (0, 1, 0, 0, 1, 3)
    For "1.2.3"         → (1, 2, 3, 1, 0, 0)
    """
    _LABEL_RANK = {"dev": 0, "alpha": 1, "beta": 2, "rc": 3}
    try:
        stripped = version_str.strip().lstrip("v")
        parts = stripped.split("-", 1)
        core = tuple(int(x) for x in parts[0].split("."))
        if len(parts) == 1:
            # No pre-release — full release sorts higher.
            return core + (1, 0, 0)
        # Pre-release suffix: extract alphabetic label (alpha/beta/rc/…)
        # AND numeric suffix.  Segments can be "alpha" + "3" (dot-separated)
        # or "alpha3" (fused), so scan every dot-separated segment.
        pre = parts[1]
        label = ""
        pre_num = 0
        for seg in pre.split("."):
            if seg.isdigit():
                pre_num = int(seg)
                continue
            m = re.match(r"^([A-Za-z]+)(\d+)?$", seg)
            if m:
                if not label:
                    label = m.group(1).lower()
                if m.group(2) is not None:
                    pre_num = int(m.group(2))
        rank = _LABEL_RANK.get(label, 0)
        return core + (0, rank, pre_num)
    except (ValueError, AttributeError):
        return (0, 0, 0, 0, 0, 0)


def _resolve_update_url(raw_url: str) -> str:
    """Resolve shorthand ``owner/repo`` to full GitHub API URL.

    If the URL is already a full HTTP URL it is returned as-is.
    """
    raw_url = raw_url.strip()
    if raw_url.startswith(("http://", "https://")):
        return raw_url
    # Treat as GitHub owner/repo shorthand. Channel controls which endpoint:
    #   stable     → /releases/latest (GitHub auto-excludes pre-releases)
    #   prerelease → /releases        (returns all, we take the first)
    if re.match(r"^[\w.-]+/[\w.-]+$", raw_url):
        channel = os.environ.get("UPDATE_CHANNEL", "stable").strip().lower()
        if channel == "prerelease":
            return f"https://api.github.com/repos/{raw_url}/releases?per_page=5"
        return f"https://api.github.com/repos/{raw_url}/releases/latest"
    return raw_url


_GITHUB_SOURCE_FORM = ("A GitHub update source must be owner/repo or a Releases API URL "
                       "(https://api.github.com/repos/<owner>/<repo>/releases/latest), not a file or page URL")


def _parse_release_time(value) -> Optional[datetime]:
    """A time with a time zone, or None when it is missing or unreadable."""
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _release_changed_at(data: Dict, assets_used: List[Dict]) -> str:
    """When the release last changed: the newest of its publication and of the
    upload of each file the update uses. Replacing a file of an old release
    therefore restarts the age gate. Empty when any of these times is missing
    or unreadable, which the age gate treats as too young."""
    times = [_parse_release_time(data.get("published_at"))]
    times += [_parse_release_time(asset.get("updated_at")) for asset in assets_used]
    if any(t is None for t in times):
        return ""
    return max(times).isoformat()


def _parse_github_release(data: Dict, update_url: str = "") -> Optional[Dict]:
    """Extract version info from a GitHub Releases API response."""
    tag = data.get("tag_name", "")
    version = tag.lstrip("v")
    if not version:
        return None
    if data.get("draft"):
        logger.error("GitHub release %s is a draft; refusing the release", tag)
        return None

    assets: List[Dict] = [a for a in data.get("assets", []) if isinstance(a, dict)]
    is_prerelease = bool(data.get("prerelease", False))

    # Look for version.json asset first (has explicit package_url)
    for asset in assets:
        if asset.get("name") == "version.json":
            try:
                dl_url = asset.get("browser_download_url", "")
                if update_url:
                    ok, reason = _package_url_trusted(dl_url, update_url)
                    if not ok:
                        raise ValueError(f"version.json address refused: {reason}")
                resp = _get_checked(dl_url, lambda u: _download_hop_allowed(u, update_url), timeout=30)
                try:
                    resp.raise_for_status()
                    info = resp.json()
                finally:
                    resp.close()
                if not isinstance(info, dict):
                    raise ValueError("version.json is not an object")
            except Exception as e:
                logger.debug("Could not read the version.json asset (%s); falling back to zip detection",
                             type(e).__name__)
                break
            # The release's own version, date and pre-release flag come from
            # GitHub, never from the asset: an edited version.json must not be
            # able to backdate itself past the age gate or leave the pre-release
            # channel.
            if str(info.get("version", "")).lstrip("v") != version:
                logger.error("version.json of release %s names version %s; refusing the release",
                             tag, info.get("version"))
                return None
            # The package must be a file of this same release, so its upload
            # time is known and counts toward the release's age.
            package_asset = next((a for a in assets
                                  if a.get("browser_download_url")
                                  and a.get("browser_download_url") == info.get("package_url")), None)
            if package_asset is None:
                logger.error("version.json of release %s names a package that is not a file of that release; "
                             "refusing the release", tag)
                return None
            info["version"] = version
            info["published_at"] = _release_changed_at(data, [asset, package_asset])
            info["prerelease"] = is_prerelease
            return info

    # Fall back to finding the zip asset directly
    zip_asset = next((a for a in assets
                      if a.get("name", "").endswith(".zip") and "function-app" in a.get("name", "").lower()), None)
    if zip_asset is None:
        # Accept any .zip asset
        zip_asset = next((a for a in assets if a.get("name", "").endswith(".zip")), None)
    if zip_asset is None or not zip_asset.get("browser_download_url"):
        logger.error("GitHub release %s has no zip asset", tag)
        return None

    return {
        "version": version,
        "package_url": zip_asset["browser_download_url"],
        "release_notes": data.get("body", ""),
        "published_at": _release_changed_at(data, [zip_asset]),
        "prerelease": is_prerelease,
    }


def fetch_remote_version(update_url: str) -> Optional[Dict]:
    """Fetch the remote version info from UPDATE_CHECK_URL.

    Supports both direct ``version.json`` and GitHub Releases API responses.
    Returns dict with ``version``, ``package_url``, ``release_notes`` or None.
    """
    resolved_url = _resolve_update_url(update_url)
    ok, reason = _source_url_ok(resolved_url)
    if not ok:
        logger.error("Update source refused: %s", reason)
        return None
    # A file inside a GitHub repository or release is not accepted as the update
    # source: its date and pre-release flag would come from the file itself.
    # GitHub sources go through the Releases API.
    if _github_repo_of((update_url or "").strip())[1] and urlparse(resolved_url).hostname != "api.github.com":
        logger.error(_GITHUB_SOURCE_FORM)
        return None

    try:
        headers = {"Accept": "application/json"}
        # The GitHub token goes to api.github.com only (exact host, over HTTPS).
        if (urlparse(resolved_url).hostname or "").lower() == "api.github.com":
            headers["Accept"] = "application/vnd.github+json"
            gh_token = os.environ.get("GITHUB_TOKEN", "")
            if gh_token:
                headers["Authorization"] = f"Bearer {gh_token}"

        # Redirects are followed only within the update source's own origin.
        resp = _get_checked(resolved_url, lambda u: _same_origin(u, resolved_url), timeout=30, headers=headers)
        try:
            resp.raise_for_status()
            data = resp.json()
        finally:
            resp.close()

        # /releases returns a list. We take the most recent — GitHub sorts DESC.
        # On the prerelease channel this naturally picks up alphas/betas.
        if isinstance(data, list):
            data = [r for r in data if isinstance(r, dict) and not r.get("draft")]
            if not data:
                logger.error("Releases list from %s is empty", resolved_url)
                return None
            data = data[0]
        if not isinstance(data, dict):
            logger.error("Update source %s did not return a JSON object", resolved_url)
            return None

        # Detect GitHub Releases API response (has tag_name field)
        if "tag_name" in data:
            return _parse_github_release(data, update_url)

        if _github_repo_of((update_url or "").strip())[1]:
            logger.error(_GITHUB_SOURCE_FORM)   # an api.github.com URL that is not a release
            return None

        # Direct version.json format
        if "version" not in data or "package_url" not in data:
            logger.error("Remote version.json missing 'version' or 'package_url'")
            return None
        return data

    except Exception as e:
        logger.error("Failed to fetch remote version from %s: %s", resolved_url, e)
        return None


def is_update_available(local_version: str, remote_version: str) -> bool:
    """Compare versions — returns True if remote is newer."""
    return parse_version(remote_version) > parse_version(local_version)


# ─── Supply-chain integrity (authenticity of the downloaded package) ─────────

# A GitHub package URL must be a release download of the update repository on
# github.com; github.com then redirects it to GitHub's download hosts, and only
# those redirects are followed.
_GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_API_HOSTS = _GITHUB_HOSTS | {"api.github.com"}
_GITHUB_DOWNLOAD_HOSTS = _GITHUB_HOSTS | {
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
}
_MAX_PACKAGE_REDIRECTS = 5
# A release package is about 20 MB; anything far larger is refused unread.
MAX_PACKAGE_BYTES = 150 * 1024 * 1024
MAX_UNPACKED_BYTES = 1024 * 1024 * 1024


def _sha256_of_file(path: str) -> str:
    """Stream a file through SHA-256 and return the lowercase hex digest."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _package_url_trusted(package_url: str, update_url: str) -> Tuple[bool, str]:
    """Decide whether ``package_url`` is safe to download and deploy.

    The AutoUpdater deploys whatever this URL serves as live code running under
    the Function App's managed identity, so the URL must be constrained.

    Enforced unconditionally:
      - **HTTPS only** — a plaintext package_url is MITM-able into RCE.

    Host policy, by configured update source (``UPDATE_CHECK_URL``):
      - **GitHub source** (``owner/repo`` shorthand, or a github.com /
        api.github.com URL of a repository): package_url must be a release
        download of that same repository,
        ``https://github.com/<owner>/<repo>/releases/download/...``, so a
        tampered version.json cannot point at another repository or host.
      - **Custom source**: package_url must share the update source's host — a
        custom version.json may only serve packages from its own origin.

    Returns ``(ok, reason)``; ``reason`` is empty on success.
    """
    if not isinstance(package_url, str):
        return False, "package_url is not text"
    try:
        pkg = urlparse(package_url.strip())
        pkg_port = pkg.port
    except ValueError:
        return False, "package_url is malformed"
    if pkg.scheme != "https":
        return False, f"package_url must use https (got '{pkg.scheme or 'no scheme'}')"
    pkg_host = (pkg.hostname or "").lower()
    if not pkg_host:
        return False, "package_url has no host"
    if pkg.username or pkg.password:
        return False, "package_url must not carry credentials"
    if _has_dot_segments(pkg.path):
        return False, "package_url path must not contain '.' or '..' segments"

    src = (update_url or "").strip()
    owner_repo, is_github = _github_repo_of(src)
    if is_github:
        if not owner_repo:
            return False, "update source is a GitHub URL without a repository"
        if pkg_host not in _GITHUB_HOSTS or pkg_port not in (None, 443):
            return False, f"package_url host '{pkg_host}' is not github.com"
        if not pkg.path.lower().startswith(f"/{owner_repo}/releases/download/"):
            return False, f"package_url is not a release download of update repo '{owner_repo}'"
        return True, ""

    # Fully custom source: package must come from the same origin (host and
    # port, over HTTPS) as version.json.
    ok, reason = _source_url_ok(src)
    if not ok:
        return False, reason
    if _origin(pkg) != _origin(urlparse(src)):
        return False, (
            f"package_url host '{pkg_host}' does not match update source host "
            f"'{(urlparse(src).hostname or '').lower()}' (host and port must be the same)"
        )
    return True, ""


def _origin(parsed) -> Tuple[str, int]:
    """Host and effective port of an https URL."""
    return (parsed.hostname or "").lower(), parsed.port or 443


def _source_url_ok(url: str) -> Tuple[bool, str]:
    """An update source (or redirect target) must be a plain HTTPS address:
    no credentials, no backslashes or whitespace that parsers read differently."""
    if not isinstance(url, str) or any(c in url for c in "\\ \t\r\n"):
        return False, "update source address is malformed"
    try:
        parsed = urlparse(url)
        parsed.port
    except ValueError:
        return False, "update source address is malformed"
    if parsed.scheme != "https" or not parsed.hostname:
        return False, "update source must be an https address"
    if parsed.username or parsed.password:
        return False, "update source must not carry credentials"
    return True, ""


def _same_origin(url: str, source_url: str) -> Tuple[bool, str]:
    """Whether a redirect stays on the source's own host and port over HTTPS."""
    ok, reason = _source_url_ok(url)
    if not ok:
        return False, reason
    if _origin(urlparse(url)) != _origin(urlparse(source_url)):
        return False, f"redirect to '{(urlparse(url).hostname or '').lower()}', outside the update source host"
    return True, ""


def _has_dot_segments(path: str) -> bool:
    """'.'/'..' segments (also percent-encoded or with backslashes) would let a
    path that starts with the repository resolve to another one."""
    decoded = path.lower().replace("%2e", ".").replace("%2f", "/").replace("%5c", "/").replace("\\", "/")
    return any(seg in (".", "..") for seg in decoded.split("/"))


def _github_repo_of(update_url: str) -> Tuple[str, bool]:
    """``(owner/repo in lower case, is_github)`` for an update source.

    ``is_github`` is True for the ``owner/repo`` shorthand and for plain HTTPS
    github.com / api.github.com URLs (exact host, no port or credentials);
    ``owner/repo`` is empty when such a URL names no repository.
    """
    if re.match(r"^[\w.-]+/[\w.-]+$", update_url):
        return update_url.lower(), True
    if not _source_url_ok(update_url)[0]:
        return "", False
    parsed = urlparse(update_url)
    host = (parsed.hostname or "").lower()
    if host not in _GITHUB_API_HOSTS or parsed.port not in (None, 443):
        return "", False
    parts = [p for p in parsed.path.lower().split("/") if p]
    if host == "api.github.com":
        parts = parts[1:] if parts[:1] == ["repos"] else []
    if len(parts) >= 2 and all(re.match(r"^[\w.-]+$", p) and p not in (".", "..") for p in parts[:2]):
        repo = parts[1][:-4] if parts[1].endswith(".git") and len(parts[1]) > 4 else parts[1]
        return f"{parts[0]}/{repo}", True
    return "", True


def _download_hop_allowed(url: str, update_url: str) -> Tuple[bool, str]:
    """Whether a redirect target may be followed while downloading a release file.

    GitHub source: a release download of the same repository on github.com, or
    one of GitHub's download hosts. Custom source: the source's own host and port.
    """
    ok, reason = _source_url_ok(url)
    if not ok:
        return False, f"redirect refused ({reason})"
    hop = urlparse(url)
    host = (hop.hostname or "").lower()
    src = (update_url or "").strip()
    owner_repo, is_github = _github_repo_of(src)
    if is_github:
        if hop.port not in (None, 443):
            return False, "redirect carries a port"
        if host in _GITHUB_HOSTS:
            if (not owner_repo or _has_dot_segments(hop.path)
                    or not hop.path.lower().startswith(f"/{owner_repo}/releases/download/")):
                return False, "redirect to another repository or page on github.com"
            return True, ""
        if host not in _GITHUB_DOWNLOAD_HOSTS:
            return False, f"redirect to '{host}', which is not a GitHub download host"
        return True, ""
    return _same_origin(url, src)


def _get_checked(url: str, hop_allowed, **kwargs):
    """GET that follows only the redirects ``hop_allowed(url)`` accepts.

    Returns the final response; the caller closes it.
    """
    for _ in range(_MAX_PACKAGE_REDIRECTS + 1):
        resp = requests.get(url, allow_redirects=False, **kwargs)
        if resp.status_code not in (301, 302, 303, 307, 308):
            return resp
        location = resp.headers.get("Location", "")
        resp.close()
        if not location:
            raise ValueError("download redirected without a location")
        url = urljoin(url, location)
        ok, reason = hop_allowed(url)
        if not ok:
            raise ValueError(f"download refused: {reason}")
    raise ValueError(f"download redirected more than {_MAX_PACKAGE_REDIRECTS} times")


def _download_package(package_url: str, update_url: str, dest) -> None:
    """Stream the package into ``dest``, following only allowed redirects."""
    resp = _get_checked(package_url, lambda u: _download_hop_allowed(u, update_url), timeout=300, stream=True)
    try:
        if resp.status_code != 200:
            raise ValueError(f"package download answered HTTP {resp.status_code}")
        size = 0
        for chunk in resp.iter_content(chunk_size=65536):
            size += len(chunk)
            if size > MAX_PACKAGE_BYTES:
                raise ValueError(f"package is larger than {MAX_PACKAGE_BYTES // (1024 * 1024)} MB")
            dest.write(chunk)
    finally:
        resp.close()


# ─── Safety helpers (prevent AutoUpdater from deploying a broken build) ──────

# Critical files that must be present and parseable. AutoUpdater refuses to
# deploy a zip missing any of these — that would brick the Function App.
_REQUIRED_FILES = (
    "function-app/host.json",
    "function-app/requirements.txt",
    "function-app/VERSION",
    "function-app/AutoUpdater/__init__.py",
    "function-app/AutoUpdater/function.json",
    "function-app/shared/updater.py",
)


def _release_too_young(published_at: str, min_age_minutes: int) -> bool:
    """True if the release is younger than ``min_age_minutes``.

    Lets ops notice and delete a bad release before it auto-propagates.
    A missing, unreadable or zone-less date counts as too young: the release
    is not installed until its age can be established.
    """
    if min_age_minutes <= 0:
        return False
    pub = _parse_release_time(published_at)
    if pub is None:
        return True
    age = (datetime.now(timezone.utc) - pub).total_seconds() / 60.0
    return age < min_age_minutes


def validate_zip_package(zip_path: str, expected_version: Optional[str] = None) -> Tuple[bool, str]:
    """Validate a downloaded update zip before deploying it.

    Refuses anything with:
      - syntax errors in any .py file
      - invalid JSON in host.json / function.json
      - missing critical files (host.json, VERSION, AutoUpdater, shared/updater.py)

    With ``expected_version`` the package's VERSION must equal it: the
    manifest's version is what the downgrade check compared, so a manifest
    advertising a newer version cannot ship an older package.

    Returns ``(ok, reason)``. ``reason`` is empty on success.
    """
    try:
        if not zipfile.is_zipfile(zip_path):
            return False, "downloaded file is not a valid zip archive"

        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()

            # Some release zips are rooted at function-app/, others at the
            # repo root. Detect the prefix.
            prefix = ""
            if not any(n.startswith("function-app/") for n in names):
                # Maybe rooted at function-app contents directly
                if "host.json" in names:
                    prefix = ""
                    required = tuple(
                        r.replace("function-app/", "") for r in _REQUIRED_FILES
                    )
                else:
                    return False, "zip layout unrecognised (no host.json found)"
            else:
                required = _REQUIRED_FILES

            missing = [r for r in required if r not in names]
            if missing:
                return False, f"missing required files: {missing[:3]}"

            # Syntax-check every .py (app code only; skip vendored deps),
            # JSON-validate every .json
            py_count = 0
            json_count = 0
            for name in names:
                if name.endswith("/") or "__pycache__" in name:
                    continue
                if name.endswith(".py"):
                    # Skip vendored third-party packages (pip-installed into
                    # .python_packages/). Those are presumed valid — they came
                    # from PyPI, and they occasionally contain BOMs / encoding
                    # quirks that our strict ast.parse check rejects even
                    # though Python's own loader handles them fine.
                    if ".python_packages/" in name or name.startswith(".python_packages/"):
                        continue
                    py_count += 1
                    try:
                        # utf-8-sig strips a leading BOM if present; the
                        # Python parser itself tolerates BOM, but decoding
                        # as plain utf-8 leaves \ufeff in the source which
                        # ast.parse then rejects.
                        src = zf.read(name).decode("utf-8-sig", errors="replace")
                        ast.parse(src, filename=name)
                    except SyntaxError as e:
                        return False, f"syntax error in {name}: {e}"
                    except Exception as e:
                        return False, f"cannot parse {name}: {e}"
                elif name.endswith((".json",)):
                    # host.json, function.json, settings files
                    json_count += 1
                    try:
                        json.loads(zf.read(name).decode("utf-8", errors="replace"))
                    except Exception as e:
                        return False, f"invalid JSON in {name}: {e}"

            # VERSION file must exist and not be empty
            version_path = f"{prefix}VERSION" if prefix == "" else "function-app/VERSION"
            # Try both possible paths
            for p in ("function-app/VERSION", "VERSION"):
                if p in names:
                    version_path = p
                    break
            try:
                v = zf.read(version_path).decode("utf-8").strip()
                if not v or len(v) > 64:
                    return False, "VERSION file empty or absurdly long"
                if expected_version and v.lstrip("v") != expected_version.strip().lstrip("v"):
                    return False, f"package VERSION {v} does not match the advertised {expected_version}"
            except Exception as e:
                return False, f"cannot read VERSION: {e}"

            logger.info(
                "Update zip validated: %d py files, %d json files, VERSION=%s",
                py_count, json_count, v,
            )
            return True, ""
    except Exception as e:
        return False, f"validation crashed: {e}"


# Imports every function and shared module of an unpacked package, with the
# package's own dependencies and this interpreter, and prints the first failure.
_IMPORT_CHECK_SCRIPT = """
import importlib, json, sys, traceback
root, modules = sys.argv[1], json.loads(sys.argv[2])
sys.path[:0] = [root, root + "/.python_packages/lib/site-packages"]
for name in modules:
    try:
        importlib.import_module(name)
    except BaseException as error:
        print(json.dumps({"module": name, "error": type(error).__name__ + ": " + str(error)[:300]}))
        sys.exit(1)
"""
IMPORT_CHECK_TIMEOUT_SEC = 180
# The only environment the import check passes on: nothing that carries a secret.
# LD_LIBRARY_PATH: some Python builds need it to find their own libraries.
_IMPORT_CHECK_ENV_KEYS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ", "LD_LIBRARY_PATH")


def _import_check_env() -> Dict[str, str]:
    return {k: os.environ[k] for k in _IMPORT_CHECK_ENV_KEYS if k in os.environ}


def _package_modules(names: List[str], prefix: str) -> List[str]:
    """Function modules (folders with a function.json) and shared/*.py modules."""
    functions = sorted({n[len(prefix):].split("/")[0] for n in names
                        if n.startswith(prefix) and n.endswith("/function.json")
                        and n[len(prefix):].count("/") == 1})
    shared = sorted("shared." + n[len(prefix) + len("shared/"):-3] for n in names
                    if n.startswith(prefix + "shared/") and n.endswith(".py")
                    and n[len(prefix):].count("/") == 1 and not n.endswith("/__init__.py"))
    return functions + shared


def check_package_imports(zip_path: str) -> Tuple[bool, str]:
    """Import the new version's code before installing it.

    An update that cannot load (a missing dependency, a broken import, a build
    for another Python) would leave a collector that can no longer update or
    report, so it is refused here instead. Runs in a separate process, so
    nothing of the new version is loaded into this one.
    """
    work = tempfile.mkdtemp(prefix="s247-import-check-")
    try:
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            prefix = "function-app/" if any(n.startswith("function-app/") for n in names) else ""
            root = os.path.realpath(work)
            for name in names:
                target = os.path.realpath(os.path.join(work, name))
                if not target.startswith(root + os.sep) and target != root:
                    return False, f"unsafe path in package: {name[:100]}"
            if sum(item.file_size for item in zf.infolist()) > MAX_UNPACKED_BYTES:
                return False, "package unpacks to more than the allowed size"
            zf.extractall(work)
        modules = _package_modules(names, prefix)
        if not modules:
            return False, "package has no functions to import"
        proc = subprocess.run(
            # -I -S: no environment paths and no site-packages of this interpreter,
            # so only the package's own dependencies count (as for the app on 3.13+).
            [sys.executable, "-I", "-S", "-c", _IMPORT_CHECK_SCRIPT, os.path.join(work, prefix), json.dumps(modules)],
            cwd=work, capture_output=True, text=True, timeout=IMPORT_CHECK_TIMEOUT_SEC,
            # None of this app's settings: the Device Key, storage connection
            # strings and the managed identity endpoint stay out of the new code.
            env=_import_check_env(),
        )
        if proc.returncode != 0:
            try:
                failure = json.loads(proc.stdout.strip().splitlines()[-1])
                return False, f"{failure['module']} cannot be imported: {failure['error']}"
            except (ValueError, IndexError, KeyError, TypeError):
                return False, f"import check exited with {proc.returncode}: {(proc.stderr or '')[-300:]}"
        logger.info("Update package imports cleanly (%d modules)", len(modules))
        return True, ""
    except subprocess.TimeoutExpired:
        return False, f"import check took longer than {IMPORT_CHECK_TIMEOUT_SEC}s"
    except Exception as e:
        return False, f"import check could not run: {type(e).__name__}: {e}"
    finally:
        shutil.rmtree(work, ignore_errors=True)


# Verified packages are staged in the collector's own storage account and
# deployed from that copy: Azure then installs exactly the bytes that were
# checked, never the release URL again (it could change between the check and
# the install).
PACKAGE_CONTAINER = "s247-packages"
# Azure reads the package once while deploying it, so the link is short-lived.
PACKAGE_LINK_HOURS = 6
# ARM API version of the Flex Consumption OneDeploy extension.
ONEDEPLOY_API_VERSION = "2024-04-01"
UPDATE_STATE_BLOB = "update-state.json"


def _stage_verified_package(package: bytes, version: str, sha256: str) -> str:
    """Upload the verified package bytes and return a read-only HTTPS link to them."""
    from azure.core.exceptions import ResourceExistsError
    from azure.storage.blob import BlobSasPermissions, generate_blob_sas
    from shared.storage_clients import MODE_IDENTITY, runtime_blob_service, runtime_storage_mode

    service = runtime_blob_service()
    if service is None:
        raise RuntimeError("Runtime storage is not configured")
    container = service.get_container_client(PACKAGE_CONTAINER)
    try:
        container.create_container()
    except ResourceExistsError:
        pass
    # Flex Consumption documents this file name for OneDeploy packages.
    name = f"{(version or 'unknown').lstrip('v')}-{sha256[:16]}/released-package.zip"
    blob = container.get_blob_client(name)
    blob.upload_blob(package, overwrite=True)
    now = datetime.now(timezone.utc)
    expiry = now + timedelta(hours=PACKAGE_LINK_HOURS)
    sas_args = dict(account_name=service.account_name, container_name=PACKAGE_CONTAINER, blob_name=name,
                    permission=BlobSasPermissions(read=True), expiry=expiry, protocol="https")
    if runtime_storage_mode() == MODE_IDENTITY:
        # Identity mode: a user delegation key signs the link; no account key exists here.
        sas_args["user_delegation_key"] = service.get_user_delegation_key(now - timedelta(minutes=5), expiry)
    else:
        sas_args["account_key"] = service.credential.account_key
    sas = generate_blob_sas(**sas_args)
    return f"{blob.url}?{sas}"


# A submitted update that has neither confirmed nor failed blocks another one
# for this long (the deploy and restart take a few minutes).
UPDATE_IN_PROGRESS_MINUTES = 30


def _read_update_state_with_etag() -> Tuple[Dict, Optional[str], bool]:
    """The update state, its ETag and whether it could be read (missing counts as read)."""
    try:
        from shared.config_store import _read_blob_with_etag
        raw, etag = _read_blob_with_etag(UPDATE_STATE_BLOB, strict=True)
        return (json.loads(raw) if raw else {}), etag, True
    except Exception:
        return {}, None, False


def _write_update_state_if_unchanged(state: Dict, etag: Optional[str]) -> Tuple[bool, bool]:
    """Write the state only if nobody changed it since it was read (``etag``
    None: only if there is none yet). Returns ``(written, conflict)``."""
    try:
        from shared.config_store import _write_blob_conditional
        written, conflict = _write_blob_conditional(UPDATE_STATE_BLOB, json.dumps(state, indent=2), etag)
        if not written:
            logger.warning("Could not record the update state%s", " (changed meanwhile)" if conflict else "")
        return written, conflict
    except Exception as e:
        logger.warning("Could not record the update state: %s", type(e).__name__)
        return False, False


def _read_update_state() -> Tuple[Dict, bool]:
    """The update state and whether it could be read (missing counts as read)."""
    state, _etag, readable = _read_update_state_with_etag()
    return state, readable


def _record_failed_attempt(attempt: Dict, error: str) -> None:
    """Mark this attempt failed, unless another attempt has replaced it."""
    for _ in range(3):
        state, etag, readable = _read_update_state_with_etag()
        if not readable or state.get("attempt_id") != attempt["attempt_id"] or state.get("confirmed_at"):
            return
        state.update(failed_at=datetime.now(timezone.utc).isoformat(), error=error)
        written, conflict = _write_update_state_if_unchanged(state, etag)
        if written or not conflict:
            return


def get_update_state() -> Dict:
    """The last update this collector submitted: ``pending_version``, when it
    was submitted, and then ``confirmed_at`` (the new version is running) or
    ``failed_at`` with ``error`` (Azure refused the install)."""
    return _read_update_state()[0]


def _update_in_progress(state: Dict) -> bool:
    if not state.get("pending_version") or state.get("confirmed_at") or state.get("failed_at"):
        return False
    try:
        submitted = datetime.fromisoformat(str(state.get("submitted_at", "")))
    except ValueError:
        return False
    if submitted.tzinfo is None:
        submitted = submitted.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - submitted < timedelta(minutes=UPDATE_IN_PROGRESS_MINUTES)


_confirmation_checked = False


def confirm_running_version() -> None:
    """Called by the new version on its first processing run: an update counts
    as done only once the new code actually runs. Tried again on later runs
    until the state could be read and, when needed, written."""
    global _confirmation_checked
    if _confirmation_checked:
        return
    state, etag, readable = _read_update_state_with_etag()
    if not readable:
        return
    local = (get_local_version() or "").lstrip("v")
    pending = str(state.get("pending_version") or "").lstrip("v")
    previous = str(state.get("previous_version") or "").lstrip("v")
    if pending and local and local != pending and (state.get("confirmed_at") or (previous and local != previous)):
        # Another version was installed by hand (a rollback or a manual deploy):
        # the recorded update no longer describes this install, so clear it rather
        # than show it or let it block a new update.
        written, _conflict = _write_update_state_if_unchanged({}, etag)
        if not written:
            return
        logger.info("Cleared the record of the update to %s: version %s is running", pending, local)
    elif pending and not state.get("confirmed_at") and local == pending:
        state["confirmed_at"] = datetime.now(timezone.utc).isoformat()
        state.pop("failed_at", None)
        state.pop("error", None)
        written, _conflict = _write_update_state_if_unchanged(state, etag)
        if not written:
            return
        logger.info("Update to %s confirmed: the new version is running", state["pending_version"])
    _confirmation_checked = True


def deploy_update(package_url: str, expected_sha256: Optional[str] = None,
                  expected_version: Optional[str] = None) -> Dict:
    """Download the package, verify it and install it on this Function App.

    The collector runs on the Flex Consumption plan, where code is installed
    with OneDeploy (``Microsoft.Web/sites/extensions/onedeploy``): Azure copies
    the package into the app's deployment container and restarts the app on
    it. The package is prebuilt (its dependencies are in ``.python_packages``),
    so no remote build runs.

    Before anything is deployed the package passes four gates: (1) the URL must
    be HTTPS and a release download of the update repository (or the custom
    source's own host and port), and every download redirect must stay in that
    repository's releases or on GitHub's download hosts (or that host), (2) its
    SHA-256 must match the digest published in ``version.json`` (a release
    without one is refused), (3) the zip must be structurally valid, and (4)
    every function and shared module must import with the package's own
    dependencies, in a process that is not passed this app's settings (it is not
    a sandbox: it runs as the same user). Nothing is downloaded while another
    update is already in progress. The bytes that were hashed are the bytes
    that are installed. Any failure refuses the deploy.
    """
    resource_group = os.environ.get(
        "RESOURCE_GROUP_NAME", os.environ.get("RESOURCE_GROUP", "s247-diag-logs-rg")
    )
    func_app_name = os.environ.get("WEBSITE_SITE_NAME", "")
    sub_id = os.environ.get("SUBSCRIPTION_IDS", "").split(",")[0].strip()

    if not func_app_name:
        return {"success": False, "error": "WEBSITE_SITE_NAME not set"}
    if not sub_id:
        return {"success": False, "error": "No subscription ID available"}

    # ── Gate 1: only ever fetch/deploy from a trusted, HTTPS package URL.
    ok, reason = _package_url_trusted(package_url, os.environ.get("UPDATE_CHECK_URL", ""))
    if not ok:
        logger.error("Refusing to deploy — untrusted package_url: %s", reason)
        return {"success": False, "error": f"untrusted package_url: {reason}",
                "integrity_failed": True}

    # ── Gate 2 (pre-flight): a release must publish its package digest.
    if not expected_sha256:
        logger.error("Refusing to deploy — release has no sha256 digest")
        return {"success": False,
                "error": "release published no sha256 digest",
                "integrity_failed": True}

    tmp_path = None
    try:
        # One update at a time, checked before anything is downloaded or run: no
        # code of a new package runs while another install is under way. Checked
        # again (and claimed atomically) just before the install. Two requests
        # that start together can still both reach the import check; only one
        # of them installs.
        current, _etag, readable = _read_update_state_with_etag()
        if not readable:
            return {"success": False, "error": "could not read the update state; nothing was installed"}
        if _update_in_progress(current):
            return {"success": False, "in_progress": True,
                    "error": f"an update to {current['pending_version']} is already in progress"}

        # Download once — reused for the integrity check, structural validation
        # and the staged copy that is installed.
        logger.info(f"Downloading update from {package_url} ...")
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp_path = tmp.name
            _download_package(package_url, os.environ.get("UPDATE_CHECK_URL", ""), tmp)
        logger.info(f"Downloaded to {tmp_path}")

        # ── Gate 2 (verify): the bytes must match the published digest. The
        # package is held in memory from here on: these exact bytes are what gets
        # installed, whatever happens to the temporary file while the new code
        # is being checked.
        with open(tmp_path, "rb") as f:
            package = f.read()
        if expected_sha256:
            actual = hashlib.sha256(package).hexdigest()
            if actual != str(expected_sha256).strip().lower():
                logger.error("Refusing to deploy — sha256 mismatch "
                             "(expected %s, got %s)", expected_sha256, actual)
                return {"success": False,
                        "error": "package sha256 mismatch — possible tampering",
                        "integrity_failed": True}
            logger.info("Package integrity verified (sha256 %s)", actual)

        # ── Gate 3: never deploy a zip that won't import / parse.
        # This is what prevents AutoUpdater from bricking itself.
        ok, reason = validate_zip_package(tmp_path, expected_version=expected_version)
        if not ok:
            logger.error("Refusing to deploy — package validation failed: %s", reason)
            return {
                "success": False,
                "error": f"package validation failed: {reason}",
                "validation_failed": True,
            }

        # ── Gate 4: the new code must load with its own dependencies on this
        # Python, or the collector could not start (and so not update) again.
        ok, reason = check_package_imports(tmp_path)
        if not ok:
            logger.error("Refusing to deploy — package import check failed: %s", reason)
            return {
                "success": False,
                "error": f"package import check failed: {reason}",
                "validation_failed": True,
            }

        # One update at a time: a second request must not replace the state of
        # an install that is still restarting the app.
        current, etag, readable = _read_update_state_with_etag()
        if not readable:
            return {"success": False, "error": "could not read the update state; nothing was installed"}
        if _update_in_progress(current):
            return {"success": False, "in_progress": True,
                    "error": f"an update to {current['pending_version']} is already in progress"}

        # Install our own copy of the verified bytes, not the release URL.
        staged_url = _stage_verified_package(
            package, expected_version or "", hashlib.sha256(package).hexdigest())

        credential = DefaultAzureCredential()
        token = credential.get_token("https://management.azure.com/.default")
        site_base = (
            f"https://management.azure.com/subscriptions/{sub_id}"
            f"/resourceGroups/{resource_group}"
            f"/providers/Microsoft.Web/sites/{func_app_name}"
        )
        auth_headers = {"Authorization": f"Bearer {token.token}"}

        # Recorded first: the deploy restarts this app, possibly before we return.
        attempt = {
            "attempt_id": uuid.uuid4().hex,
            "pending_version": expected_version or "",
            "previous_version": get_local_version() or "",
            "submitted_at": datetime.now(timezone.utc).isoformat(),
        }
        # Claimed atomically: of two simultaneous requests only one gets here.
        claimed, conflict = _write_update_state_if_unchanged(attempt, etag)
        if not claimed:
            if conflict:
                return {"success": False, "in_progress": True, "error": "another update started meanwhile"}
            return {"success": False, "error": "could not record the update state; nothing was installed"}
        try:
            deploy_resp = requests.put(
                f"{site_base}/extensions/onedeploy?api-version={ONEDEPLOY_API_VERSION}",
                headers={**auth_headers, "Content-Type": "application/json"},
                json={"properties": {"packageUri": staged_url, "remoteBuild": False}},
                timeout=120,
                allow_redirects=False,
            )
        except requests.RequestException as e:
            # Azure may or may not have started the install. Recorded as failed so a
            # retry is possible; the new version still confirms itself if it starts.
            _record_failed_attempt(attempt, f"no answer from Azure ({type(e).__name__}); the install may still complete")
            logger.error("Deploy request failed: %s", type(e).__name__)
            return {"success": False, "error": f"deploy request failed: {type(e).__name__}"}
        if deploy_resp.status_code not in (200, 201, 202):
            error_msg = deploy_resp.text[:500]
            logger.error("Deploy failed (HTTP %s): %s", deploy_resp.status_code, error_msg)
            _record_failed_attempt(attempt, f"Azure refused the install (HTTP {deploy_resp.status_code})")
            return {"success": False, "status_code": deploy_resp.status_code, "error": error_msg}

        # Submitted, not yet done: the new version confirms itself on its first run.
        logger.info("Update submitted (OneDeploy of the verified copy)")
        return {"success": True, "status_code": deploy_resp.status_code, "mode": "onedeploy",
                "submitted": True, "confirmed": False, "attempt_id": attempt["attempt_id"]}

    except Exception as e:
        logger.error(f"Update deployment failed: {e}")
        return {"success": False, "error": str(e)}
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def automatic_updates_enabled() -> bool:
    """Whether the daily AutoUpdater may install updates on its own.

    Off unless AUTO_UPDATE_ENABLED is true: the timer then only checks and
    records what is available, and an admin installs it (Site24x7's Update
    Collector, or POST /api/check-update?apply=1). SKIP_AUTO_UPDATE still turns
    every update off, manual ones included."""
    return os.environ.get("AUTO_UPDATE_ENABLED", "").strip().lower() in ("1", "true", "yes")


def check_and_apply_update(auto_apply: bool = False) -> Dict:
    """Full update check workflow.

    Args:
        auto_apply: If True, automatically deploy the update.
                    If False, only report availability.

    Returns:
        Status dict with update info and action taken.
    """
    local_ver = get_local_version()

    # ── Emergency kill switch: ops can disable AutoUpdater without a redeploy.
    if os.environ.get("SKIP_AUTO_UPDATE", "").lower() in ("1", "true", "yes"):
        return {
            "update_available": False,
            "message": "SKIP_AUTO_UPDATE is set — updates disabled by operator",
            "local_version": local_ver,
            "action": "disabled",
        }

    update_url = os.environ.get("UPDATE_CHECK_URL", "")
    if not update_url:
        return {
            "update_available": False,
            "message": "UPDATE_CHECK_URL not configured — auto-updates disabled",
            "local_version": local_ver,
        }

    remote_info = fetch_remote_version(update_url)

    if not remote_info:
        return {
            "update_available": False,
            "message": "Could not fetch remote version info",
            "local_version": local_ver,
        }

    remote_ver = remote_info["version"]
    has_update = is_update_available(local_ver, remote_ver)

    result = {
        "update_available": has_update,
        "local_version": local_ver,
        "remote_version": remote_ver,
        "release_notes": remote_info.get("release_notes", ""),
    }

    # ── Channel guard: customers on the 'stable' channel never install
    # alpha/beta/rc builds, even if misconfiguration points them at a
    # prerelease URL. Your test environment sets UPDATE_CHANNEL=prerelease.
    channel = os.environ.get("UPDATE_CHANNEL", "stable").strip().lower()
    # A version is pre-release if parse_version's stability slot (index -3
    # in the new 6-tuple: major, minor, patch, stability, label_rank, pre_num)
    # is 0, OR the GitHub release is flagged.
    parsed = parse_version(remote_ver)
    is_prerelease = bool(remote_info.get("prerelease")) or (
        len(parsed) >= 3 and parsed[-3] == 0 and parsed[:-3] != (0, 0, 0)
    )
    if is_prerelease and channel != "prerelease":
        result["action"] = "prerelease_skipped"
        result["update_available"] = False
        result["channel"] = channel
        result["message"] = (
            f"Remote {remote_ver} is a pre-release; channel={channel} — skipping"
        )
        return result
    result["channel"] = channel

    # ── Pinned version: never move past this version. A pin freezes the
    # collector; it never installs an older version (no rollback).
    pinned = os.environ.get("PINNED_VERSION", "").strip().lstrip("v")
    if pinned:
        result["pinned_version"] = pinned
        if parse_version(pinned) == parse_version(local_ver):
            result["action"] = "pinned_current"
            result["update_available"] = False
            result["message"] = f"PINNED_VERSION={pinned} already installed"
            return result
        if parse_version(pinned) < parse_version(local_ver):
            result["action"] = "pinned_older"
            result["update_available"] = False
            result["message"] = (
                f"PINNED_VERSION={pinned} is older than the installed {local_ver} — not downgrading"
            )
            return result
        # Pinned differs from local — only deploy if remote matches the pin.
        if parse_version(remote_ver) != parse_version(pinned):
            result["action"] = "pinned_mismatch"
            result["update_available"] = False
            result["message"] = (
                f"PINNED_VERSION={pinned} but remote latest is {remote_ver} — skipping"
            )
            return result
        # Remote == pinned && != local → proceed (treat as update).
        has_update = True
        result["update_available"] = True

    # ── Minimum release age: skip releases younger than N minutes.
    # Gives ops time to delete a bad release before it auto-propagates.
    if has_update and auto_apply:
        try:
            min_age = int(os.environ.get("MIN_RELEASE_AGE_MINUTES", "60"))
        except ValueError:
            min_age = 60
        published_at = remote_info.get("published_at", "")
        if _release_too_young(published_at, min_age):
            result["action"] = "release_too_young"
            if _parse_release_time(published_at) is None:
                # GitHub releases always carry their dates; a custom update
                # source's version.json must include published_at.
                result["message"] = (
                    f"Release {remote_ver} has no readable release date, so its age "
                    f"cannot be checked — not installing"
                )
            else:
                result["message"] = (
                    f"Release {remote_ver} is younger than {min_age}m — deferring"
                )
            result["published_at"] = published_at
            return result

    if has_update and auto_apply:
        logger.info(f"Applying update: {local_ver} → {remote_ver}")
        deploy_result = deploy_update(
            remote_info["package_url"], expected_sha256=remote_info.get("sha256"),
            expected_version=remote_ver,
        )
        result["deploy_result"] = deploy_result
        result["action"] = "deployed" if deploy_result["success"] else "deploy_failed"
    elif has_update:
        result["action"] = "update_available"
        result["package_url"] = remote_info["package_url"]
    else:
        result["action"] = "up_to_date"

    return result
