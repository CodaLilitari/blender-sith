# SPDX-License-Identifier: GPL-3.0-or-later
"""Inventory animation call sites in one JK/MotS COG without launching Blender."""
import argparse
from bisect import bisect_right
from collections import Counter
import hashlib
import json
from pathlib import Path
import re

from .gob import read_member

MAX_COG = 1024 * 1024
MAX_RECORDS = 256
LAYERS = {"playkey": "thing_key", "jkplaypovkey": "pov_key", "playmode": "puppet_mode"}
# Mask strings and comments before scanning, keeping every source position intact.
IGNORED = re.compile(r'''"(?:[^"\\]|\\.)*"|'[^'\n]*'|/\*[\s\S]*?(?:\*/|\Z)|//[^\n]*|\#[^\n]*''')
SECTION = re.compile(r"^[ \t]*(symbols|code|end)[ \t]*\r?$", re.I | re.M)
DECL = re.compile(r"^[ \t]*keyframe[ \t]+(\w+)[ \t]*=[ \t]*([^\s=]+\.key)(?=\s|$)", re.I | re.M)
EVENT = re.compile(r"^[ \t]*(?P<label>[a-z_]\w*)[ \t]*:|\b(?P<verb>jkplaypovkey|playkey|playmode)\s*\(", re.I | re.M)


def argument_span(code, start):
    """Stop at the outer comma or closing paren, even for nested calls and indexing."""
    depth = 0
    arg_start = None
    for pos in range(start, min(len(code), start + 2048)):
        ch = code[pos]
        if ch in "([":
            depth += 1
        elif depth and ch in ")]":
            depth -= 1
        elif depth == 0:
            if ch == ";":
                break
            if ch in ",)":
                if arg_start is not None:
                    return arg_start, pos
                if ch == ")":
                    break
                arg_start = pos + 1
    return None


def inspect_routes(path, member=None):
    if member is None:
        if path.suffix.lower() != ".cog":
            raise ValueError("Use an exact .cog member for a .gob or .goo")
        with path.open("rb") as stream:
            data = stream.read(MAX_COG + 1)
        if len(data) > MAX_COG:
            raise ValueError("COG exceeds 1 MiB")
        receipt = {"path": str(path), "sha256": hashlib.sha256(data).hexdigest()}
    else:
        if path.suffix.lower() not in {".gob", ".goo"} or not member.lower().endswith(".cog"):
            raise ValueError("Expected a .gob or .goo and an exact relative .cog member")
        data, receipt = read_member(path, member, max_entries=65536, max_bytes=MAX_COG)
    raw = data.decode("latin1").replace("\r\n", "\n").replace("\r", "\n")
    code = IGNORED.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), raw)
    nl = [i for i, char in enumerate(code) if char == "\n"]
    sections = list(SECTION.finditer(code))
    spans = {a[1].lower(): (a.end(), b.start()) for a, b in zip(sections, sections[1:])
             if b[1].lower() == "end"}
    if "symbols" not in spans or "code" not in spans:
        raise ValueError("Expected SYMBOLS and CODE sections ending in END")
    symbols = {}
    declarations = []
    for match in DECL.finditer(code, *spans["symbols"]):
        name, filename = match.groups()
        if max(len(name), len(filename)) > 128 or len(declarations) >= MAX_RECORDS:
            raise ValueError("COG exceeds the keyframe declaration report limits")
        symbols[name.lower()] = filename
        declarations.append({"symbol": name, "default": filename, "line": bisect_right(nl, match.start()) + 1})

    routes = []
    label = None
    for match in EVENT.finditer(code, *spans["code"]):
        if match["label"]:
            label = match["label"][:128]
            continue
        if len(routes) >= MAX_RECORDS:
            raise ValueError("COG exceeds the animation call-site report limit")
        verb = match["verb"]
        span = argument_span(code, match.end())
        arg = code[slice(*span)].strip() if span else None
        text = raw[slice(*span)].strip() if span else None
        row = {"line": bisect_right(nl, match.start()) + 1, "label": label, "verb": verb,
               "layer": LAYERS[verb.lower()], "argument": text[:192] if text else None}
        if text and len(text) > 192:
            row["argument_truncated"] = True
        if arg and row["layer"] == "puppet_mode" and re.fullmatch(r"\d+|0x[\da-f]+", arg, re.I):
            row["resolution"] = "literal_mode"
        elif arg and row["layer"] != "puppet_mode" and arg.lower() in symbols:
            row.update(resolution="declared_default", default=symbols[arg.lower()])
        elif arg and re.fullmatch(r"\w+\s*\[[\s\S]*\]", arg):
            row["resolution"] = "indexed"
        else:
            row["resolution"] = "runtime_expression" if arg else "unparsed"
        routes.append(row)
    return {"schema": 1, "evidence": "static_cog_call_sites", "source": receipt,
            "layer_counts": dict(Counter(row["layer"] for row in routes)),
            "declarations": declarations, "calls": routes}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", type=Path, help="Loose COG or JK/MotS GOB/GOO archive")
    parser.add_argument("--member", help="Complete internal COG path for archive input")
    args = parser.parse_args()
    try:
        result = inspect_routes(args.path, args.member)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"{exc}\n")
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
