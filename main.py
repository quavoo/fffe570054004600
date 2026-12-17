#!/usr/bin/env python3
"""
  - Creates config.json and inc.txt with defaults if missing
  - Watches config.json for changes (no restart needed)
  - Picks the best video variant + matched audio group from the master playlist
  - Debug mode: `--debug` or DEBUG=1 (writes debug.log + per-recording ffmpeg logs)
"""

import argparse
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from functools import lru_cache
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

import m3u8
from curl_cffi import requests

# ─── Config ──────────────────────────────────────────────────────────────────

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
INC_PATH = os.path.join(BASE_DIR, "inc.txt")
STORAGE_DIR = os.path.join(BASE_DIR, "recordings")
DEBUG_LOG_PATH = os.path.join(BASE_DIR, "debug.log")

CONFIG_POLL = 5     # seconds between config mtime checks
HTTP_TIMEOUT = 15   # seconds
STDERR_TAIL = 30    # ffmpeg log lines shown on failure
ERROR_BACKOFF = 3   # seconds to wait after ffmpeg dies with an error

# mkv tolerates bad packets; mpegts's annex-B filter aborts on them.
RECORD_EXT = "mkv"

# Written on startup only when the file is missing.
DEFAULT_BASE_URL = "https://chaturbate.com/"
DEFAULT_CONFIG = [
    {"un": "Tom_and_Jerry_1", "start": False},
    {"un": "Tom_and_Jerry_2", "start": True},
]

# Manual fine-tune, normally 0. Positive = audio later, negative = earlier.
AUDIO_DELAY_MS = 0

# Compiled once, cached REGEX_AUDIO_MATCH.
_CMAF_URL_RE = re.compile(r"live-.+amlst")

# Input options shared by every HLS input; built once instead of per recording.
_INPUT_OPTS = (
    "-probesize",
    "5000000",
    "-analyzeduration",
    "5000000",
    "-fflags",
    "+discardcorrupt",
    "-err_detect",
    "ignore_err",
    "-strict",
    "experimental",
    "-max_reload",
    "20",
    "-seg_max_retry",
    "20",
    "-m3u8_hold_counters",
    "20",

    "-http_persistent",
    "0",
)

# ─── Global state ─────────────────────────────────────────────────────────────

log = logging.getLogger("recorder")
DEBUG = False

stop_event = threading.Event()
_users: dict[str, dict] = {}
_users_lock = threading.Lock()


# ─── Logging ──────────────────────────────────────────────────────────────────


def setup_logging(debug: bool) -> None:
    global DEBUG
    DEBUG = debug

    log.setLevel(logging.DEBUG if debug else logging.INFO)

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s [%(threadName)s] %(funcName)s: %(message)s"
        if debug
        else "%(message)s"
    )

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if debug:
        handlers.append(logging.FileHandler(DEBUG_LOG_PATH, encoding="utf-8"))

    for handler in handlers:
        handler.setFormatter(fmt)
        log.addHandler(handler)


# ─── Helpers ──────────────────────────────────────────────────────────────────


def tag(un: str) -> str:
    return f" - {un} ::"


def ensure_files() -> None:
    """Create config.json and inc.txt if missing. Never overwrites."""
    defaults = {
        CONFIG_PATH: json.dumps(DEFAULT_CONFIG, indent=2) + "\n",
        INC_PATH: DEFAULT_BASE_URL + "\n",
    }
    for path, content in defaults.items():
        try:
            # "x" fails if the file exists, so user edits are safe.
            with open(path, "x", encoding="utf-8") as f:
                f.write(content)
            log.info("[setup] Created %s", os.path.basename(path))
        except FileExistsError:
            pass


def get_baseurl() -> str:
    with open(INC_PATH, encoding="utf-8") as f:
        return f.read().strip()


def load_config() -> list[dict]:
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def get_active_users(config: list[dict]) -> set[str]:
    # Normalize once so the watcher and start/stop_user agree on keys
    return {e["un"].lower() for e in config if e.get("start")}


@lru_cache(maxsize=4)
def _status_endpoint(b_url: str) -> str:
    return f"{b_url.rstrip('/')}/get_edge_hls_url_ajax/"


# ─── Status / URL ─────────────────────────────────────────────────────────────


def get_status(un: str, b_url: str) -> tuple[str | None, str | None]:
    try:
        started = time.monotonic()
        resp = requests.post(
            _status_endpoint(b_url),
            headers={"X-Requested-With": "XMLHttpRequest"},
            data={"room_slug": un, "bandwidth": "high"},
            impersonate="chrome136",
            timeout=HTTP_TIMEOUT,
        )
        # Logged before .json() so block pages / HTML errors are visible.
        log.debug(
            "%s HTTP %s in %.2fs: %s",
            tag(un),
            resp.status_code,
            time.monotonic() - started,
            resp.text[:500],
        )
        rjson = resp.json()
        status = _parse_status(rjson.get("room_status"))
        url = _extract_video_url(rjson) if status == "public" else None
        log.debug("%s status=%s url=%s", tag(un), status, url)
        return status, url

    except Exception as exc:
        log.error("%s Error fetching status: %s", tag(un), exc, exc_info=DEBUG)
        return None, None


def _parse_status(raw: str | None) -> str:
    if raw == "public":
        return "public"
    if raw in ("private", "hidden"):
        return "private"
    return "offline"


def _extract_video_url(rjson: dict) -> str | None:
    url = rjson.get("url")
    if not url:
        return None
    if rjson.get("cmaf_edge"):
        url = url.replace("playlist.m3u8", "playlist_sfm4s.m3u8")
        url = _CMAF_URL_RE.sub("live-c-fhls/amlst", url)
    return url


# ─── URL helpers ──────────────────────────────────────────────────────────────


def _extract_session(url: str) -> str | None:
    return parse_qs(urlparse(url).query).get("session", [None])[0]


def _inject_session(url: str, session: str) -> str:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    qs["session"] = [session]
    # doseq keeps every repeated query parameter instead of only the first.
    return urlunparse(parsed._replace(query=urlencode(qs, doseq=True)))


def _resolve(uri: str, base_url: str, session: str | None = None) -> str:
    resolved = urljoin(base_url, uri)
    if session and _extract_session(resolved) is None:
        resolved = _inject_session(resolved, session)
    return resolved


# ─── Playlist ─────────────────────────────────────────────────────────────────


def _playlist_rank(playlist) -> tuple[int, int]:
    resolution = playlist.stream_info.resolution
    pixels = resolution[0] * resolution[1] if isinstance(resolution, tuple) else 0
    return pixels, playlist.stream_info.bandwidth or 0


def get_best_streams(master_url: str) -> tuple[str, str | None]:
    """Return (video_url, audio_url). audio_url is None when audio is muxed."""
    session = _extract_session(master_url)

    try:
        resp = requests.get(master_url, impersonate="chrome136", timeout=HTTP_TIMEOUT)
        log.debug("[playlist] HTTP %s for %s", resp.status_code, master_url)
        resp.raise_for_status()
        body = resp.content.decode("utf-8")
        log.debug("[playlist] Master playlist:\n%s", body.strip())
        playlist = m3u8.loads(body)
    except Exception as exc:
        log.error("[playlist] Failed to fetch master playlist: %s", exc, exc_info=DEBUG)
        return master_url, None

    if not playlist.is_variant or not playlist.playlists:
        log.info("[playlist] Not a variant playlist — using URL as-is.")
        return master_url, None

    for p in playlist.playlists:
        log.debug(
            "[playlist] variant res=%s bw=%s audio=%s",
            p.stream_info.resolution,
            p.stream_info.bandwidth,
            p.stream_info.audio,
        )

    best = max(playlist.playlists, key=_playlist_rank)

    video_url = _resolve(best.uri, master_url, session)
    audio_group = best.stream_info.audio
    log.info("   video: %s", best.stream_info.resolution)

    audio_url = None
    if audio_group and playlist.media:
        candidates = [
            m
            for m in playlist.media
            if m.type == "AUDIO" and m.group_id == audio_group and m.uri
        ]
        if candidates:
            track = next((m for m in candidates if m.default), candidates[0])
            audio_url = _resolve(track.uri, master_url, session)

    log.debug("[playlist] video_url=%s", video_url)
    log.debug("[playlist] audio_url=%s", audio_url)
    return video_url, audio_url


# ─── FFmpeg inputs ──────────────────────────────────────────────────────────


def _build_inputs(video_url: str, audio_url: str | None) -> tuple[list[str], list[str]]:
    base = list(_INPUT_OPTS)

    if not audio_url:
        return [*base, "-i", video_url], ["-map", "0:v?", "-map", "0:a?"]

    offset = ["-itsoffset", f"{AUDIO_DELAY_MS / 1000}"] if AUDIO_DELAY_MS else []

    # -copyts keeps the stream's shared clock. Without it ffmpeg zeroes each
    # playlist separately, so tracks that start on different segments drift apart.
    # (Don't add -start_at_zero: it shifts each input separately again.)
    return (
        ["-copyts", *base, "-i", video_url, *base, *offset, "-i", audio_url],
        ["-map", "0:v:0", "-map", "1:a:0"],
    )


# ─── Recorder ─────────────────────────────────────────────────────────────────


def _stop_proc(proc: subprocess.Popen, timeout: int = 5) -> None:
    posix = os.name == "posix"
    try:
        if posix:
            # SIGINT makes ffmpeg flush and close the file, like Ctrl+C.
            proc.send_signal(signal.SIGINT)
        elif proc.stdin:
            proc.stdin.write(b"q\n")
            proc.stdin.flush()
    except Exception as exc:
        log.debug("Could not ask ffmpeg pid=%s to stop: %s", proc.pid, exc)
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass

    # A second SIGINT breaks ffmpeg out of a blocked read on a stalled stream.
    if posix:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            pass

    log.debug("ffmpeg pid=%s did not stop in time — killing.", proc.pid)
    proc.kill()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        log.debug("ffmpeg pid=%s did not die after kill.", proc.pid)


def _read_stderr(stderr_file) -> str:
    try:
        stderr_file.seek(0)
        # Keep only the tail: verbose logs from long recordings get huge.
        lines = deque(stderr_file, maxlen=STDERR_TAIL)
        return b"".join(lines).decode(errors="replace").strip()
    except Exception as exc:
        log.debug("Could not read ffmpeg stderr: %s", exc)
        return ""


def record_video(url: str, un: str, user_stop: threading.Event) -> None:
    if not url:
        return

    video_url, audio_url = get_best_streams(url)

    out_dir = os.path.join(STORAGE_DIR, un)
    os.makedirs(out_dir, exist_ok=True)
    ts_file = os.path.join(
        out_dir, f"{un}_{datetime.now():%Y%m%d_%H%M%S}.{RECORD_EXT}"
    )

    inputs, stream_map = _build_inputs(video_url, audio_url)

    cmd = [
        "ffmpeg",
        "-y",
        "-loglevel",
        "verbose" if DEBUG else "error",
        *inputs,
        *stream_map,
        "-c",
        "copy",
        ts_file,
    ]

    log.debug("%s ffmpeg command:\n%s", tag(un), shlex.join(cmd))

    # A PIPE could fill up and block ffmpeg forever if it logs a lot, so keep
    # stderr in a file: kept next to the recording in debug mode, temp otherwise.
    if DEBUG:
        ffmpeg_log = f"{os.path.splitext(ts_file)[0]}.ffmpeg.log"
        stderr_file = open(ffmpeg_log, "w+b")
        log.debug("%s ffmpeg log: %s", tag(un), ffmpeg_log)
    else:
        stderr_file = tempfile.TemporaryFile()

    try:
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=stderr_file,
                # Own session on Linux: Ctrl+C reaches only this script, which
                # then stops ffmpeg cleanly. No effect on Windows.
                start_new_session=True,
            )
        except FileNotFoundError:
            log.error("%s ffmpeg not found. Install it first.", tag(un))
            return

        started = time.monotonic()
        log.debug("%s ffmpeg started pid=%s", tag(un), proc.pid)

        try:
            ticks = 0
            while proc.poll() is None:
                if stop_event.is_set() or user_stop.is_set():
                    _stop_proc(proc)
                    reason = "Shutdown" if stop_event.is_set() else "Paused"
                    log.info("%s Recording stopped. (%s)", tag(un), reason)
                    break
                user_stop.wait(timeout=1)

                # Heartbeat every ~30s: a size that stops growing means a stall.
                ticks += 1
                if DEBUG and ticks % 30 == 0:
                    size = os.path.getsize(ts_file) if os.path.exists(ts_file) else 0
                    log.debug(
                        "%s recording %.0fs, %.1f MB",
                        tag(un),
                        time.monotonic() - started,
                        size / 1_048_576,
                    )
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception as exc:
                log.debug("%s Could not close ffmpeg stdin: %s", tag(un), exc)

        rc = proc.returncode
        log.debug(
            "%s ffmpeg exit=%s after %.1fs", tag(un), rc, time.monotonic() - started
        )
        if rc not in (None, 0, 255):

            log.error("%s ffmpeg exited %s: %s", tag(un), rc, _read_stderr(stderr_file))
            user_stop.wait(timeout=ERROR_BACKOFF)
            return

        if os.path.exists(ts_file) and os.path.getsize(ts_file) > 0:
            log.info("%s Stopped", tag(un))
        else:
            log.info("%s No data recorded.", tag(un))
            if DEBUG:
                log.debug("%s ffmpeg tail:\n%s", tag(un), _read_stderr(stderr_file))
    finally:
        stderr_file.close()


# ─── User lifecycle ───────────────────────────────────────────────────────────


def _process_user(un: str, b_url: str, user_stop: threading.Event) -> None:
    while not stop_event.is_set() and not user_stop.is_set():
        try:
            status, video_url = get_status(un, b_url)
            log.info("%s Status: %s", tag(un), status)

            if status == "public" and video_url:
                record_video(video_url, un, user_stop)
            elif status == "offline":
                user_stop.wait(timeout=60)
            else:
                # private / hidden / error
                user_stop.wait(timeout=20)
        except Exception:
            # Without this, one unexpected error silently kills the user's thread.
            log.exception("%s Worker error — retrying in 20s", tag(un))
            user_stop.wait(timeout=20)

    log.debug("%s Worker exiting.", tag(un))


def start_user(un: str, b_url: str) -> None:
    un = un.lower()
    with _users_lock:
        entry = _users.get(un)
        if entry and entry["thread"].is_alive():
            log.debug("%s Already running.", tag(un))
            return
        user_stop = threading.Event()
        t = threading.Thread(
            target=_process_user, args=(un, b_url, user_stop), name=un, daemon=True
        )
        _users[un] = {"thread": t, "stop": user_stop}
        t.start()
    log.info("%s Started.", tag(un))


def stop_user(un: str) -> None:
    un = un.lower()
    with _users_lock:
        entry = _users.pop(un, None)
    if entry:
        entry["stop"].set()
        log.info("%s Paused.", tag(un))


# ─── Config watcher ───────────────────────────────────────────────────────────


def watch_config(b_url: str) -> None:
    last_mtime = None

    while not stop_event.is_set():
        try:
            mtime = os.path.getmtime(CONFIG_PATH)
            if mtime != last_mtime:
                desired = get_active_users(load_config())
                last_mtime = mtime  # only after a successful load

                with _users_lock:
                    running = set(_users)

                log.debug(
                    "[watcher] desired=%s running=%s",
                    sorted(desired),
                    sorted(running),
                )

                for un in desired - running:
                    log.info("%s Config changed — starting.", tag(un))
                    start_user(un, b_url)

                for un in running - desired:
                    log.info("%s Config changed — stopping.", tag(un))
                    stop_user(un)

        except Exception as exc:
            log.error("[watcher] Error: %s", exc, exc_info=DEBUG)

        stop_event.wait(timeout=CONFIG_POLL)


# ─── Shutdown ─────────────────────────────────────────────────────────────────


def _handle_shutdown(sig, frame) -> None:
    # Only set the flag: each worker stops its own ffmpeg within a second.
    log.info("\n[!] Stopping... please wait.")
    stop_event.set()


# ─── Entry point ──────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="HLS stream recorder")
    parser.add_argument(
        "-d",
        "--debug",
        action="store_true",
        default=os.environ.get("DEBUG", "").lower() in ("1", "true", "yes"),
        help="verbose logging to console, debug.log and per-recording ffmpeg logs",
    )
    args = parser.parse_args()
    setup_logging(args.debug)

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) != signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _handle_shutdown)

    if not shutil.which("ffmpeg"):
        log.error("ffmpeg not found. Install it: sudo apt install ffmpeg")
        sys.exit(1)

    ensure_files()
    b_url = get_baseurl()
    config = load_config()
    log.debug("base_url=%s config=%s", b_url, config)

    for un in get_active_users(config):
        start_user(un, b_url)

    watcher = threading.Thread(
        target=watch_config, args=(b_url,), name="watcher", daemon=True
    )
    watcher.start()

    while not stop_event.wait(timeout=1):
        pass

    with _users_lock:
        threads = [v["thread"] for v in _users.values()]
    for t in threads:
        t.join(timeout=15)

    log.info("[!] All done.")


if __name__ == "__main__":
    main()
