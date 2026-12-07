"""FlowAuth URL integration for the bot's local deobfuscation pipeline.

This wrapper only handles the URL -> fetched payload step. The existing local
Luraph v15 deobfuscator remains responsible for devirtualizing that payload.
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import threading

ROOT = pathlib.Path(__file__).resolve().parent
FLOWAUTH_ROOT = ROOT / "flowauth_deobfuscator"
FLOWAUTH_RUNTIME = ROOT / "flowauth_runtime"
LOADER_RE = re.compile(
    r"^https?://flowauth\.net/v1/loaders/[0-9a-f]{32}\.lua(?:\?.*)?$",
    re.IGNORECASE,
)
_RUN_LOCK = threading.Lock()


def is_flowauth_url(url: str | None) -> bool:
    """Return True only for canonical FlowAuth loader URLs."""
    return bool(url and LOADER_RE.match(url.strip()))


def fetch_flowauth_payload(url: str, timeout: int = 800) -> tuple[str | None, str]:
    """Fetch a fresh FlowAuth payload.

    Returns ``(payload, diagnostic)``. A payload may be returned even when the
    driver reports a non-zero exit or a later stage fails; callers can deliver
    it as the requested fetched-obfuscator fallback.
    """
    if not is_flowauth_url(url):
        raise ValueError("not a canonical FlowAuth loader URL")
    if not FLOWAUTH_ROOT.is_dir():
        return None, f"FlowAuth integration is missing: {FLOWAUTH_ROOT}"
    work = FLOWAUTH_ROOT / "work"
    with _RUN_LOCK:
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["FLOWAUTH_REPO"] = str(FLOWAUTH_RUNTIME)
        command = [
            sys.executable,
            str(FLOWAUTH_ROOT / "flowauth_two_phase.py"),
            "24",
            "--loader-url",
            url,
            "--repo",
            str(FLOWAUTH_RUNTIME),
        ]
        try:
            result = subprocess.run(
                command,
                cwd=str(FLOWAUTH_ROOT),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(30, min(int(timeout), 900)),
                check=False,
            )
            diagnostic = (result.stdout or "").strip()
            if result.returncode:
                diagnostic = f"FlowAuth driver exited with code {result.returncode}\n{diagnostic}"
        except subprocess.TimeoutExpired as error:
            diagnostic = f"FlowAuth fetch timed out after {timeout}s"
            if error.stdout:
                diagnostic += "\n" + str(error.stdout)[-3000:]
        except OSError as error:
            return None, f"failed to start FlowAuth fetcher: {error}"
        payload_path = work / "payload_source.lua"
        if payload_path.is_file() and payload_path.stat().st_size:
            try:
                payload = payload_path.read_text(encoding="latin-1")
            except OSError as error:
                return None, f"FlowAuth payload was fetched but could not be read: {error}"
            return payload, diagnostic[-5000:] or "FlowAuth payload fetched"
        return None, diagnostic[-5000:] or "FlowAuth did not produce a payload"
