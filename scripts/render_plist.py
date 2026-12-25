#!/usr/bin/env python3
"""Safely render macOS LaunchAgent .plist templates using plistlib (XML-safe for arbitrary paths)."""
from __future__ import annotations

import argparse
import plistlib
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

PLACEHOLDER_RE = re.compile(r"__[A-Z][A-Z0-9_]*__")


def _compile_pattern(mapping: dict[str, str]) -> re.Pattern[str]:
    if not mapping:
        raise ValueError("Empty placeholder mapping")
    if any(not key for key in mapping):
        raise ValueError("Placeholder key must be non-empty")
    keys = sorted(mapping.keys(), key=len, reverse=True)
    return re.compile("|".join(re.escape(k) for k in keys))


def _substitute_walk(
    obj: Any,
    mapping: dict[str, str],
    pattern: re.Pattern[str],
    matched_keys: set[str],
    unreplaced: set[str],
) -> Any:
    if isinstance(obj, str):
        parts: list[str] = []
        pos = 0
        for match in pattern.finditer(obj):
            if match.start() > pos:
                seg = obj[pos : match.start()]
                unreplaced.update(PLACEHOLDER_RE.findall(seg))
                parts.append(seg)
            key = match.group(0)
            matched_keys.add(key)
            parts.append(mapping[key])
            pos = match.end()
        if pos < len(obj):
            tail = obj[pos:]
            unreplaced.update(PLACEHOLDER_RE.findall(tail))
            parts.append(tail)
        return "".join(parts)
    if isinstance(obj, list):
        return [_substitute_walk(item, mapping, pattern, matched_keys, unreplaced) for item in obj]
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if isinstance(k, str):
                unreplaced.update(PLACEHOLDER_RE.findall(k))
            out[k] = _substitute_walk(v, mapping, pattern, matched_keys, unreplaced)
        return out
    return obj


def substitute(obj: Any, mapping: dict[str, str], matched_keys: set[str] | None = None) -> Any:
    pattern = _compile_pattern(mapping)
    matched = matched_keys if matched_keys is not None else set()
    unreplaced: set[str] = set()
    return _substitute_walk(obj, mapping, pattern, matched, unreplaced)


def render_plist(
    template_path: Path,
    output_path: Path,
    mapping: dict[str, str],
    *,
    append_program_args: Sequence[str] = (),
) -> None:
    pattern = _compile_pattern(mapping)
    with template_path.open("rb") as f:
        data = plistlib.load(f)
    matched_keys: set[str] = set()
    unreplaced: set[str] = set()
    rendered = _substitute_walk(data, mapping, pattern, matched_keys, unreplaced)
    if unreplaced:
        raise ValueError(f"Unreplaced placeholder(s) in {template_path}: {', '.join(sorted(unreplaced))}")
    unused = set(mapping.keys()) - matched_keys
    if unused:
        raise ValueError(f"Unused placeholder key(s) for {template_path}: {', '.join(sorted(unused))}")
    if append_program_args:
        if not isinstance(rendered, dict) or not isinstance(rendered.get("ProgramArguments"), list):
            raise ValueError(f"Template {template_path} has no list ProgramArguments for --append-program-arg")
        rendered["ProgramArguments"].extend(str(a) for a in append_program_args)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as f:
        plistlib.dump(rendered, f, fmt=plistlib.FMT_XML, sort_keys=False)


def main() -> None:
    p = argparse.ArgumentParser(description="Render a .plist template safely with plistlib")
    p.add_argument(
        "--append-program-arg",
        action="append",
        default=[],
        help="Append an argument to ProgramArguments (use --append-program-arg=--flag for values starting with '-')",
    )
    p.add_argument("template", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("pairs", nargs="+", help="PLACEHOLDER=VALUE pairs")
    args = p.parse_args()

    mapping: dict[str, str] = {}
    for pair in args.pairs:
        if "=" not in pair:
            raise SystemExit(f"Invalid pair (expected KEY=VALUE): {pair!r}")
        k, v = pair.split("=", 1)
        mapping[k] = v

    render_plist(args.template, args.output, mapping, append_program_args=args.append_program_arg)


if __name__ == "__main__":
    main()
