import asyncio
import json
import os
import pathlib
import subprocess
import tempfile
from typing import Any

SIXVMS_API_BASE = "https://api.leakd.fr"
SIXVMS_DEOBFUSCATORS = {
    "MoonSec V3": "/moonsec",
    "MoonSec V2": "/moonsecv2",
    "Prometheus": "/prometheus",
    "Ironbrew2": "/ironbrew2",
    "Ironveil": "/ironveil",
    "Hercules": "/hercules",
    "Goofyscator": "/goofyscator",
    "Clyde Protection": "/clydedeobf",
    "77fuscator": "/77fuscator",
    "PSU": "/psu",
    "XHider [BETA]": "/xhider",
    "LuaObfuscator": "/luaobfuscator",
    "Moonveil 2.x": "/moonveil",
    "Moonveil 1.4.5": "/moonveil145",
    "Luraph Dumper (15.0) [BETA": "/luraph",
    "Boronide": "/boronide",
    "Luaq Deobf [BETA]": "/luaq",
    "Jayfuscator": "/jayfuscator",
    "HoneyLua": "/honeylua",
    "2hbj [BETA]": "/2hbj",
    "EXfuscator [BETA]": "/exfuscator",
}


def strip_lua_comments(source: str) -> str:
    out = []
    i = 0
    n = len(source)
    while i < n:
        if source[i] == "[":
            j = i + 1
            while j < n and source[j] == "=":
                j += 1
            if j < n and source[j] == "[":
                equals = source[i + 1:j]
                close = "]" + equals + "]"
                end = source.find(close, j + 1)
                if end >= 0:
                    end += len(close)
                    out.append(source[i:end])
                    i = end
                    continue
        if source[i] in ('"', "'"):
            quote = source[i]
            j = i + 1
            while j < n:
                if source[j] == "\\":
                    j += 2
                    continue
                if source[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(source[i:j])
            i = j
            continue
        if source.startswith("--", i):
            if i + 2 < n and source[i + 2] == "[":
                j = i + 3
                while j < n and source[j] == "=":
                    j += 1
                if j < n and source[j] == "[":
                    equals = source[i + 3:j]
                    close = "]" + equals + "]"
                    end = source.find(close, j + 1)
                    i = n if end < 0 else end + len(close)
                    out.append("\n")
                    continue
            end = source.find("\n", i)
            i = n if end < 0 else end
            out.append("\n")
            continue
        out.append(source[i])
        i += 1
    return "".join(out)


def response_code(payload: Any, keys: tuple[str, ...]) -> str:
    if isinstance(payload, dict):
        for key in keys:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


class SixVmsApiClient:
    def __init__(self, session, api_key: str = ""):
        self.session = session
        self.api_key = api_key.strip()

    async def call(self, path: str, code: str, filename: str, timeout: int = 120) -> tuple[str, dict]:
        headers = {"Accept": "application/json"}
        if self.api_key:
            headers["X-Api-Key"] = self.api_key
        form = __import__("aiohttp").FormData()
        form.add_field("file", code.encode("utf-8"), filename=filename, content_type="text/plain")
        async with self.session.post(
            SIXVMS_API_BASE.rstrip("/") + "/" + path.lstrip("/"),
            headers=headers,
            data=form,
            timeout=__import__("aiohttp").ClientTimeout(total=max(10, int(timeout))),
        ) as response:
            body = await response.text()
            try:
                payload = json.loads(body)
            except json.JSONDecodeError:
                payload = {}
            if response.status >= 400:
                raise RuntimeError(f"6Vms HTTP {response.status}: {body[:500]}")
            if isinstance(payload, dict) and payload.get("success") is False:
                raise RuntimeError(str(payload.get("error") or "6Vms rejected the input"))
            output = response_code(payload, ("deobfuscated_code", "beautified_code", "output", "code", "result"))
            if not output:
                output = body
            if not output.strip():
                raise RuntimeError("6Vms returned empty output")
            return strip_lua_comments(output).strip() + "\n", payload if isinstance(payload, dict) else {}

    async def detect(self, code: str, filename: str, timeout: int = 120) -> tuple[str, dict]:
        _, payload = await self.call("/detect", code, filename, timeout)
        detected = ""
        if isinstance(payload, dict):
            for key in ("detected_obfuscator", "obfuscator", "detected", "result", "name"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    detected = value.strip()
                    break
        if not detected:
            detected = json.dumps(payload, ensure_ascii=False, indent=2)
        return strip_lua_comments(detected).strip() + "\n", payload

    async def beautify(self, code: str, filename: str, timeout: int = 120) -> tuple[str, dict]:
        return await self.call("/beautify", code, filename, timeout)

    async def rename(self, code: str, filename: str, timeout: int = 120) -> tuple[str, dict]:
        return await self.call("/rename", code, filename, timeout)
