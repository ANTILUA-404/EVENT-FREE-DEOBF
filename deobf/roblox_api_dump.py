"""Roblox API dump reader and searchable class/member index.

This module treats API dumps strictly as JSON data. It never imports, executes,
or evaluates values from a dump. It supports the JSON format published by
Roblox and mirrored by Roblox-Client-Tracker / the API Dump Tool.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any, Iterable, Mapping


class APIDumpError(ValueError):
    """Raised when a dump is malformed or has an unsupported top-level shape."""


def _string(value: Any, default: str = "") -> str:
    return value if isinstance(value, str) else default


def _tags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(x) for x in value if isinstance(x, (str, int, float)))


def _type_name(value: Any) -> str:
    """Render a Roblox API type descriptor without trusting its contents."""
    if isinstance(value, list):
        return "(" + ", ".join(_type_name(x) for x in value) + ")"
    if not isinstance(value, Mapping):
        return _string(value, "unknown")
    category = _string(value.get("Category"))
    name = _string(value.get("Name"), "unknown")
    if category == "Enum":
        return f"Enum<{name}>"
    if category == "Class":
        return name
    if category == "Group" and name == "Array":
        return "Array"
    if category == "Group" and name == "Dictionary":
        return "Dictionary"
    if category:
        return f"{category}<{name}>" if category not in {"Primitive", "DataType"} else name
    return name


def _security(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        read = _string(value.get("Read"), "None")
        write = _string(value.get("Write"), "None")
        return read if read == write else f"read={read}, write={write}"
    return "None"


@dataclass(frozen=True)
class APIParameter:
    name: str
    type_name: str = "unknown"
    default: str | None = None

    @classmethod
    def from_json(cls, value: Any) -> "APIParameter":
        if not isinstance(value, Mapping):
            return cls("arg", "unknown")
        default = value.get("Default")
        return cls(_string(value.get("Name"), "arg"), _type_name(value.get("Type")),
                   None if default is None else str(default))

    def render(self) -> str:
        return f"{self.name}: {self.type_name}" + (f" = {self.default}" if self.default is not None else "")


@dataclass(frozen=True)
class APIMember:
    name: str
    member_type: str
    class_name: str
    value_type: str = ""
    return_type: str = ""
    parameters: tuple[APIParameter, ...] = ()
    tags: tuple[str, ...] = ()
    security: str = "None"
    thread_safety: str = "Unknown"
    category: str = ""

    @classmethod
    def from_json(cls, class_name: str, value: Any) -> "APIMember":
        if not isinstance(value, Mapping):
            raise APIDumpError(f"member in {class_name!r} is not an object")
        kind = _string(value.get("MemberType"), "Unknown")
        params = tuple(APIParameter.from_json(x) for x in (value.get("Parameters") or []))
        return cls(
            name=_string(value.get("Name"), "<unnamed>"), member_type=kind, class_name=class_name,
            value_type=_type_name(value.get("ValueType")) if "ValueType" in value else "",
            return_type=_type_name(value.get("ReturnType")) if "ReturnType" in value else "",
            parameters=params, tags=_tags(value.get("Tags")), security=_security(value.get("Security")),
            thread_safety=_string(value.get("ThreadSafety"), "Unknown"),
            category=_string(value.get("Category")),
        )

    def signature(self) -> str:
        owner = self.class_name + (":" if self.member_type in {"Function", "Callback"} else ".")
        if self.member_type == "Property":
            return f"Property {self.value_type or 'unknown'} {owner}{self.name}"
        if self.member_type in {"Function", "Callback"}:
            ret = self.return_type or "unknown"
            return f"{self.member_type} {ret} {owner}{self.name}({', '.join(p.render() for p in self.parameters)})"
        if self.member_type == "Event":
            return f"Event {owner}{self.name}({', '.join(p.render() for p in self.parameters)})"
        return f"{self.member_type} {owner}{self.name}"


@dataclass
class APIClass:
    name: str
    superclass: str = ""
    memory_category: str = ""
    tags: tuple[str, ...] = ()
    members: list[APIMember] = field(default_factory=list)

    @classmethod
    def from_json(cls, value: Any) -> "APIClass":
        if not isinstance(value, Mapping):
            raise APIDumpError("class entry is not an object")
        name = _string(value.get("Name"))
        if not name:
            raise APIDumpError("class entry has no Name")
        return cls(name=name, superclass=_string(value.get("Superclass")),
                   memory_category=_string(value.get("MemoryCategory")), tags=_tags(value.get("Tags")),
                   members=[APIMember.from_json(name, m) for m in (value.get("Members") or [])])

    def header(self) -> str:
        base = f"Class {self.name}"
        if self.superclass and self.superclass not in {"<<<ROOT>>>", "<<>>"}:
            base += f" : {self.superclass}"
        if self.tags:
            base += " " + " ".join(f"[{x}]" for x in self.tags)
        return base


@dataclass(frozen=True)
class APIEnumItem:
    name: str
    value: int | float | str | None


@dataclass
class APIEnum:
    name: str
    items: list[APIEnumItem] = field(default_factory=list)

    @classmethod
    def from_json(cls, value: Any) -> "APIEnum":
        if not isinstance(value, Mapping):
            raise APIDumpError("enum entry is not an object")
        name = _string(value.get("Name"))
        if not name:
            raise APIDumpError("enum entry has no Name")
        items = []
        for item in value.get("Items") or []:
            if isinstance(item, Mapping):
                raw = item.get("Value")
                if not isinstance(raw, (int, float, str)) and raw is not None:
                    raw = str(raw)
                items.append(APIEnumItem(_string(item.get("Name"), "<unnamed>"), raw))
        return cls(name, items)


class APIIndex:
    """Indexed view of a Roblox API dump with safe inheritance traversal."""

    def __init__(self, version: Any, classes: Iterable[APIClass], enums: Iterable[APIEnum]):
        self.version = version
        self.classes = {c.name: c for c in classes}
        self.enums = {e.name: e for e in enums}

    @classmethod
    def from_dict(cls, data: Any) -> "APIIndex":
        if not isinstance(data, Mapping):
            raise APIDumpError("API dump root must be a JSON object")
        raw_classes, raw_enums = data.get("Classes"), data.get("Enums")
        if not isinstance(raw_classes, list) or not isinstance(raw_enums, list):
            raise APIDumpError("API dump must contain Classes and Enums arrays")
        return cls(data.get("Version"), (APIClass.from_json(x) for x in raw_classes),
                   (APIEnum.from_json(x) for x in raw_enums))

    @classmethod
    def from_file(cls, path: str | Path) -> "APIIndex":
        with Path(path).open("r", encoding="utf-8") as handle:
            return cls.from_dict(json.load(handle))

    def inherited_members(self, class_name: str) -> list[APIMember]:
        result: list[APIMember] = []
        seen: set[tuple[str, str, str]] = set()
        current = class_name
        visited: set[str] = set()
        while current and current not in visited:
            visited.add(current)
            desc = self.classes.get(current)
            if desc is None:
                break
            for member in desc.members:
                key = (member.member_type, member.name, member.class_name)
                if key not in seen:
                    seen.add(key)
                    result.append(member)
            current = desc.superclass
        return result

    def search(self, query: str, limit: int = 100) -> list[tuple[str, str, str]]:
        needle = query.casefold()
        rows: list[tuple[str, str, str]] = []
        for name, desc in self.classes.items():
            if needle in name.casefold():
                rows.append(("Class", name, desc.header()))
            for member in desc.members:
                if needle in member.name.casefold() or needle in member.signature().casefold():
                    rows.append((member.member_type, f"{name}.{member.name}", member.signature()))
                    if len(rows) >= limit:
                        return rows
        return rows

    def render_class(self, class_name: str, include_inherited: bool = False) -> str:
        desc = self.classes.get(class_name)
        if desc is None:
            raise KeyError(class_name)
        members = self.inherited_members(class_name) if include_inherited else desc.members
        lines = [desc.header()]
        if desc.memory_category:
            lines[0] += f" [MemoryCategory={desc.memory_category}]"
        lines.extend("    " + m.signature() for m in members)
        return "\n".join(lines)

    def stats(self) -> dict[str, Any]:
        return {"version": self.version, "classes": len(self.classes), "enums": len(self.enums),
                "members": sum(len(c.members) for c in self.classes.values()),
                "properties": sum(sum(m.member_type == "Property" for m in c.members) for c in self.classes.values()),
                "functions": sum(sum(m.member_type == "Function" for m in c.members) for c in self.classes.values()),
                "events": sum(sum(m.member_type == "Event" for m in c.members) for c in self.classes.values())}
