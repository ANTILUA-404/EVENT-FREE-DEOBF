#!/usr/bin/env python3
"""Batch wrapper for deob.py.

Accepts Lua/Luau files and directories, de-duplicates inputs, and runs one
isolated deob.py subprocess per file. Isolation keeps harness/devirtualizer
state from leaking between jobs while allowing independent jobs to run in
parallel.
"""
from __future__ import annotations

import argparse
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import subprocess
import sys

EXTENSIONS = {".lua", ".luau"}
HERE = Path(__file__).resolve().parent
CLI = HERE / "deob.py"


def collect(raw_paths: list[str]) -> list[Path]:
    found: dict[str, Path] = {}
    for raw in raw_paths:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            print(f"[!] path not found, skipping: {raw}", file=sys.stderr)
            continue
        paths = path.iterdir() if path.is_dir() else (path,)
        for item in paths:
            if item.is_file() and item.suffix.lower() in EXTENSIONS:
                found[str(item)] = item
    return list(found.values())


def run_one(path: Path, args: argparse.Namespace) -> tuple[Path, int]:
    cmd = [sys.executable, str(CLI), str(path)]
    if args.output_dir:
        output = Path(args.output_dir).resolve() / path.name
        output.parent.mkdir(parents=True, exist_ok=True)
        cmd += ["-o", str(output)]
    for flag in ("--no-devirt", "--no-hooks", "--no-fold", "--debug", "--strings",
                 "--keep-harness", "--keep-preamble", "--no-pypy"):
        if getattr(args, flag[2:].replace("-", "_")):
            cmd.append(flag)
    for name in ("timeout", "budget", "executor", "input_text"):
        value = getattr(args, name)
        if value is not None:
            cmd += [f"--{name.replace('_', '-')}", str(value)]
    if args.obfuscator:
        cmd += ["--obfuscator", args.obfuscator]
    if args.detect:
        cmd.append("--detect")
    print(f"[*] processing {path}", file=sys.stderr)
    result = subprocess.run(cmd, cwd=str(HERE.parent), text=True)
    return path, result.returncode


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Process multiple Lua/Luau files with isolated deob.py jobs.")
    ap.add_argument("inputs", nargs="+", help="files or directories")
    ap.add_argument("--jobs", type=int, default=1, help="parallel subprocesses (default: 1)")
    ap.add_argument("--output-dir", help="put all results in this directory")
    ap.add_argument("--obfuscator")
    ap.add_argument("--detect", action="store_true")
    ap.add_argument("--no-devirt", action="store_true")
    ap.add_argument("--no-hooks", action="store_true")
    ap.add_argument("--no-fold", action="store_true")
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--strings", action="store_true")
    ap.add_argument("--keep-harness", action="store_true")
    ap.add_argument("--keep-preamble", action="store_true")
    ap.add_argument("--no-pypy", action="store_true")
    ap.add_argument("--timeout", type=int)
    ap.add_argument("--budget", type=int)
    ap.add_argument("--executor")
    ap.add_argument("--input-text")
    return ap


def main() -> int:
    args = parser().parse_args()
    files = collect(args.inputs)
    if not files:
        print("[!] no .lua or .luau inputs found", file=sys.stderr)
        return 1
    jobs = max(1, min(args.jobs, len(files)))
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        results = [future.result() for future in as_completed(pool.submit(run_one, p, args) for p in files)]
    failed = [(p, code) for p, code in results if code != 0]
    print(f"[*] done: {len(results) - len(failed)} succeeded, {len(failed)} failed out of {len(results)}", file=sys.stderr)
    for path, code in failed:
        print(f"[!] failed: {path} (exit {code})", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
