#!/usr/bin/env python3
"""Safely render macOS LaunchAgent .plist templates using plistlib (XML-safe for arbitrary paths)."""
from __future__ import annotations

import argparse
import plistlib
from pathlib import Path
from typing import Any


def substitute(obj: Any, mapping: dict[str, str]) -> Any:
    if isinstance(obj, str):
        out = obj
        for key, val in mapping.items():
            out = out.replace(key, val)
        return out
    if isinstance(obj, list):
        return [substitute(item, mapping) for item in obj]
    if isinstance(obj, dict):
        return {k: substitute(v, mapping) for k, v in obj.items()}
    return obj


def render_plist(template_path: Path, output_path: Path, mapping: dict[str, str]) -> None:
    with template_path.open("rb") as f:
        data = plistlib.load(f)
    rendered = substitute(data, mapping)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as f:
        plistlib.dump(rendered, f, fmt=plistlib.FMT_XML, sort_keys=False)


def main() -> None:
    p = argparse.ArgumentParser(description="Render a .plist template safely with plistlib")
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

    render_plist(args.template, args.output, mapping)


if __name__ == "__main__":
    main()
