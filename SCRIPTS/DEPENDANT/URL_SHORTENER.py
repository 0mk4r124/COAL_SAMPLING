"""
SCRIPTS/DEPENDANT/URL_SHORTENER.py

Shortens the vehicle-PDF blob URL before it is sent to the printer board.

Why:
  The deterministic blob URL is ~130 characters
  (https://<account>.blob.core.windows.net/<container>/vehicle_pdfs/<64-hex>.pdf),
  which is too long for the board's QR field. A short link (~28 chars) prints
  a small, low-density QR that scans reliably.

How:
  * shorten_url(long_url) asks a public shortener (no API key needed) for a
    short link that redirects to the long URL.
  * Results are cached in SHORT_URL_CACHE.json at the project root, so a
    vehicle that is printed again never triggers another network call.
  * It NEVER raises and NEVER blocks for long: on any failure (no internet,
    timeout, bad reply) it returns the original long URL, so printing keeps
    working exactly as before.
  * The shortener only stores a redirect - it does not need the blob to exist
    yet, so this works even while the PDF upload is still in the background.

Env (all optional):
  URL_SHORTENER_PROVIDERS   comma list, tried in order. default "tinyurl,isgd"
                            set to "off" to disable shortening completely.
  URL_SHORTENER_TIMEOUT     seconds per provider request. default 4
"""

import os
import json
import threading
import urllib.request
import urllib.error
from urllib.parse import quote

BASE_FILE_PATH = os.environ.get('BASE_FILE_PATH', '/home/coal_sampling_vikram/VIKRAM_COAL_SAMPLING/PRODUCTION_CODE/COAL_SAMPLING')
CACHE_FILE     = os.path.join(BASE_FILE_PATH, "SHORT_URL_CACHE.json")

TIMEOUT_SEC = float(os.getenv("URL_SHORTENER_TIMEOUT", "4"))
PROVIDERS   = [p.strip().lower()
               for p in os.getenv("URL_SHORTENER_PROVIDERS", "tinyurl,isgd").split(",")
               if p.strip()]

# tinyurl first: its codes are longer (harder to guess) and it does not
# block storage-account links. is.gd is the fallback (shortest links).
_ENDPOINTS = {
    "tinyurl": "https://tinyurl.com/api-create.php?url={url}",
    "isgd":    "https://is.gd/create.php?format=simple&url={url}",
}

_USER_AGENT = "COAL_SAMPLING-Printer/1.0"
_lock  = threading.Lock()
_cache: dict | None = None


# ───────────────────────── cache ─────────────────────────────────────────── #

def _load_cache() -> dict:
    global _cache
    if _cache is None:
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            _cache = data if isinstance(data, dict) else {}
        except (FileNotFoundError, ValueError, OSError):
            _cache = {}
    return _cache


def _save_cache() -> None:
    # atomic write: a crash mid-write must never leave a corrupt cache behind
    tmp = CACHE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_cache, f, indent=1)
        os.replace(tmp, CACHE_FILE)
    except OSError:
        pass


# ───────────────────────── providers ─────────────────────────────────────── #

def _is_valid_short(candidate: str, long_url: str) -> bool:
    if not candidate or len(candidate) >= len(long_url):
        return False
    if not candidate.lower().startswith(("http://", "https://")):
        return False
    if any(c.isspace() for c in candidate):
        return False
    try:
        candidate.encode("ascii")
    except UnicodeEncodeError:
        return False
    return True


def _call_provider(name: str, long_url: str) -> str:
    template = _ENDPOINTS.get(name)
    if not template:
        raise ValueError(f"unknown shortener provider '{name}'")
    req = urllib.request.Request(
        template.format(url=quote(long_url, safe="")),
        headers={"User-Agent": _USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        body = resp.read(512).decode("ascii", errors="ignore").strip()
    if not _is_valid_short(body, long_url):
        raise ValueError(f"unusable reply {body[:80]!r}")
    # always hand the board https
    if body.lower().startswith("http://"):
        body = "https://" + body[len("http://"):]
    return body


# ───────────────────────── public API ────────────────────────────────────── #

def shorten_url(long_url: str, log=None) -> str:
    """
    Return a short link for `long_url`, or `long_url` itself if shortening is
    disabled or fails. Never raises.
    """
    if not long_url or not PROVIDERS or "off" in PROVIDERS:
        return long_url

    with _lock:
        cached = _load_cache().get(long_url)
    if cached:
        return cached

    for name in PROVIDERS:
        try:
            short = _call_provider(name, long_url)
        except (urllib.error.URLError, OSError, ValueError) as e:
            msg = f"URL shortener '{name}' failed: {e}"
            print(f"[URL_SHORTENER] {msg}")
            if log:
                log.warning(msg)
            continue

        with _lock:
            _load_cache()[long_url] = short
            _save_cache()
        msg = f"Shortened via {name}: {len(long_url)} -> {len(short)} chars ({short})"
        print(f"[URL_SHORTENER] {msg}")
        if log:
            log.info(msg)
        return short

    msg = "All URL shorteners failed — falling back to the full URL."
    print(f"[URL_SHORTENER] {msg}")
    if log:
        log.warning(msg)
    return long_url
