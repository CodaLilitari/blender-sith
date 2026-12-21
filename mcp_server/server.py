#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Explicitly configured, local stdio MCP tools for Blender-Sith."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sith.motion_routes import MAX_COG, inspect_routes
from mcp_server import characters

VERSION = "1.4.1"
MAX_INPUT = 64 * 1024 * 1024
MAX_LOG = 1024 * 1024
MAX_REPORT = 256 * 1024
# KEY folders: regular .key files directly in the folder, per folder and job.
MAX_KEY_FILES = 512
MAX_KEY_BYTES = 64 * 1024 * 1024
# Everything one audit job snapshots (models, KEYs and reference KEY together).
MAX_JOB_INPUT = 256 * 1024 * 1024
MAX_CHARACTERS = 8
STOCK_MOVE_SIZE = 0.065   # the stock walkplayer template's movesize, which sets the engine floor
AUDIT_SCHEMA = "blender-sith-mcp-audit-v1"
# Accepted report status values, by result section.
AUDIT_STATUSES = {
    "budget": {"within_limits", "over_limits", "counts_only"},
    "segmentation": {"clean", "review", "suspect"},
    "articulation": {"clean", "review", "no_joints"},
    "seat_offsets": {"on_seat", "off_seat", "no_tracks"},
    "ground": {"clear", "review", "empty"},
    "lint": {"consistent", "review", "incompatible", "no_tracks"},
    "track_slots": {"consistent", "review", "incompatible"},
    "slot_ownership": {"clear", "review", "conflict"},
    "reseat": {"fail", "review", "reseated", "unchanged"},
    "motion": {"measured", "within_limits", "over_limits", "insufficient_coverage"},
    "uv_coverage": {"clear", "review", "incompatible"},
    "materials": {"clear", "review", "incompatible"},
    "editions": {"clear", "review", "incompatible"},
    "hierarchy_links": {"consistent", "inconsistent"},
    "seam_closures": {"closed", "partly_closed", "unchanged"},
}
AUDIT_TOOLS = ["audit_budget", "audit_segmentation", "audit_articulation", "audit_ground", "lint_keys",
               "audit_track_slots", "audit_slot_ownership", "reseat_keys", "audit_mats", "audit_editions", "audit_motion",
               "audit_hierarchy_links", "close_seams",
               "audit_uv_coverage", "render_material_preview", "bake_rgb565"]
# Slot ownership: declared body joints, and the longest name a GOB directory entry holds.
MAX_BODY_ENTRIES = 64
MAX_MEMBER_NAME = 127
# A GOB a packed model is read from. Only the named member (at most MAX_INPUT) is copied into the job.
MAX_ARCHIVE = 1024 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 65536
GOB_ENTRY = struct.Struct("<II128s")


def load_helper(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load_helper("sith_mcp_runner", ROOT / "scripts" / "run_regression.py")


def store_blender_alias(path, info):
    local = os.environ.get("LOCALAPPDATA")
    return (os.name == "nt" and local
            and path.parent == Path(local) / "Microsoft" / "WindowsApps"
            and path.name.lower() in {"blender.exe", "blender-launcher.exe"}
            and getattr(info, "st_reparse_tag", None) == 0x8000001B)  # IO_REPARSE_TAG_APPEXECLINK


def checked_path(value, *, directory=False, exists=True, blender_alias=False):
    """Reject relative paths, special files, and every link/junction in a route."""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("Expected an absolute local path")
    supplied = Path(value)
    if not supplied.is_absolute() or ".." in supplied.parts:
        raise ValueError("Paths must be absolute and contain no '..' components")
    path = Path(os.path.abspath(supplied))
    # On Windows reject device/UNC namespaces and alternate data streams.
    if os.name == "nt" and (str(path).startswith("\\\\") or ":" in str(path)[2:]):
        raise ValueError("UNC/device paths and alternate data streams are unsupported")
    is_alias = False
    for part in (path, *path.parents):
        if os.path.lexists(part):
            info = part.lstat()
            if blender_alias and part == path and store_blender_alias(path, info):
                is_alias = True
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise ValueError("Symlink/junction routes are forbidden")
    if exists:
        if directory and not path.is_dir():
            raise ValueError("Expected an existing directory")
        if not directory and not is_alias and not path.is_file():
            raise ValueError("Expected an existing regular file")
    return path if is_alias else path.resolve()


def bounded_json(path):
    if not path.is_file() or path.stat().st_size > MAX_REPORT:
        raise ValueError("Missing or oversized child report")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("Child report must be an object")
    return value


def number(name, value, low, high):
    """A finite int or float (not bool) within [low, high]."""
    if type(value) not in (int, float) or not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{name} must be a finite number from {low:g} to {high:g}")
    return float(value)


def whole(name, value, low, high):
    """An int (not bool) within [low, high]."""
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{name} must be a whole number from {low} to {high}")
    return value


def choice(name, value, choices):
    if value not in choices:
        raise ValueError(f"{name} must be one of: {', '.join(map(str, choices))}")
    return value


def flag(name, value):
    if type(value) is not bool:
        raise ValueError(f"{name} must be true or false")
    return value


def gob_member(stream, member):
    """Locate one exact member of an open JK/MotS version 20 GOB: (offset, length, stored name, archive size).

    Names are compared without case and with either slash, as the engine finds resources. A name
    that two entries carry is refused, and so is a member that leaves the file, overlaps the
    directory or exceeds MAX_INPUT.
    """
    size = stream.seek(0, 2)
    if size > MAX_ARCHIVE:
        raise ValueError("GOB exceeds the 1 GiB limit")
    stream.seek(0)
    header = stream.read(12)
    if len(header) != 12 or header[:8] != b"GOB \x14\x00\x00\x00":
        raise ValueError("Expected a JK/MotS version 20 GOB archive")
    directory, = struct.unpack_from("<I", header, 8)
    if not 12 <= directory <= size - 4:
        raise ValueError("Invalid GOB directory offset")
    stream.seek(directory)
    count, = struct.unpack("<I", stream.read(4))
    end = directory + 4 + count * GOB_ENTRY.size
    if count > MAX_ARCHIVE_ENTRIES or end > size:
        raise ValueError("Truncated or oversized GOB directory")
    table = stream.read(count * GOB_ENTRY.size)
    wanted = member.replace("\\", "/").casefold()
    found = None
    for index in range(count):
        offset, length, raw = GOB_ENTRY.unpack_from(table, index * GOB_ENTRY.size)
        name = raw.partition(b"\0")[0].decode("latin1").replace("\\", "/")
        if name.casefold() != wanted:
            continue
        if found is not None:
            raise ValueError(f"Ambiguous GOB member: {member}")
        if offset < 12 or offset + length > size or (offset < end and offset + length > directory):
            raise ValueError(f"Invalid byte range for GOB member: {member}")
        if length > MAX_INPUT:
            raise ValueError("GOB member exceeds the 64 MiB limit")
        found = offset, length, name
    if found is None:
        raise ValueError(f"Missing exact GOB member: {member}")
    return (*found, size)


def file_names(name, values, *, extension=".key", label="KEY"):
    """Plain file names with ``extension``, each once: no folders, links or wildcards."""
    if values is None:
        return None
    if not isinstance(values, list) or not values or len(values) > MAX_KEY_FILES:
        raise ValueError(f"{name} must list 1 to {MAX_KEY_FILES} {label} file names")
    seen = set()
    for value in values:
        if (not isinstance(value, str) or not value.lower().endswith(extension) or "\x00" in value
                or any(mark in value for mark in ("/", "\\", ":")) or value in (".", "..")):
            raise ValueError(f"{name} must hold plain {extension} file names, not paths: {value!r}")
        if value.casefold() in seen:
            raise ValueError(f"{name} names {value!r} twice")
        seen.add(value.casefold())
    return list(values)


def motion_parameters(settings, available, prop_names):
    """Admission rules for read-only motion jobs. Resource locators are supplied separately."""
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")
    op = choice("operation", settings.get("operation"), ("body", "whirl"))
    common = {"operation", "limits"}
    permitted = ({"outgoing", "incoming", "outgoingFrames", "incomingFrames", "joints"} if op == "whirl" else
                 {"frames", "layers", "baseline", "groups", "feet", "pairs", "probeRanges", "samples",
                  "geoset", "tolerance", "timelineFps"})
    if set(settings) - common - permitted:
        raise ValueError("unknown or non-audit field in motion settings")
    def items(name, values, maximum, minimum=0):
        if not isinstance(values, list) or not minimum <= len(values) <= maximum:
            raise ValueError(f"{name} needs {minimum} to {maximum} items")
        return values
    def node(value):
        return whole("node", value, 0, 1023)
    def part(value):
        return value if isinstance(value, str) and value in prop_names else node(value)
    def key(value):
        if not isinstance(value, str) or value.casefold() not in available:
            raise ValueError("layer or transition KEY must be an explicitly selected filename")
        return available[value.casefold()]
    def frames(name):
        return [number(name, f, 0, 1e7) for f in items(name, settings.get(name), 256, 1)]
    out = {"operation": op}
    if op == "whirl":
        if prop_names:
            raise ValueError("attachments apply only to body audits")
        out.update(outgoing=key(settings.get("outgoing")), incoming=key(settings.get("incoming")),
                   outgoingFrames=frames("outgoingFrames"), incomingFrames=frames("incomingFrames"))
        if len(out["outgoingFrames"]) * len(out["incomingFrames"]) > 4096:
            raise ValueError("split crossfades exceeding 4096 frame combinations")
        if "joints" in settings:
            out["joints"] = [node(v) for v in items("joints", settings["joints"], 128, 1)]
        gates = {"crossfadeDegrees", "withinDegrees", "jumpDegrees"}
    else:
        out["frames"] = frames("frames")
        out["samples"] = whole("samples", settings.get("samples", 160), 1, 2048)
        out["geoset"] = whole("geoset", settings.get("geoset", 0), 0, 63)
        out["tolerance"] = number("tolerance", settings.get("tolerance", .0002), 0, 100)
        if "timelineFps" in settings:
            out["timelineFps"] = number("timelineFps", settings["timelineFps"], .001, 10000)
        for name in ("baseline", "layers"):
            out[name] = []
            for layer in items(name, settings.get(name, []), 16):
                if not isinstance(layer, dict) or set(layer)-{"key", "frame", "rate", "weight", "priority", "clamp"}:
                    raise ValueError("invalid motion layer fields")
                out[name].append(dict(key=key(layer.get("key")), frame=number("frame",layer.get("frame",0),-1e7,1e7),
                                      rate=number("rate",layer.get("rate",0),-1000,1000),
                                      weight=number("weight",layer.get("weight",1),0,16),
                                      priority=whole("priority",layer.get("priority",0),0,255),
                                      clamp=flag("clamp",layer.get("clamp",True))))
        if "groups" in settings:
            out["groups"] = [node(v) for v in items("groups", settings["groups"], 128, 1)]
        if "feet" in settings:
            out["feet"] = [part(v) for v in items("feet", settings["feet"], 128)]
        if "pairs" in settings:
            out["pairs"] = [[part(v) for v in items("pair", pair, 2, 2)]
                            for pair in items("pairs", settings["pairs"], 128, 1)]
        if "probeRanges" in settings:
            out["probeRanges"] = []
            for row in items("probeRanges", settings["probeRanges"], 128):
                a, b, lo, hi = items("range", row, 4, 4)
                out["probeRanges"].append([node(a), node(b), number("lower", lo,-100,100), number("upper",hi,-100,100)])
        gates = {"shareAboveStand", "depthAboveStand", "footBelowStand"}
    limits = settings.get("limits", {})
    if not isinstance(limits, dict) or set(limits)-gates:
        raise ValueError("invalid motion limits for the selected operation")
    out["limits"] = {k: number(k,v,0,1e7) for k,v in limits.items()}
    return out


def validate_gob_stream(stream):
    """Validate an open JK/MotS version-20 GOB header & directory and return (size, count)."""
    size = stream.seek(0, 2)
    if size > MAX_ARCHIVE:
        raise ValueError("GOB exceeds the 1 GiB limit")
    stream.seek(0)
    header = stream.read(12)
    if len(header) != 12 or header[:8] != b"GOB \x14\x00\x00\x00":
        raise ValueError("Expected a JK/MotS version 20 GOB archive")
    directory, = struct.unpack_from("<I", header, 8)
    if not 12 <= directory <= size - 4:
        raise ValueError("Invalid GOB directory offset")
    stream.seek(directory)
    count, = struct.unpack("<I", stream.read(4))
    end = directory + 4 + count * GOB_ENTRY.size
    if count > MAX_ARCHIVE_ENTRIES or end > size:
        raise ValueError("Truncated or oversized GOB directory")
    return size, count


class Service:
    def __init__(self, config):
        allowed = {"addon", "blender", "python", "bpy_site", "read_roots", "job_root", "timeout", "threads",
                   "character_roots", "character_job_root", "mat_folder_mib"}
        if not isinstance(config, dict) or set(config) - allowed:
            raise ValueError("Unknown configuration fields")
        if bool(config.get("blender")) == bool(config.get("python")):
            raise ValueError("Configure exactly one of blender or python")
        self.addon = checked_path(config.get("addon", str(ROOT / "sith")), directory=True)
        checked_path(str(self.addon / "__init__.py"))
        self.route = "blender" if config.get("blender") else "python"
        self.executable = checked_path(config[self.route], blender_alias=self.route == "blender")
        self.bpy_site = None
        if config.get("bpy_site"):
            if self.route != "python":
                raise ValueError("bpy_site requires the python route")
            self.bpy_site = checked_path(config["bpy_site"], directory=True)
        roots = config.get("read_roots")
        if not isinstance(roots, list) or not roots:
            raise ValueError("Configure at least one explicit read root")
        self.read_roots = tuple(checked_path(p, directory=True) for p in roots)
        trusted = config.get("character_roots", [])
        if not isinstance(trusted, list):
            raise ValueError("character_roots must list trusted local character directories")
        self.character_roots = tuple(checked_path(p, directory=True) for p in trusted)
        self.job_root = self._job_root(config.get("job_root"))
        self.character_job_root = self.job_root
        if "character_job_root" in config:
            if not self.character_roots:
                raise ValueError("character_job_root requires character_roots")
            self.character_job_root = self._job_root(config["character_job_root"])
        self.timeout = config.get("timeout", 120)
        self.threads = config.get("threads", 2)
        self.mat_folder_bytes = whole("mat_folder_mib", config.get("mat_folder_mib", 64), 1, 128) << 20
        if type(self.timeout) not in (int, float) or not math.isfinite(self.timeout) or not 1 <= self.timeout <= 1800:
            raise ValueError("timeout must be finite seconds between 1 and 1800")
        if type(self.threads) is not int or not 1 <= self.threads <= 64:
            raise ValueError("threads must be between 1 and 64")
        self.job_root.mkdir(parents=True, exist_ok=True)
        self.character_job_root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()

    def _job_root(self, value):
        root = checked_path(value, directory=True, exists=False)
        for candidate in (root, *root.parents):
            if os.path.lexists(candidate / ".git"):
                raise ValueError("Job root must be outside every Git checkout")
        if any(root == p or p in root.parents for p in (ROOT, self.addon)):
            raise ValueError("Job root must be outside source directories")
        if any(root == p or root in p.parents for p in (ROOT, self.addon)):
            raise ValueError("Job root must not contain source directories")
        return root

    def source(self, value, extension=".3do", *, limit=None):
        path = checked_path(value)
        if not any(path.is_relative_to(root) for root in self.read_roots):
            raise ValueError("Input is outside configured read roots")
        if path.suffix.lower() != extension:
            raise ValueError(f"Input must be a {extension} file")
        if path.stat().st_size > (MAX_INPUT if limit is None else limit):
            mib = 64 if limit is None else limit // (1024 * 1024)
            raise ValueError(f"Input exceeds the {mib} MiB limit")
        return path

    def gob_archive(self, value):
        """An allowlisted .gob up to 1 GiB with a valid directory, checked before any job exists."""
        path = checked_path(value)
        if not any(path.is_relative_to(root) for root in self.read_roots):
            raise ValueError("Input is outside configured read roots")
        if path.suffix.lower() != ".gob":
            raise ValueError("Input must be a .gob file")
        with path.open("rb") as stream:
            validate_gob_stream(stream)
        return path

    @staticmethod
    def archive_receipt(path):
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            size = stream.seek(0, 2)
            if size > MAX_ARCHIVE:
                raise ValueError("GOB exceeds the 1 GiB limit")
            stream.seek(0)
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return {"source": str(path), "size": size, "sha256": digest.hexdigest()}

    def mat_folder(self, value, *, allow_empty=False):
        """List regular .mat files directly in an allowlisted folder, before any job exists."""
        folder = checked_path(value, directory=True)
        if not any(folder.is_relative_to(root) for root in self.read_roots):
            raise ValueError("MAT folder is outside configured read roots")
        found, skipped = {}, {"links": 0, "not_regular": 0}
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".mat"):
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                    skipped["links"] += 1
                elif not stat.S_ISREG(info.st_mode):
                    skipped["not_regular"] += 1
                else:
                    found.setdefault(entry.name.casefold(), []).append((entry.name, info.st_size))
        chosen = []
        for key in sorted(found):
            if len(found[key]) > 1:
                raise ValueError("MAT names differ only in case: " + ", ".join(sorted(n for n, _ in found[key])))
            chosen.append(found[key][0])
        chosen.sort(key=lambda item: (item[0].casefold(), item[0]))
        if not chosen and not allow_empty:
            raise ValueError("MAT folder has no regular .mat files")
        if len(chosen) > MAX_KEY_FILES:
            raise ValueError(f"Select at most {MAX_KEY_FILES} MATs; the folder has {len(chosen)}")
        if any(size > MAX_INPUT for _, size in chosen):
            raise ValueError("A MAT exceeds the 64 MiB per-file limit")
        if sum(size for _, size in chosen) > self.mat_folder_bytes:
            raise ValueError(f"Selected MATs exceed the {self.mat_folder_bytes >> 20} MiB folder limit")
        return {"folder": folder, "files": [(name, folder / name, size) for name, size in chosen], "skipped": skipped}

    def archive(self, value, member):
        """An allowlisted .gob that holds ``member``, checked before any job exists."""
        path = checked_path(value)
        if not any(path.is_relative_to(root) for root in self.read_roots):
            raise ValueError("Input is outside configured read roots")
        if path.suffix.lower() != ".gob":
            raise ValueError("Input must be a .gob file")
        with path.open("rb") as stream:
            gob_member(stream, member)
        return path

    @staticmethod
    def snapshot_member(source, member, destination):
        """Copy one member of a GOB into the job and hash the whole archive, from one open file."""
        with source.open("rb") as stream:
            offset, length, name, size = gob_member(stream, member)
            stream.seek(offset)
            data = stream.read(length)
            if len(data) != length:
                raise ValueError(f"Truncated GOB member: {member}")
            stream.seek(0)
            whole = hashlib.sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                whole.update(chunk)
        destination.write_bytes(data)
        return {"source": str(source), "member": name, "sha256": hashlib.sha256(data).hexdigest(), "size": length,
                "archive": {"sha256": whole.hexdigest(), "size": size}}

    def character_path(self, value):
        path = checked_path(value)
        if not any(path.is_relative_to(root) for root in self.character_roots):
            raise ValueError("Character is outside configured character_roots")
        if not 0 < path.stat().st_size <= MAX_INPUT:
            raise ValueError("Character inputs must be nonempty and at most 64 MiB")
        return path

    @staticmethod
    def character_digest(path):
        with checked_path(str(path)).open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()

    @staticmethod
    def character_report(path):
        return bounded_json(checked_path(str(path)))

    @staticmethod
    def character_output(job, name):
        path = checked_path(str(job / name))
        if path.parent != job or not 0 < path.stat().st_size <= MAX_JOB_INPUT:
            raise ValueError("Invalid character output size or path")
        return {"file": name, "bytes": path.stat().st_size, "sha256": Service.character_digest(path)}

    def motion_routes(self, path, member=None):
        ext = Path(path).suffix.lower()
        if ext not in {".cog", ".gob", ".goo"}:
            raise ValueError("Expected a .cog, .gob or .goo")
        source = self.source(path, ext, limit=MAX_COG if ext == ".cog" else 512 * 1024 * 1024)
        return inspect_routes(source, member)

    @staticmethod
    def snapshot(source, destination):
        with source.open("rb") as stream:
            data = stream.read(MAX_INPUT + 1)
        if len(data) > MAX_INPUT:
            raise ValueError("Input grew beyond the 64 MiB limit")
        destination.write_bytes(data)
        return hashlib.sha256(data).hexdigest()

    def key_folder(self, value, names=None):
        """List the regular .key files directly in an allowlisted folder, before any job exists.

        Subfolders are not searched. Links, junctions and other special .key entries are skipped
        and counted. ``names`` selects files by name, ignoring case. The selection must hold 1 to
        MAX_KEY_FILES files of at most MAX_KEY_BYTES together. KEY names that differ only in case
        are refused: the engine looks KEYs up without case.
        """
        folder = checked_path(value, directory=True)
        if not any(folder.is_relative_to(root) for root in self.read_roots):
            raise ValueError("KEY folder is outside configured read roots")
        found, skipped = {}, {"links": 0, "not_regular": 0}
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.lower().endswith(".key"):
                    continue
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                    skipped["links"] += 1
                elif not stat.S_ISREG(info.st_mode):
                    skipped["not_regular"] += 1
                else:
                    found.setdefault(entry.name.casefold(), []).append((entry.name, info.st_size))
        wanted = sorted(found) if names is None else [name.casefold() for name in file_names("keys", names)]
        chosen = []
        for key in wanted:
            if key not in found:
                raise ValueError(f"KEY folder has no regular file named {names[wanted.index(key)]!r}")
            if len(found[key]) > 1:
                raise ValueError("KEY names differ only in case: " + ", ".join(sorted(n for n, _ in found[key])))
            chosen.append(found[key][0])
        chosen.sort(key=lambda item: (item[0].casefold(), item[0]))
        if not chosen:
            raise ValueError("KEY folder has no regular .key files")
        if len(chosen) > MAX_KEY_FILES:
            raise ValueError(f"Select at most {MAX_KEY_FILES} KEYs; the folder has {len(chosen)}")
        if sum(size for _, size in chosen) > MAX_KEY_BYTES:
            raise ValueError("Selected KEYs exceed the 64 MiB folder limit")
        return {"folder": folder, "files": [(name, folder / name, size) for name, size in chosen], "skipped": skipped}

    def snapshot_keys(self, listing, destination, *, materials=False):
        """Copy a listed KEY or MAT selection and recheck the applicable cap on the actual bytes."""
        limit = self.mat_folder_bytes if materials else MAX_KEY_BYTES
        kind = "MAT" if materials else "KEY"
        destination.mkdir(parents=True)
        files, total = [], 0
        for name, path, _ in listing["files"]:
            source = checked_path(str(path))
            digest = self.snapshot(source, destination / name)
            size = (destination / name).stat().st_size
            total += size
            if total > limit:
                raise ValueError(f"{kind} folder grew beyond the {limit >> 20} MiB limit")
            files.append({"name": name, "size": size, "sha256": digest})
        manifest = {"folder": str(listing["folder"]), "count": len(files), "bytes": total,
                    "skipped": listing["skipped"], "files": files}
        return manifest, [str(destination / item["name"]) for item in files]

    def reference_input(self, reference_key, reference_frame, zero_rotations):
        """Validate the reference pose: the rest pose, or a KEY with a frame and an explicit rotation rule."""
        frame = number("reference_frame", reference_frame, -1e6, 1e6)
        if zero_rotations is not None:
            flag("zero_rotations", zero_rotations)
        if reference_key is None:
            if zero_rotations:
                raise ValueError("zero_rotations needs reference_key: the rest pose has no KEY to zero")
            if frame != 0:
                raise ValueError("reference_frame needs reference_key")
            return None, {"pose": "rest"}
        if zero_rotations is None:
            raise ValueError("With reference_key, state zero_rotations: true for characters cut with straight joints at "
                             "the stand KEY's seats (Red's Kyle-skeleton builds), false to keep the KEY's rotations")
        path = self.source(reference_key, ".key")
        return path, {"pose": "key", "name": path.name, "frame": frame, "zero_rotations": zero_rotations}

    @contextmanager
    def job(self, operation):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Another job is running; retry after it completes")
        try:
            root = self.character_job_root if operation in characters.TOOLS else self.job_root
            checked_path(str(root), directory=True)
            for parent in (root, *root.parents):
                if os.path.lexists(parent / ".git"):
                    raise ValueError("Job root acquired a Git ancestor")
            path = root / (operation + "-" + uuid.uuid4().hex)
            path.mkdir(exist_ok=False)
            yield path
        finally:
            self.lock.release()

    def info(self):
        return {"server": "blender-sith", "version": VERSION, "transport": "stdio",
                "runtime_route": self.route, "timeout_seconds": self.timeout, "threads": self.threads,
                "read_roots": [str(p) for p in self.read_roots], "job_root": str(self.job_root),
                "input_limit_bytes": MAX_INPUT, "key_folder_limits": {"files": MAX_KEY_FILES, "bytes": MAX_KEY_BYTES},
                "mat_folder_limits": {"files": MAX_KEY_FILES, "bytes": self.mat_folder_bytes},
                "job_input_limit_bytes": MAX_JOB_INPUT, "report_limit_bytes": MAX_REPORT,
                "tools": ["server_info", "inspect_motion_routes", "inspect_3do", "audit_model_key", "convert_3do_to_blend", "run_regression", "build_extension",
                          *AUDIT_TOOLS, *(characters.TOOLS if self.character_roots else ())],
                "character_roots": [str(p) for p in self.character_roots],
                "character_job_root": str(self.character_job_root) if self.character_roots else None,
                "limits": ["Local trusted-user service, not an OS sandbox", "No interactive session or arbitrary Python tool",
                           "convert_3do_to_blend is geometry-only. Texture jobs require explicit MAT/PNG inputs",
                           "No game-runtime compatibility claim",
                           "Audits are geometric checks of native files; a human or a game test must still accept a model",
                           "Audit jobs share the configured timeout; a full joint-gap sweep of 91 KEYs can take minutes"]}

    def environment(self, job):
        return runner.isolated_environment(job, self.threads, prefix="prefs-")

    def execute(self, command, job, *, timeout=None):
        """Capture bounded logs; never forward Blender stdout to the MCP wire."""
        receipt = {"status": "launch_failed", "exit_code": None}
        started = time.monotonic()
        process = None
        readers = []

        def drain(pipe, path):
            kept = 0
            with pipe, path.open("xb") as log:
                while block := pipe.read(65536):
                    if kept < MAX_LOG:
                        chunk = block[:MAX_LOG - kept]
                        log.write(chunk)
                        kept += len(chunk)

        try:
            process = subprocess.Popen(command, cwd=job, env=self.environment(job), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name != "nt")
            for stream, name in ((process.stdout, "stdout.log"), (process.stderr, "stderr.log")):
                reader = threading.Thread(target=drain, args=(stream, job / name), daemon=True)
                reader.start()
                readers.append(reader)
            receipt["exit_code"] = process.wait(timeout=timeout or self.timeout)
            receipt["status"] = "completed" if process.returncode == 0 else "process_failed"
        except subprocess.TimeoutExpired:
            receipt["status"] = "timeout"
            receipt["owned_tree_cleanup_succeeded"] = runner.terminate_tree(process)
            receipt["exit_code"] = process.returncode
        except BaseException:
            if process is not None and process.poll() is None:
                runner.terminate_tree(process)
            raise
        finally:
            for reader in readers:
                reader.join(timeout=2)
            receipt["elapsed_seconds"] = round(time.monotonic() - started, 3)
            (job / "process.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return receipt

    def runtime_command(self, worker, request):
        if self.route == "blender":
            return [str(self.executable), "--background", "--factory-startup", "--offline-mode", "--disable-autoexec", "--threads", str(self.threads),
                    "--python-exit-code", "1", "--python", str(worker), "--", str(request)]
        return [str(self.executable), "-B", str(worker), str(request)]

    def model_job(self, path, convert, key_path=None, key_target="JKDF2"):
        source = self.source(path)
        key = None
        if key_path is not None:
            if convert or key_target not in {"JKDF2", "MOTS"}:
                raise ValueError("Choose JKDF2 or MOTS for the KEY binding audit")
            key = self.source(key_path, ".key")
        operation = "audit" if key else ("convert" if convert else "inspect")
        with self.job(operation) as job:
            snapshot = job / "input.3do"
            input_hash = self.snapshot(source, snapshot)
            key_fields = {}
            if key:
                key_hash = self.snapshot(key, job / "input.key")
                key_fields = {"key": str(job / "input.key"), "key_name": key.name, "key_target": key_target}
            before = runner.source_hashes(self.addon)
            request = job / "request.json"
            request.write_text(json.dumps({**key_fields, "addon": str(self.addon), "input": str(snapshot), "output": str(job / "model.blend") if convert else None,
                                           "report": str(job / "model.json"), "threads": self.threads,
                                           "bpy_site": str(self.bpy_site) if self.bpy_site else None}), encoding="utf-8")
            process = self.execute(self.runtime_command(ROOT / "mcp_server" / "worker.py", request), job)
            result = {"job_id": job.name, "job_directory": str(job), "input_sha256": input_hash, **process}
            if key:
                result["key_sha256"] = key_hash
            if process["status"] == "process_failed" and (job / "diagnostic.json").is_file():
                result["diagnostic"] = bounded_json(job / "diagnostic.json").get("detail")
            result["source_unchanged"] = before == runner.source_hashes(self.addon)
            if process["status"] == "completed":
                try:
                    result["model"] = bounded_json(job / "model.json")
                    if result["model"].get("schema") != "blender-sith-mcp-model-v1":
                        raise ValueError("Wrong model report schema")
                    if key and result["model"].get("binding", {}).get("status") not in {"consistent", "review", "incompatible", "no_tracks"}:
                        raise ValueError("Missing KEY binding result")
                    if convert:
                        output = checked_path(str(job / "model.blend"))
                        result["output"] = {"path": str(output), "sha256": runner.digest(output), "size": output.stat().st_size}
                    result["status"] = "passed" if result["source_unchanged"] else "source_changed"
                except (ValueError, OSError):
                    result["status"] = "invalid_report"
            (job / "receipt.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            return result

    def regression(self):
        with self.job("regression") as job:
            output = job / "regression"
            command = [sys.executable, "-B", str(ROOT / "scripts" / "run_regression.py"), "--" + self.route, str(self.executable),
                       "--addon", str(self.addon), "--output", str(output), "--timeout", str(self.timeout), "--threads", str(self.threads)]
            if self.bpy_site:
                command += ["--bpy-site", str(self.bpy_site)]
            process = self.execute(command, job, timeout=self.timeout + 45)
            result = {"job_id": job.name, "job_directory": str(job), **process}
            if process["status"] == "completed":
                try:
                    receipt = bounded_json(output / "receipt.json")
                    if receipt.get("status") != "passed" or receipt.get("source_unchanged") is not True:
                        raise ValueError("Regression did not pass")
                    result.update(status="passed", regression=receipt.get("regression"), runtime=receipt.get("runtime"))
                except (ValueError, OSError):
                    result["status"] = "invalid_report"
            return result

    def package(self):
        if (self.addon.name != "sith" or not (self.addon.parent / "LICENSE").is_file()
                or not (self.addon / "blender_manifest.toml").is_file()):
            raise ValueError("Packaging requires the configured source checkout's sith directory, manifest and sibling LICENSE")
        with self.job("package") as job:
            process = self.execute([sys.executable, "-B", str(ROOT / "scripts" / "build_extension.py"),
                                    "--source-dir", str(self.addon.parent), "--output-dir", str(job / "package")], job)
            result = {"job_id": job.name, "job_directory": str(job), "source": str(self.addon),
                      "validator": {"status": "not_run", "reason": "Package creation did not complete"}, **process}
            if process["status"] == "completed":
                receipts = list((job / "package").glob("*.receipt.json"))
                if len(receipts) != 1:
                    result["status"] = "invalid_report"
                else:
                    receipt = bounded_json(receipts[0])
                    archive = job / "package" / receipt["archive"]["name"]
                    if archive.parent != job / "package" or runner.digest(archive) != receipt["archive"]["sha256"]:
                        result["status"] = "invalid_report"
                    else:
                        result.update(status="passed", archive={**receipt["archive"], "path": str(archive)}, receipt=str(receipts[0]))
                        if self.route != "blender":
                            result["validator"] = {"status": "not_run", "reason": "Python+bpy route has no configured Blender CLI executable"}
                        else:
                            validation_job = job / "official-validation"
                            validation_job.mkdir(exist_ok=False)
                            command = [str(self.executable), "--background", "--factory-startup", "--offline-mode",
                                       "--disable-autoexec", "--threads", str(self.threads), "--command", "extension", "validate", str(archive)]
                            try:
                                validation = self.execute(command, validation_job)
                            except OSError as exc:
                                validation = {"status": "launch_failed", "exit_code": None, "error_type": type(exc).__name__}
                            result["validator"] = {**validation, "method": "blender_builtin_extension_validate", "logs_directory": str(validation_job)}
                            if validation["status"] == "completed":
                                result["validator"]["status"] = "passed"
                            else:
                                result["status"] = "validation_failed"
            (job / "receipt.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            return result

    @staticmethod
    def written_files(folder, claimed):
        """Check the files a job says it wrote into ``folder`` and return the server's own record of them.

        Each entry gives a file name, a size and a SHA-256. The name must be a regular file directly
        in ``folder``, with no link on its route, and the size and digest must match. ``folder`` must
        hold nothing else, so the list is complete. Entries carry no paths, so a long job root
        cannot push the result past ``MAX_REPORT``.
        """
        folder = checked_path(str(folder), directory=True)
        if not isinstance(claimed, list) or len(claimed) > MAX_KEY_FILES:
            raise ValueError("Missing or oversized output list")
        outputs = {}
        for item in claimed:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError("Malformed output entry")
            path = checked_path(str(folder / item["name"]))
            if path.parent != folder or path.name != item["name"] or path.name in outputs:
                raise ValueError("Output outside the job's output folder")
            size, digest = path.stat().st_size, runner.digest(path)
            if item.get("size") != size or item.get("sha256") != digest:
                raise ValueError("Output record does not match the file")
            outputs[path.name] = {"name": path.name, "path": str(path), "size": size, "sha256": digest}
        if {entry.name for entry in folder.iterdir()} != set(outputs):
            raise ValueError("The output folder holds files the result does not list")
        return list(outputs.values())

    def audit_job(self, kind, parameters, sections, *, model=None, keys=None, reference=None, characters=(), attachments=(),
                  outputs=None, reference_model=None, puppet=None, model_member=None,
                  mats=None, mat_files=None, cmp_file=None, png_file=None, model_gob=None, gob_8bit=None, gob_16bit=None):
        """Snapshot the named inputs, run one fixed audit in the configured runtime, accept a bounded result.

        ``model`` and ``reference`` are checked paths, ``keys`` a ``key_folder`` listing and
        ``characters`` (name, model path, listing) triples. ``reference_model`` (a 3DO) and
        ``puppet`` (a PUP) are checked paths of the slot-ownership audit. With ``model_member``,
        ``model`` is a GOB (``archive``) and only that member is copied into the job, as its
        model. ``mats`` is a ``mat_folder`` listing, ``mat_files`` is a list of checked loose
        MAT paths, ``cmp_file`` is an optional checked CMP path, and ``model_gob`` / ``gob_8bit`` /
        ``gob_16bit`` are allowlisted read-only GOB archives (up to 1 GiB each). ``sections`` maps
        each result section the audit must return to its accepted status values. The worker writes
        the complete report to ``report.json`` and the bounded summary returned here to ``result.json``.

        ``outputs`` names the one folder of the job that the audit writes files into (the reseat
        pass: ``reseated``; seam closures: ``closed``; or texture tools). The result must list every file there, and
        ``written_files`` checks them before they are returned under ``outputs``. A result of any
        other audit that lists outputs is refused.
        """
        listings = ([keys] if keys is not None else []) + ([mats] if mats is not None else []) + [listing for _, _, listing in characters]
        # A packed model's archive is not copied: its member is bounded by MAX_INPUT, and the job is summed below.
        paths = ([path for path in (None if model_member else model, reference, reference_model, puppet, cmp_file, png_file)
                  if path is not None] + [path for _, path, _ in characters] + list(mat_files or ()))
        paths.extend(path for _, _, path in attachments)
        sizes = [path.stat().st_size for path in paths] + [size for listing in listings for _, _, size in listing["files"]]
        if sum(sizes) > MAX_JOB_INPUT:
            raise ValueError("The inputs of one audit job exceed the 256 MiB limit")
        with self.job("audit-" + kind) as job:
            inputs, request_inputs = {}, {}
            if model is not None and model_member is not None:
                inputs["model"] = self.snapshot_member(model, model_member, job / "input.3do")
                request_inputs["model"] = str(job / "input.3do")
            elif model is not None:
                inputs["model"] = {"source": str(model), "sha256": self.snapshot(model, job / "input.3do"),
                                   "size": (job / "input.3do").stat().st_size}
                request_inputs["model"] = str(job / "input.3do")
            for name, path, copy in (("reference_model", reference_model, job / "reference.3do"),
                                     ("puppet", puppet, job / "puppet.pup"),
                                     ("cmp", cmp_file, job / "palette.cmp"),
                                     ("png", png_file, job / "source.png")):
                if path is not None:
                    inputs[name] = {"source": str(path), "sha256": self.snapshot(path, copy),
                                    "size": copy.stat().st_size}
                    request_inputs[name] = str(copy)
            if reference is not None:
                inputs["reference_key"] = {"source": str(reference), "sha256": self.snapshot(reference, job / "reference.key"),
                                           "size": (job / "reference.key").stat().st_size}
                request_inputs["reference"] = str(job / "reference.key")
            if keys is not None:
                inputs["keys"], request_inputs["keys"] = self.snapshot_keys(keys, job / "keys")
            if attachments:
                inputs["attachments"], request_inputs["attachments"] = [], []
                for index, (name, joint, path) in enumerate(attachments):
                    dest = job / f"prop-{index}.3do"
                    digest = self.snapshot(checked_path(str(path)), dest)
                    inputs["attachments"].append({"name": name, "joint": joint, "source": str(path),
                                                  "sha256": digest, "size": dest.stat().st_size})
                    request_inputs["attachments"].append({"name": name, "joint": joint, "model": str(dest)})
            if mats is not None:
                inputs["mats"], request_inputs["mats"] = self.snapshot_keys(mats, job / "mats", materials=True)
                request_inputs["mat_dir"] = str(job / "mats")
            if mat_files:
                manifest_files, copied = [], []
                for idx, path in enumerate(mat_files):
                    source = checked_path(str(path))
                    # Keep explicit files out of the directory scan. Preserve each basename
                    # for sky matching even when two folders contain the same name.
                    target = job / "loose_mats" / str(idx) / source.name
                    target.parent.mkdir(parents=True)
                    digest = self.snapshot(source, target)
                    size = target.stat().st_size
                    manifest_files.append({"name": source.name, "source": str(source), "size": size, "sha256": digest})
                    copied.append(str(target))
                inputs["mat_files"] = manifest_files
                request_inputs["mat_files"] = copied
            if model_gob is not None:
                inputs["model_gob"] = self.archive_receipt(model_gob)
                request_inputs["model_gob"] = str(model_gob)
            if gob_8bit is not None:
                inputs["gob_8bit"] = self.archive_receipt(gob_8bit)
                request_inputs["gob_8bit"] = str(gob_8bit)
            if gob_16bit is not None:
                inputs["gob_16bit"] = self.archive_receipt(gob_16bit)
                request_inputs["gob_16bit"] = str(gob_16bit)
            if characters:
                inputs["characters"], request_inputs["characters"] = [], []
                for index, (name, path, listing) in enumerate(characters):
                    folder = job / "characters" / str(index)
                    folder.mkdir(parents=True)
                    manifest, paths = self.snapshot_keys(listing, folder / "keys")
                    digest = self.snapshot(path, folder / "input.3do")
                    inputs["characters"].append({"name": name, "model": {"source": str(path), "sha256": digest,
                                                 "size": (folder / "input.3do").stat().st_size}, "keys": manifest})
                    request_inputs["characters"].append({"name": name, "model": str(folder / "input.3do"), "keys": paths})
            total = sum(path.stat().st_size for path in job.rglob("*") if path.is_file())
            if total > MAX_JOB_INPUT:
                raise ValueError("The inputs of one audit job grew beyond the 256 MiB limit")
            before = runner.source_hashes(self.addon)
            request = job / "request.json"
            request.write_text(json.dumps({"kind": kind, "addon": str(self.addon), "threads": self.threads,
                                           "bpy_site": str(self.bpy_site) if self.bpy_site else None,
                                           "parameters": parameters, "inputs": request_inputs,
                                           "report": str(job / "report.json"), "result": str(job / "result.json"),
                                           "progress": str(job / "progress.json")}), encoding="utf-8")
            process = self.execute(self.runtime_command(ROOT / "mcp_server" / "audit_worker.py", request), job)
            result = {"job_id": job.name, "job_directory": str(job), "audit_kind": kind, "inputs": inputs, **process}
            if process["status"] == "process_failed" and (job / "diagnostic.json").is_file():
                result["diagnostic"] = bounded_json(job / "diagnostic.json").get("detail")
            if process["status"] != "completed" and (job / "progress.json").is_file():
                try:
                    result["progress"] = bounded_json(job / "progress.json")
                except (ValueError, OSError):
                    pass
            result["source_unchanged"] = before == runner.source_hashes(self.addon)
            if process["status"] == "completed":
                try:
                    audit = bounded_json(job / "result.json")
                    if audit.get("schema") != AUDIT_SCHEMA or audit.get("kind") != kind:
                        raise ValueError("Wrong audit result schema")
                    for section, accepted in sections.items():
                        if not isinstance(audit.get(section), dict) or audit[section].get("status") not in accepted:
                            raise ValueError("Missing audit section " + section)
                    claimed = audit.pop("outputs", None)
                    if outputs is None and claimed is not None:
                        raise ValueError("This audit writes no files")
                    written = self.written_files(job / outputs, claimed) if outputs is not None else None
                    report = checked_path(str(job / "report.json"))
                    result["audit"] = audit
                    if written is not None:
                        result["outputs"] = written
                    result["report"] = {"path": str(report), "sha256": runner.digest(report), "size": report.stat().st_size}
                    result["status"] = "passed" if result["source_unchanged"] else "source_changed"
                except (ValueError, OSError):
                    result["status"] = "invalid_report"
            (job / "receipt.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
            return result

    def audit_budget(self, path, target="JKDF2"):
        choice("target", target, ("JKDF2", "MOTS", "IJIM", "GRIM"))
        return self.audit_job("budget", {"target": target}, {"budget": AUDIT_STATUSES["budget"]}, model=self.source(path))

    def audit_motion(self, model_path, key_dir, keys, settings, attachments=None):
        """Take snapshots of explicit read roots and pass only validated audit parameters to the native worker."""
        if not isinstance(keys, list) or len(keys) > 16:
            raise ValueError("keys must list up to 16 plain .key filenames")
        names = file_names("keys", keys) if keys else []
        if not names and key_dir is not None:
            raise ValueError("omit key_dir for a rest-only audit")
        model = self.source(model_path)
        listing = self.key_folder(key_dir, names) if names else None
        available = {name.casefold(): name for name, _, _ in listing["files"]} if listing else {}
        if attachments is None:
            attachments = []
        if not isinstance(attachments, list) or len(attachments) > 8:
            raise ValueError("attachments must list up to 8 mounted props")
        props = []
        labels = set()
        for item in attachments:
            if not isinstance(item, dict) or set(item) != {"name", "joint", "model_path"}:
                raise ValueError("each attachment needs name, joint and allowlisted model_path")
            name = item["name"]
            if not isinstance(name, str) or not name.isidentifier() or len(name) > 40 or name in labels:
                raise ValueError("attachment names must be distinct identifiers of up to 40 characters")
            joint = whole("joint", item["joint"], 0, 1023)
            props.append((name, joint, self.source(item["model_path"])))
            labels.add(name)
        parameters = motion_parameters(settings, available, labels)
        parameters["model_name"] = model.name
        return self.audit_job("motion", parameters, {"motion": AUDIT_STATUSES["motion"]}, model=model,
                              keys=listing, attachments=props)

    def audit_segmentation(self, model_path, reference_key=None, reference_frame=0.0, zero_rotations=None,
                           key_dir=None, keys=None, step=2.0, geoset=0, detail="review", to_end=False):
        step = number("step", step, 0.05, 1000)
        geoset = whole("geoset", geoset, 0, 63)
        choice("detail", detail, ("high", "review", "info"))
        flag("to_end", to_end)
        if keys is not None and key_dir is None:
            raise ValueError("keys selects files of key_dir; give key_dir")
        if to_end and key_dir is None:
            raise ValueError("to_end samples the test poses of key_dir; give key_dir")
        reference, pose = self.reference_input(reference_key, reference_frame, zero_rotations)
        model = self.source(model_path)
        listing = self.key_folder(key_dir, keys) if key_dir is not None else None
        parameters = {"reference": pose, "step": step, "geoset": geoset, "detail": detail, "to_end": to_end}
        return self.audit_job("segmentation", parameters, {"segmentation": AUDIT_STATUSES["segmentation"]},
                              model=model, keys=listing, reference=reference)

    def audit_articulation(self, model_path, key_dir, keys=None, step=2.0, reference_key=None, reference_frame=0.0,
                           zero_rotations=None, joints="derived", scale=1.0, seat_offsets=True, geoset=0,
                           to_end=False):
        step = number("step", step, 0.05, 1000)
        scale = number("scale", scale, 0.01, 100)
        geoset = whole("geoset", geoset, 0, 63)
        choice("joints", joints, ("derived", "kyle"))
        flag("seat_offsets", seat_offsets)
        flag("to_end", to_end)
        reference, pose = self.reference_input(reference_key, reference_frame, zero_rotations)
        model = self.source(model_path)
        listing = self.key_folder(key_dir, keys)
        sections = {"articulation": AUDIT_STATUSES["articulation"]}
        if seat_offsets:
            sections["seat_offsets"] = AUDIT_STATUSES["seat_offsets"]
        parameters = {"reference": pose, "step": step, "joints": joints, "scale": scale, "seat_offsets": seat_offsets,
                      "geoset": geoset, "to_end": to_end}
        return self.audit_job("articulation", parameters, sections, model=model, keys=listing, reference=reference)

    def audit_ground(self, model_path, key_dir, keys=None, step=1.0, floor="engine", move_size=STOCK_MOVE_SIZE,
                     thing_height=0.0, crouch_keys=None, contacts=None, travel=None, geoset=0, to_end=False):
        step = number("step", step, 0.05, 1000)
        geoset = whole("geoset", geoset, 0, 63)
        flag("to_end", to_end)
        if floor not in ("engine", "rest"):
            if type(floor) not in (int, float):
                raise ValueError("floor must be 'engine', 'rest' or a height in JK units")
            floor = number("floor", floor, -1000, 1000)
        move_size = number("move_size", move_size, 0, 100)
        thing_height = number("thing_height", thing_height, 0, 100)
        if floor != "engine" and (crouch_keys or move_size != STOCK_MOVE_SIZE or thing_height):
            raise ValueError("crouch_keys, move_size and thing_height set the engine floor; use floor='engine'")
        crouch = file_names("crouch_keys", crouch_keys) or []
        if contacts is not None:
            if (not isinstance(contacts, list) or not contacts or len(contacts) > 64
                    or any(type(c) not in (int, str) or (type(c) is int and c < 0) for c in contacts)):
                raise ValueError("contacts must list 1 to 64 node names or indices")
        directions = {}
        if travel is not None:
            if not isinstance(travel, dict) or len(travel) > MAX_KEY_FILES:
                raise ValueError("travel maps KEY file names to (x, y) directions")
            file_names("travel", list(travel))
            for name, direction in travel.items():
                if (not isinstance(direction, list) or len(direction) != 2
                        or any(type(v) not in (int, float) or not math.isfinite(v) for v in direction)
                        or not any(direction)):
                    raise ValueError(f"travel[{name!r}] must be a nonzero (x, y) direction")
                directions[name] = [float(v) for v in direction]
        model = self.source(model_path)
        listing = self.key_folder(key_dir, keys)
        selected = {name.casefold(): name for name, _, _ in listing["files"]}
        for name in [*crouch, *directions]:
            if name.casefold() not in selected:
                raise ValueError(f"{name!r} is not among the selected KEYs")
        parameters = {"step": step, "floor": floor, "move_size": move_size, "thing_height": thing_height,
                      "crouch_keys": [selected[name.casefold()] for name in crouch], "contacts": contacts,
                      "travel": {selected[name.casefold()]: value for name, value in directions.items()},
                      "geoset": geoset, "to_end": to_end}
        return self.audit_job("ground", parameters, {"ground": AUDIT_STATUSES["ground"]}, model=model, keys=listing)

    def lint_keys(self, key_dir, keys=None, model_path=None, target="JKDF2", pops=True, loop_seam=False):
        choice("target", target, ("JKDF2", "MOTS"))
        flag("pops", pops)
        if not isinstance(loop_seam, bool) and loop_seam != "auto":
            raise ValueError("loop_seam must be true, false or 'auto'")
        if loop_seam and not pops:
            raise ValueError("loop_seam requires pops")
        model = self.source(model_path) if model_path is not None else None
        listing = self.key_folder(key_dir, keys)
        return self.audit_job("lint", {"target": target, "pops": pops, "loop_seam": loop_seam},
                              {"lint": AUDIT_STATUSES["lint"]}, model=model, keys=listing)

    def audit_track_slots(self, characters, custom=18):
        if not isinstance(characters, list) or not 2 <= len(characters) <= MAX_CHARACTERS:
            raise ValueError(f"Give 2 to {MAX_CHARACTERS} characters")
        if type(custom) is int:
            whole("custom", custom, 0, 1024)
        elif isinstance(custom, list):
            if not custom or len(custom) > 64 or any(type(s) is not int or not 0 <= s <= 1024 for s in custom):
                raise ValueError("custom slots must be 1 to 64 slot numbers from 0 to 1024")
        elif custom != "names":
            raise ValueError("custom must be a first slot number, 'names' or a list of slot numbers")
        entries, names = [], set()
        for item in characters:
            if not isinstance(item, dict) or set(item) - {"name", "model_path", "key_dir", "keys"}:
                raise ValueError("Each character is {name, model_path, key_dir, keys (optional)}")
            name = item.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 64 or "\x00" in name:
                raise ValueError("Each character needs a name of 1 to 64 characters")
            if name.casefold() in names:
                raise ValueError(f"Character name {name!r} is given twice")
            names.add(name.casefold())
            entries.append((name, self.source(item.get("model_path")), self.key_folder(item.get("key_dir"), item.get("keys"))))
        return self.audit_job("track_slots", {"custom": custom}, {"track_slots": AUDIT_STATUSES["track_slots"]},
                              characters=entries)

    def audit_slot_ownership(self, reference_path, model_path, key_dir, keys=None, pup_path=None, model_member=None,
                             body_slots=None, body_nodes=None):
        """Check which body geometry each KEY track moves on ``model_path`` and did not move on the reference.

        ``model_path`` is a 3DO, or a GOB with ``model_member``, the complete internal 3DO path;
        the GOB may be far larger than a loose input, because only that member is copied.
        With ``pup_path`` every KEY row of every puppet mode is resolved in ``key_dir``, so the
        whole folder is snapshotted and ``keys`` names the KEYs to check besides (clips a COG
        plays directly). Without it ``keys`` selects the KEYs to check (default: the folder).
        """
        reference = self.source(reference_path)
        packed = isinstance(model_path, str) and model_path.lower().endswith(".gob")
        if packed:
            if (not isinstance(model_member, str) or not model_member or len(model_member) > MAX_MEMBER_NAME
                    or "\x00" in model_member or ":" in model_member or not model_member.lower().endswith(".3do")
                    or any(part in ("", ".", "..") for part in model_member.replace("\\", "/").split("/"))):
                raise ValueError("A .gob model needs model_member, the complete internal 3DO path, such as 3do/ky.3do")
        elif model_member is not None:
            raise ValueError("model_member names a 3DO inside a .gob; model_path is not a .gob")
        model = self.archive(model_path, model_member) if packed else self.source(model_path)
        puppet = self.source(pup_path, ".pup") if pup_path is not None else None
        slots = []
        if body_slots is not None:
            if (not isinstance(body_slots, list) or not body_slots or len(body_slots) > MAX_BODY_ENTRIES
                    or any(type(slot) is not int or not 0 <= slot <= 1024 for slot in body_slots)
                    or len(set(body_slots)) != len(body_slots)):
                raise ValueError(f"body_slots must list 1 to {MAX_BODY_ENTRIES} different slot numbers from 0 to 1024")
            slots = sorted(body_slots)
        nodes = []
        if body_nodes is not None:
            if (not isinstance(body_nodes, list) or not body_nodes or len(body_nodes) > MAX_BODY_ENTRIES
                    or any(not isinstance(name, str) or not name.strip() or len(name) > 64 or "\x00" in name
                           for name in body_nodes)
                    or len({name.casefold() for name in body_nodes}) != len(body_nodes)):
                raise ValueError(f"body_nodes must list 1 to {MAX_BODY_ENTRIES} different node names")
            nodes = list(body_nodes)
        if puppet is None:
            listing = self.key_folder(key_dir, keys)
            direct = None
        else:
            listing = self.key_folder(key_dir)
            present = {name.casefold(): name for name, _, _ in listing["files"]}
            direct = []
            for name in file_names("keys", keys) or []:
                if name.casefold() not in present:
                    raise ValueError(f"KEY folder has no regular file named {name!r}")
                direct.append(present[name.casefold()])
        parameters = {"model_member": model_member if packed else None, "direct_keys": direct, "body_slots": slots,
                      "body_nodes": nodes}
        return self.audit_job("slot_ownership", parameters, {"slot_ownership": AUDIT_STATUSES["slot_ownership"]},
                              model=model, keys=listing, reference_model=reference, puppet=puppet,
                              model_member=model_member if packed else None)

    def reseat_keys(self, model_path, key_dir, keys=None, stand_key=None, stand_frame=0.0, rest_seats=False,
                    waist_tuck=0.0025, waist_lift=0.0, check=True):
        """Reseat KEY snapshots in a new job; the worker writes the changed ones into its ``reseated`` folder.

        The seats come from a stand KEY or, when asked for explicitly, from the model's rest
        positions, as ``reseatKeyFiles`` requires.
        """
        stand_frame = number("stand_frame", stand_frame, 0, 1e6)
        waist_tuck = number("waist_tuck", waist_tuck, 0, 0.01)
        waist_lift = number("waist_lift", waist_lift, 0, 0.01)
        flag("rest_seats", rest_seats)
        flag("check", check)
        if stand_key is None:
            if not rest_seats:
                raise ValueError("Give stand_key, the KEY whose positions are the seats (usually the stand KEY "
                                 "kystand1.key at frame 0), or rest_seats=true for the model's rest positions")
            if stand_frame != 0:
                raise ValueError("stand_frame needs stand_key")
            stand, seats = None, None
        else:
            if rest_seats:
                raise ValueError("Give stand_key or rest_seats=true, not both")
            stand = self.source(stand_key, ".key")
            seats = {"name": stand.name, "frame": stand_frame}
        model = self.source(model_path)
        listing = self.key_folder(key_dir, keys)
        parameters = {"stand": seats, "waist_tuck": waist_tuck, "waist_lift": waist_lift, "check": check}
        return self.audit_job("reseat", parameters, {"reseat": AUDIT_STATUSES["reseat"]}, model=model, keys=listing,
                              reference=stand, outputs="reseated")

    def audit_hierarchy_links(self, path):
        return self.audit_job("hierarchy_links", {}, {"hierarchy_links": AUDIT_STATUSES["hierarchy_links"]},
                              model=self.source(path))

    def close_seams(self, model_path, key_dir=None, keys=None, pup_path=None, height=0.12, rows=1, min_edges=3,
                    geoset=0, target="JKDF2"):
        """Close the seams between a model's rigid pieces in a new job; the worker writes the 3DO into ``closed``.

        The KEYs decide which seams are joints. With ``pup_path`` the whole of ``key_dir`` is
        snapshotted and the worker reads only the KEYs the puppet lists; without it ``keys``
        selects the KEYs (default: the folder). With no ``key_dir`` every seam counts as a joint.
        The written file carries the input's file name, so it can replace it after review.
        """
        choice("target", target, ("JKDF2", "MOTS"))
        height = number("height", height, 0.01, 2)
        whole("rows", rows, 1, 4)
        whole("min_edges", min_edges, 1, 64)
        whole("geoset", geoset, 0, 63)
        model = self.source(model_path)
        puppet = self.source(pup_path, ".pup") if pup_path is not None else None
        if key_dir is None:
            if keys is not None or puppet is not None:
                raise ValueError("keys and pup_path choose among the KEYs of key_dir; give key_dir")
            listing = None
        elif puppet is not None:
            if keys is not None:
                raise ValueError("Give keys or pup_path, not both: pup_path reads the KEYs the puppet lists")
            listing = self.key_folder(key_dir)
        else:
            listing = self.key_folder(key_dir, keys)
        parameters = {"output_name": model.name, "height": height, "rows": rows, "min_edges": min_edges,
                      "geoset": geoset, "target": target,
                      "comment": f"Seam closures of {model.name} by sith.model.seamClosures (MCP close_seams)."}
        return self.audit_job("seam_closures", parameters, {"seam_closures": AUDIT_STATUSES["seam_closures"]},
                              model=model, keys=listing, puppet=puppet, outputs="closed")

    def audit_mats(self, mat_paths=None, mat_dir=None, model_path=None, model_member=None, cmp_path=None,
                   sky_mats=None, check_stone_saturation=True):
        """Audit loose MAT files, a MAT directory, or every MAT referenced by a loose/packed 3DO."""
        flag("check_stone_saturation", check_stone_saturation)
        sky = file_names("sky_mats", sky_mats, extension=".mat", label="MAT") or []
        if mat_paths is None and mat_dir is None and model_path is None:
            raise ValueError("Give mat_paths, mat_dir, or model_path")
        if model_path is not None and mat_paths is not None:
            raise ValueError("Give either model_path or loose mat_paths, not both")
        cmp_file = self.source(cmp_path, ".cmp") if cmp_path is not None else None
        checked_mats = None
        if mat_paths is not None:
            if not isinstance(mat_paths, list) or not mat_paths or len(mat_paths) > MAX_KEY_FILES:
                raise ValueError(f"mat_paths must list 1 to {MAX_KEY_FILES} allowlisted .mat paths")
            checked_mats = [self.source(p, ".mat") for p in mat_paths]
        model, model_gob = None, None
        packed = isinstance(model_path, str) and model_path.lower().endswith(".gob")
        if model_path is not None:
            if packed:
                if (not isinstance(model_member, str) or not model_member or len(model_member) > MAX_MEMBER_NAME
                        or "\x00" in model_member or ":" in model_member or not model_member.lower().endswith(".3do")
                        or any(part in ("", ".", "..") for part in model_member.replace("\\", "/").split("/"))):
                    raise ValueError("A .gob model needs model_member, the complete internal 3DO path")
                model_gob = self.archive(model_path, model_member)
                model = model_gob
            else:
                if model_member is not None:
                    raise ValueError("model_member names a 3DO inside a .gob; model_path is not a .gob")
                model = self.source(model_path, ".3do")
        elif model_member is not None:
            raise ValueError("model_member requires model_path")

        mat_listing = None
        if mat_dir is not None:
            mat_listing = self.mat_folder(mat_dir, allow_empty=model is not None)
        elif model is not None and not packed:
            # For a loose 3DO with no explicit mat_dir, snapshot sibling mat/ (or model's folder) if allowlisted.
            for candidate in (model.parent / "mat", model.parent):
                if candidate.is_dir() and any(candidate.is_relative_to(root) for root in self.read_roots):
                    try:
                        listing = self.mat_folder(str(candidate), allow_empty=True)
                    except ValueError:
                        continue
                    if listing["files"]:
                        mat_listing = listing
                        break

        parameters = {
            "model_member": model_member if packed else None,
            "sky_mats": sky,
            "check_stone_saturation": check_stone_saturation,
        }
        return self.audit_job(
            "materials", parameters, {"materials": AUDIT_STATUSES["materials"]},
            model=model, model_member=model_member if packed else None,
            mats=mat_listing, mat_files=checked_mats, cmp_file=cmp_file, model_gob=model_gob,
        )

    def audit_uv_coverage(self, model_path, mat_dir, logical_size=0, mip_levels=None, swatch_materials=None):
        levels = [0] if mip_levels is None else mip_levels
        if not isinstance(levels, list) or not 1 <= len(levels) <= 8:
            raise ValueError("Choose 1 to 8 mip levels")
        levels = [whole("mip level", v, 0, 30) for v in levels]
        if len(set(levels)) != len(levels):
            raise ValueError("Duplicate mip levels")
        swatches = [] if swatch_materials is None else swatch_materials
        if swatches:
            swatches = file_names("swatch_materials", swatches, extension=".mat", label="MAT")
        elif not isinstance(swatches, list):
            raise ValueError("swatch_materials must be a list")
        params = {"logical_size": whole("logical_size", logical_size, 0, 65536),
                  "mip_levels": levels, "swatch_materials": swatches}
        return self.audit_job("uv_coverage", params, {"uv_coverage": AUDIT_STATUSES["uv_coverage"]},
                              model=self.source(model_path), mats=self.mat_folder(mat_dir))

    @staticmethod
    def texture_camera(size, yaw, center, span):
        if center is not None:
            if not isinstance(center, list) or len(center) != 3:
                raise ValueError("center must contain X, Y, Z")
            center = [number("center", c, -1e5, 1e5) for c in center]
        return {"size": whole("size", size, 32, 2048), "yaw": number("yaw", yaw, -360, 360),
                "center": center, "span": None if span is None else number("span", span, 1.e-6, 1.e5)}

    def render_material_preview(self, model_path, mat_dir, cmp_path=None, logical_size=0,
                                size=768, yaw=0., center=None, span=None, mip=0, key_path=None, frame=0.):
        params = {"logical_size": whole("logical_size", logical_size, 0, 65536),
                  "camera": self.texture_camera(size, yaw, center, span),
                  "mip": whole("mip", mip, 0, 30), "frame": number("frame", frame, 0, 1.e6)}
        if frame and key_path is None:
            raise ValueError("A nonzero frame requires key_path")
        return self.audit_job("material_preview", params, {"material_preview": {"rendered"}},
                              model=self.source(model_path), mats=self.mat_folder(mat_dir),
                              cmp_file=self.source(cmp_path, ".cmp") if cmp_path is not None else None,
                              reference=self.source(key_path, ".key") if key_path is not None else None,
                              outputs="textures")

    def bake_rgb565(self, png_path, max_mips=4, dither_seed=None, projection=None):
        params = {"max_mips": whole("max_mips", max_mips, 1, 4),
                  "dither_seed": None if dither_seed is None else whole("dither_seed", dither_seed, 0, 2147483647)}
        model = mats = palette = None
        if projection is not None:
            required = {"model_path", "mat_dir", "material", "anchors", "size", "span", "center"}
            optional = {"cmp_path", "yaw", "strength", "logical_size"}
            if (not isinstance(projection, dict) or not required <= projection.keys()
                    or projection.keys() - required - optional):
                raise ValueError("Projection requires " + ", ".join(sorted(required)) +
                                 ". Optional fields include " + ", ".join(sorted(optional)))
            p = projection
            if p["center"] is None or p["span"] is None:
                raise ValueError("Copy center and span from the matching material preview")
            anchors = p["anchors"]
            if (not isinstance(anchors, list) or not 2 <= len(anchors) <= 64
                    or not all(isinstance(row, list) and len(row) == 4 for row in anchors)):
                raise ValueError("Give 2 to 64 landmarks [model_x, model_y, image_x, image_y]")
            params.update(material=file_names("material", [p["material"]], extension=".mat", label="MAT")[0],
                          anchors=[[number("coordinate", c, 0., 4096.) for c in row] for row in anchors],
                          logical_size=whole("logical_size", p.get("logical_size", 0), 0, 65536),
                          strength=number("strength", p.get("strength", 1.), 0.0001, 1.),
                          camera=self.texture_camera(p["size"], p.get("yaw", 0.), p["center"], p["span"]))
            model, mats = self.source(p["model_path"]), self.mat_folder(p["mat_dir"])
            if p.get("cmp_path") is not None:
                palette = self.source(p["cmp_path"], ".cmp")
        return self.audit_job("rgb565", params, {"rgb565": {"baked"}}, png_file=self.source(png_path, ".png"),
                              model=model, mats=mats, cmp_file=palette, outputs="textures")

    def audit_editions(self, gob_8bit_path, gob_16bit_path, cmp_path=None):
        """Audit paired 8-bit and 16-bit GOB editions (up to 1 GiB each) for parity and retail MAT rules."""
        gob8 = self.gob_archive(gob_8bit_path)
        gob16 = self.gob_archive(gob_16bit_path)
        cmp_file = self.source(cmp_path, ".cmp") if cmp_path is not None else None
        return self.audit_job(
            "editions", {}, {"editions": AUDIT_STATUSES["editions"]},
            cmp_file=cmp_file, gob_8bit=gob8, gob_16bit=gob16,
        )


def create_server(service):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    server = MCPServer("blender-sith", version=VERSION, instructions="Operate only on explicitly authorized inputs. Outputs are new jobs. Inspect status, receipts and limitations before claiming success. An audit's status passed means the audit ran; its verdict is in audit.<section>.status, character jobs report their verdict in character.status, and a count is a lead to look at, not a verdict.")

    def invoke(fn, *args):
        try:
            return fn(*args)
        except (ValueError, OSError, RuntimeError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool()
    def server_info() -> dict[str, Any]:
        """Return configured scope and limits; does not launch Blender."""
        return service.info()

    @server.tool()
    def inspect_motion_routes(path: str, member: str | None = None) -> dict[str, Any]:
        """List static thing KEY, first-person KEY and puppet-mode call sites in one named COG. Accepts a loose file or one exact GOB/GOO member. Runtime choices and visual results require separate evidence."""
        return invoke(service.motion_routes, path, member)

    @server.tool()
    def inspect_3do(path: str) -> dict[str, Any]:
        """Parse one allowlisted .3do in isolated Blender and return bounded geometry counts, materials and hierarchy counts. No referenced files are read."""
        return invoke(service.model_job, path, False)

    @server.tool()
    def audit_model_key(model_path: str, key_path: str, key_target: str = "JKDF2") -> dict[str, Any]:
        """Audit native 3DO hierarchy indices against one KEY's tracks and JKDF2 or MOTS KEY export limits. Inspect model.binding for findings. Reads two named files and creates a receipt."""
        return invoke(service.model_job, model_path, False, key_path, key_target)

    @server.tool()
    def convert_3do_to_blend(path: str) -> dict[str, Any]:
        """Convert one authorized .3do to a NEW geometry-only .blend job artifact. No textures/palette are loaded; only geoset zero is imported. Never overwrite inputs."""
        return invoke(service.model_job, path, True)

    @server.tool()
    def run_regression() -> dict[str, Any]:
        """Run the bundled synthetic 3DO/KEY/MAT regressions using the configured Blender runtime. Creates logs and machine-readable receipts."""
        return invoke(service.regression)

    @server.tool()
    def build_extension() -> dict[str, Any]:
        """Build the configured source checkout's sith extension reproducibly with SHA-256 receipt. A configured Blender CLI also runs its built-in extension validator; Python+bpy explicitly reports validation not_run. Does not publish or install."""
        return invoke(service.package)

    @server.tool()
    def audit_budget(path: str, target: str = "JKDF2") -> dict[str, Any]:
        """Count one allowlisted .3do against the retail JKDF2/MOTS limits (512 vertices, 768 texture vertices and 512 faces per mesh, 24 corners per face, 4 geosets, 64 nodes). target JKDF2 or MOTS gives a verdict; IJIM or GRIM gives counts only. Counts the file as stored. Read audit.budget.status and audit.budget.warnings."""
        return invoke(service.audit_budget, path, target)

    @server.tool()
    def audit_motion(model_path: str, keys: list[str], settings: dict[str, Any],
                     key_dir: str | None = None, attachments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Read-only native character motion measurements. Set settings.operation to body (frames, layers, baseline,
        directed pairs, feet) or whirl (outgoing/incoming selected KEY filenames and outgoingFrames/incomingFrames).
        Reference keys by their file names in one allowlisted key_dir, or use [] for a rest pose. Optional attachments
        have name, joint and allowlisted model_path. Read audit.motion.status and findings. Per-project limits and
        examples are in docs/audits/motion.md. This tool never writes candidate KEYs."""
        return invoke(service.audit_motion, model_path, key_dir, keys, settings, attachments)

    @server.tool()
    def audit_segmentation(model_path: str, reference_key: str | None = None, reference_frame: float = 0.0,
                           zero_rotations: bool | None = None, key_dir: str | None = None, keys: list[str] | None = None,
                           step: float = 2.0, geoset: int = 0, detail: str = "review",
                           to_end: bool = False) -> dict[str, Any]:
        """Cut lint: find surface a cut left in the wrong rigid piece (ghosts) of one .3do. The reference must be the pose the pieces were cut in: the rest pose by default, or reference_key (an allowlisted .key) at reference_frame. For Red's Kyle-skeleton characters pass the stand KEY they were cut against with zero_rotations=true (stock kystand1 for Darth Lilitari; Biddy's own kystand1); reference_diagnostic reports how many joint frames differ from rest and flags a KEY that drives no model nodes. key_dir (optional, with keys as a subset) adds test poses every step frames for separation; to_end=true also samples each KEY's last interval, up to FRAMES. Read audit.segmentation.status (clean, review, suspect) and findings; a finding is a lead, not a verdict."""
        return invoke(service.audit_segmentation, model_path, reference_key, reference_frame, zero_rotations,
                      key_dir, keys, step, geoset, detail, to_end)

    @server.tool()
    def audit_articulation(model_path: str, key_dir: str, keys: list[str] | None = None, step: float = 2.0,
                           reference_key: str | None = None, reference_frame: float = 0.0,
                           zero_rotations: bool | None = None, joints: str = "derived", scale: float = 1.0,
                           seat_offsets: bool = True, geoset: int = 0, to_end: bool = False) -> dict[str, Any]:
        """Joint-gap sweep: daylight through each joint in every sampled pose of the KEYs in key_dir (regular .key files; keys selects a subset by file name), plus each KEY's seat offsets. Counts depend on the reference pose, and reference_diagnostic compares it with rest: the rest pose by default, or reference_key at reference_frame with an explicit zero_rotations. For Red's Kyle-skeleton characters pass the stand KEY they were cut against with zero_rotations=true (stock kystand1 for Darth Lilitari; Biddy's own kystand1). joints 'kyle' uses Kyle's 15 joints; scale multiplies the anchor lengths for characters of another size. Samples stop at FRAMES - 1; to_end=true also samples the last interval, up to FRAMES itself, the pose a KEY that holds at its end stops on (joint gaps and seat offsets). Slow: about 80 s for 91 KEYs on a 14,600-face model at step 2, after the model loads; the job stops at the configured timeout with status timeout and its progress. Use keys or a larger step for a quicker run. A count is a lead, not a verdict."""
        return invoke(service.audit_articulation, model_path, key_dir, keys, step, reference_key, reference_frame,
                      zero_rotations, joints, scale, seat_offsets, geoset, to_end)

    @server.tool()
    def audit_ground(model_path: str, key_dir: str, keys: list[str] | None = None, step: float = 1.0,
                     floor: str | float = "engine", move_size: float = STOCK_MOVE_SIZE, thing_height: float = 0.0,
                     crouch_keys: list[str] | None = None, contacts: list[str | int] | None = None,
                     travel: dict[str, list[float]] | None = None, geoset: int = 0,
                     to_end: bool = False) -> dict[str, Any]:
        """Floor contact (below_floor, floating) and contact slip of one .3do over each KEY in key_dir played alone every step frames. floor 'engine' is where physics holds the thing: move_size and thing_height are the player template's movesize and height (stock walkplayer: 0.065 and 0), and crouch_keys play on the crouch floor. floor 'rest' is the rest pose's lowest point; a number is a height. contacts (node names or indices, such as the feet) adds slip; travel maps movement-controlled KEY names to their (x, y) direction, for example kywalkf.key [0, 1]. Samples stop at FRAMES - 1; to_end=true also samples the last interval, up to FRAMES itself. Jumps, falls, deaths and swims float or sink by design."""
        return invoke(service.audit_ground, model_path, key_dir, keys, step, floor, move_size, thing_height,
                      crouch_keys, contacts, travel, geoset, to_end)

    @server.tool()
    def lint_keys(key_dir: str, keys: list[str] | None = None, model_path: str | None = None, target: str = "JKDF2",
                  pops: bool = True, loop_seam: bool | str = False) -> dict[str, Any]:
        """Lint the KEYs in key_dir for JKDF2 or MOTS: header and track table as the engine loads them (tracks past JOINTS, out-of-order and late entries, repeated tracks) and, with pops, Euler flips, wide steps, form switches and speed spikes between entries. loop_seam (true, false, or 'auto') also checks looping wrap-seam discontinuities from FRAMES back to 0. KEYs load the way the engine reads them, keeping tracks the strict loader refuses. model_path adds the binding audit, joints the KEY cannot drive and position jumps. Read audit.lint.status, totals and keys_flagged."""
        return invoke(service.lint_keys, key_dir, keys, model_path, target, pops, loop_seam)

    @server.tool()
    def audit_track_slots(characters: list[dict[str, Any]], custom: int | str | list[int] = 18) -> dict[str, Any]:
        """Check whether several characters' KEYs can share one pack. characters lists 2 to 8 entries {name, model_path, key_dir, keys (optional subset)}. For every KEY file name two characters both ship, custom slots (default: 18 and up, past Kyle's skeleton; 'names' for slots the models name differently; or a list of slots) that both drive differently are slot_collision, and a slot one drives where the other's model has a visible node its own KEY leaves alone is slot_intrusion."""
        return invoke(service.audit_track_slots, characters, custom)

    @server.tool()
    def audit_slot_ownership(reference_path: str, model_path: str, key_dir: str, keys: list[str] | None = None,
                             pup_path: str | None = None, model_member: str | None = None,
                             body_slots: list[int] | None = None,
                             body_nodes: list[str] | None = None) -> dict[str, Any]:
        """Slot ownership: find KEY tracks that move body geometry on model_path which the same numbered track did not move on reference_path, the .3do the KEYs were authored against (stock ky.3do for Kyle's KEYs). KEY tracks bind by slot number, so a model that puts a body joint under another slot hands that body part to someone else's animation. model_path is an allowlisted .3do, or a .gob (up to 1 GiB) with model_member, the complete internal 3DO path (3do/ky.3do); only that member is copied into the job, and inputs.model records the member's and the archive's SHA-256. With pup_path (the role's gameplay .pup) every KEY row of every mode is resolved in key_dir, and keys names KEYs to check as well, such as clips a COG plays directly; without it keys selects the KEYs to check (default: every .key file in key_dir). key_dir must be the folder the game loads those KEYs from after package precedence. body_slots and body_nodes (unique names, without case) declare target body joints on nonstandard slots. Read audit.slot_ownership.status: conflict means a track moves foreign body geometry (foreign_body_motion), review means a mesh-bearing extra branch moves with no known body joint (review_attachment), clear means neither. A track that only holds its node at the model's own bind frame is not reported."""
        return invoke(service.audit_slot_ownership, reference_path, model_path, key_dir, keys, pup_path, model_member,
                      body_slots, body_nodes)

    @server.tool()
    def reseat_keys(model_path: str, key_dir: str, keys: list[str] | None = None, stand_key: str | None = None,
                    stand_frame: float = 0.0, rest_seats: bool = False, waist_tuck: float = 0.0025,
                    waist_lift: float = 0.0, check: bool = True) -> dict[str, Any]:
        """Reseat the KEYs in key_dir (regular .key files; keys selects a subset) for one .3do: the hip piece and the seated joints (shoulders, forearms, hands, neck, head) go back on the seats that stock KEYs push them off. No rotation changes, and the torso and legs stay where the KEY put them. Seats come from stand_key (an allowlisted .key, usually the stand KEY kystand1.key) at stand_frame, or with rest_seats=true from the model's rest positions, only when its rest pose matches the stand KEY. waist_tuck (JK units) is the most of a leftover thigh push that goes to the waist as an overlap; waist_lift (default 0; Lilivane R3 used 0.0015) lets the hip follow the torso up where a waist gap is left and opens the hip joints as much. Reseated copies are written only for KEYs that change, only inside the job directory (job/reseated); inputs are never changed. outputs lists each written file with the size and SHA-256 the server checked. Install only the written files, after review. Reseating stock KEYs changes them for every model in that install. check poses each written KEY against its source; audit.reseat.status fail means a written KEY failed and must not be installed. The check does not show that joints close: run audit_articulation before and after on the same KEYs and step. Kyle's hip layout only (k_hip, k_torso, k_lthigh, k_rthigh and the seated joints, each named once); run it before adding custom tracks that move the hip's frames."""
        return invoke(service.reseat_keys, model_path, key_dir, keys, stand_key, stand_frame, rest_seats,
                      waist_tuck, waist_lift, check)

    @server.tool()
    def audit_mats(mat_paths: list[str] | None = None, mat_dir: str | None = None, model_path: str | None = None,
                   model_member: str | None = None, cmp_path: str | None = None,
                   sky_mats: list[str] | None = None, check_stone_saturation: bool = True) -> dict[str, Any]:
        """Audit loose MATs, a MAT folder, or every MAT referenced by a loose or GOB-packed 3DO for retail JK/MotS defects: >4 mip levels (retail 16-bit crash), >256x256 dimensions, sky MAT mips > 1 (for sky_mats), palette index 0 leakage on opaque 8-bit MATs across all mips, CMP fullbright leakage, RGB565 pink-tinted neutral greys, per-mip saturation outliers on muted stone, and 8-bit CMP light-table hue collapse at 0.5/0.6 light. Read audit.materials.status (clear, review, incompatible) and findings."""
        return invoke(service.audit_mats, mat_paths, mat_dir, model_path, model_member, cmp_path,
                      sky_mats, check_stone_saturation)

    @server.tool()
    def audit_editions(gob_8bit_path: str, gob_16bit_path: str, cmp_path: str | None = None) -> dict[str, Any]:
        """Audit paired 8-bit and 16-bit GOB editions (up to 1 GiB each): verifies identical entry sets, byte-identical non-MAT files (JKL, 3DO, KEY, PUP, DAT, CMP, etc.), 8-bit MATs in the 8-bit GOB, 16-bit opaque MATs in the 16-bit GOB, shared byte-identical 8-bit color-keyed MATs, and retail <=4-mip / <=256x256 / neutral-grey rules. Read audit.editions.status (clear, review, incompatible) and findings."""
        return invoke(service.audit_editions, gob_8bit_path, gob_16bit_path, cmp_path)

    @server.tool()
    def audit_hierarchy_links(path: str) -> dict[str, Any]:
        """Hierarchy links of one allowlisted .3do: each node's first-child, next-sibling and child-count columns against its parent column. The engine walks a model by the child and sibling links and trusts the count; tools read the parent column; a file whose columns disagree draws or animates differently from what its tools show. Read audit.hierarchy_links.status (consistent, inconsistent), nodes, roots, issue_counts and findings; each finding names its node and kind (parent_out_of_range, parent_cycle, root_count, root_index, child_count, child_out_of_range, sibling_out_of_range, unexpected_child, unexpected_sibling, sibling_cycle, foreign_child, missing_child, unreachable). On strict JK 2.1 loads, audit.hierarchy_links.reserved_slot identifies the isolated meshless $$$dummy hip by index when present. The roots list still includes that row. Check status and findings for broken links. Run it after a split into companion models, a hierarchy transplant or any edit of the node table. Counts the file as stored and writes nothing."""
        return invoke(service.audit_hierarchy_links, path)

    @server.tool()
    def close_seams(model_path: str, key_dir: str | None = None, keys: list[str] | None = None,
                    pup_path: str | None = None, height: float = 0.12, rows: int = 1, min_edges: int = 3,
                    geoset: int = 0, target: str = "JKDF2") -> dict[str, Any]:
        """Seam closures: give the open rims of one .3do's rigid pieces a closing surface where two pieces meet at a joint, so a far bend shows surface and not the room through the open ends. Seams are edges two pieces share in the rest pose (min_edges or more). The KEYs decide which seams are joints: pieces that never move against each other in the KEYs read are left alone. Give key_dir with pup_path (the model's gameplay .pup): only the KEYs the puppet lists are read, audit.seam_closures.puppet_keys_not_found names any missing, and the job stops if none of them is in key_dir. A KEY made for another skeleton has tracks at node numbers that mean something else on this model, so do not give a whole stock folder without the puppet. Without pup_path, keys selects the KEYs (default: every .key in key_dir); with no key_dir every seam is closed. Each closure is tried at several depths and kept only where the rest pose stays as it was (rays, then pixels in 12 views); a closure that would take its mesh past the target's limits (JKDF2 or MOTS: 512 vertices, 768 texture vertices, 512 faces) goes to a piece that rides with it, or is left open with the reason. The closed model is written only inside the job directory (job/closed), under the input's file name; inputs are never changed, and nothing is written when the status is unchanged. outputs lists the written file with the size and SHA-256 the server checked; audit.seam_closures.read_back gives its counts and budget status after reading it back. Read audit.seam_closures.status (closed, partly_closed, unchanged), closures (those left open first, with left_open) and left_open_counts. It adds no node and changes no KEY, texture or existing face. It does not show that a joint looks closed: compare audit_articulation or renders before and after, and check the model in the game. The tool checks authored entries and interval midpoints on individual KEYs. An empty puppet is rejected. If puppet_keys_complete is false, review the missing clips before applying the result."""
        return invoke(service.close_seams, model_path, key_dir, keys, pup_path, height, rows, min_edges, geoset, target)

    @server.tool()
    def audit_uv_coverage(model_path: str, mat_dir: str, logical_size: int = 0,
                          mip_levels: list[int] | None = None,
                          swatch_materials: list[str] | None = None) -> dict[str, Any]:
        """Check native 3DO texel-centre coverage on explicit MATs. 2.1 defaults to physical units,
        use logical_size=256 for capped HD pages. Levels are zero-based. Declare intentional
        point swatches by MAT basename. Read audit.uv_coverage.status and report.json for face IDs."""
        return invoke(service.audit_uv_coverage, model_path, mat_dir, logical_size, mip_levels, swatch_materials)

    @server.tool()
    def render_material_preview(model_path: str, mat_dir: str, cmp_path: str | None = None,
                                logical_size: int = 0, size: int = 768, yaw: float = 0.,
                                center: list[float] | None = None, span: float | None = None,
                                mip: int = 0, key_path: str | None = None, frame: float = 0.) -> dict[str, Any]:
        """Render albedo and joint-ID PNGs from a native 3DO and an explicit MAT folder. Supply CMP
        for indexed pages. Front +Y, yaw in degrees, center XYZ and square span in model units.
        Reuse the reported camera for matched views. Optional KEY frame. Diagnostic, no game lighting."""
        return invoke(service.render_material_preview, model_path, mat_dir, cmp_path, logical_size,
                      size, yaw, center, span, mip, key_path, frame)

    @server.tool()
    def bake_rgb565(png_path: str, max_mips: int = 4, dither_seed: int | None = None,
                    projection: dict[str, Any] | None = None) -> dict[str, Any]:
        """Bake an opaque PNG to a new RGB565 MAT, optionally with seeded dithering. For portrait
        projection use a masked RGBA PNG and projection={model_path, mat_dir, material, size, center,
        span, anchors: [[preview_x,preview_y,image_x,image_y], ...], optional yaw, logical_size,
        cmp_path, strength}. Reuse a rest preview's camera. Pixel origin top left. Hidden, shared and
        unmasked texels retain base colour before quantization. Verify the output in the target engine."""
        return invoke(service.bake_rgb565, png_path, max_mips, dither_seed, projection)

    if service.character_roots:
        characters.register(server, service, invoke)
    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Explicit local JSON configuration")
    args = parser.parse_args()
    try:
        config = bounded_json(checked_path(str(args.config)))
        service = Service(config)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    create_server(service).run(transport="stdio")


if __name__ == "__main__":
    main()
