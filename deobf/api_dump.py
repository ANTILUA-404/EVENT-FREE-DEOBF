#!/usr/bin/env python3
"""Browse a Roblox API-Dump.json file without executing dump content.

Examples:
  python api_dump.py API-Dump.json stats
  python api_dump.py API-Dump.json class AnimationTrack --inherited
  python api_dump.py API-Dump.json search GetMarkerReachedSignal
  python api_dump.py API-Dump.json enum AnimationPriority
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

try:
    from roblox_api_dump import APIIndex, APIDumpError
except ImportError:  # direct execution from another working directory
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from roblox_api_dump import APIIndex, APIDumpError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Browse Roblox API-Dump.json safely as data")
    parser.add_argument("dump", help="path to API-Dump.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stats", help="print dump counts as JSON")
    cls = sub.add_parser("class", help="print one class and its members")
    cls.add_argument("name")
    cls.add_argument("--inherited", action="store_true", help="include superclass members")
    search = sub.add_parser("search", help="search class/member names")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=100)
    enum = sub.add_parser("enum", help="print enum items")
    enum.add_argument("name")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        index = APIIndex.from_file(args.dump)
        if args.command == "stats":
            print(json.dumps(index.stats(), indent=2, sort_keys=True))
        elif args.command == "class":
            print(index.render_class(args.name, args.inherited))
        elif args.command == "search":
            for kind, name, signature in index.search(args.query, max(1, args.limit)):
                print(f"{kind}\t{name}\t{signature}")
        elif args.command == "enum":
            enum = index.enums.get(args.name)
            if enum is None:
                print(f"[!] unknown enum: {args.name}", file=sys.stderr)
                return 2
            print(f"Enum {enum.name}")
            for item in enum.items:
                print(f"    {item.name} = {item.value}")
        return 0
    except FileNotFoundError:
        print(f"[!] dump not found: {args.dump}", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, json.JSONDecodeError, APIDumpError) as exc:
        print(f"[!] could not read API dump: {exc}", file=sys.stderr)
        return 2
    except KeyError:
        print(f"[!] unknown class: {args.name}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
