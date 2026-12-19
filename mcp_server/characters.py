# SPDX-License-Identifier: GPL-3.0-or-later
"""Host-side validation and receipts for the optional, fixed character jobs. No bpy here."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

TOOLS = ("inspect_rig", "audit_fbx_roundtrip", "audit_deformation", "render_comparison",
         "render_motion_test", "audit_intersections", "inspect_expression")
OUTPUTS = {"render_comparison": ("before.png", "after.png"),
           "render_motion_test": ("motion.mp4", "preview.png"),
           "audit_fbx_roundtrip": ("roundtrip.fbx",)}
SCHEMA = "blender-sith-character-v1"
REGIONS = {"left_eye", "right_eye", "upper_lid_left", "lower_lid_left", "upper_lid_right",
           "lower_lid_right", "allowed"}
CAMERA = {"width", "height", "samples", "yaw", "span", "center"}
MOTION = {"mesh", "frames", "sweep", "motion_path"}
PERMITTED = {
    "inspect_rig": set(), "audit_fbx_roundtrip": {"tolerance_mm"},
    "audit_deformation": MOTION | {"stretch_limit"},
    "audit_intersections": MOTION | {"pairs"},
    "inspect_expression": {"mesh", "sweep", "regions", "tolerance_mm"},
    "render_comparison": CAMERA | {"frame", "before", "after", "motion_path"},
    "render_motion_test": CAMERA | MOTION | {"fps"},
}


def _name(s):
    if not isinstance(s, str) or not s.strip() or len(s) > 255 or any(ord(c) < 32 for c in s):
        raise ValueError("Expected a nonempty Blender name of at most 255 characters")
    return s


def _num(x, low, high, arg, integer=False):
    if (type(x) not in ((int,) if integer else (int, float)) or not low <= x <= high
            or not math.isfinite(x)):
        raise ValueError(f"{arg} must be {'an integer' if integer else 'a number'} in [{low}, {high}]")
    return x


def _controls(obj):
    if not isinstance(obj, dict) or len(obj) > 16:
        raise ValueError("Use a map of at most 16 relative shape key names to strengths")
    return {_name(key): _num(value, 0, 1, "strength") for key, value in obj.items()}


def options(kind, given):
    if kind not in PERMITTED or not isinstance(given, dict) or set(given) - PERMITTED[kind]:
        raise ValueError(f"Unknown or unsupported settings for {kind}")
    opts = {}
    for key, default, low, high in (("stretch_limit", 2., 1., 100.), ("tolerance_mm", .05, 0., 100.)):
        if key in PERMITTED[kind]:
            opts[key] = _num(given.get(key, default), low, high, key)
    if "mesh" in given:
        opts["mesh"] = _name(given["mesh"])
    if kind == "audit_intersections":
        pairs = given.get("pairs")
        if not isinstance(pairs, list) or not 1 <= len(pairs) <= 8:
            raise ValueError("Give 1 to 8 explicit mesh pairs")
        seen = set()
        for pair in pairs:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Expected [mesh A, mesh B]")
            identity = frozenset(_name(n) for n in pair)
            if len(identity) != 2 or identity in seen:
                raise ValueError("Self or duplicate mesh pair")
            seen.add(identity)
        opts["pairs"] = pairs
    if kind == "inspect_expression":
        groups = given.get("regions", {})
        if not isinstance(groups, dict) or set(groups) - REGIONS:
            raise ValueError("Invalid landmark region")
        opts["regions"] = {k: _name(v) for k, v in groups.items()}
        for left, right in (("left_eye", "right_eye"), ("upper_lid_left", "lower_lid_left"),
                            ("upper_lid_right", "lower_lid_right")):
            if (left in groups) != (right in groups) or (left in groups and groups[left] == groups[right]):
                raise ValueError(f"Give distinct vertex groups for {left} and {right} together")
    if "frames" in given:
        seq = given["frames"]
        if not isinstance(seq, list) or not 1 <= len(seq) <= 240:
            raise ValueError("frames requires 1 to 240 frame numbers")
        opts["frames"] = [_num(f, -100000, 100000, "frame", True) for f in seq]
        if seq != sorted(set(seq)):
            raise ValueError("Frames must be strictly increasing")
    if "sweep" in given:
        seq = given["sweep"]
        if not isinstance(seq, list) or not 1 <= len(seq) <= 240:
            raise ValueError("sweep requires 1 to 240 control maps")
        opts["sweep"] = [_controls(v) for v in seq]
        if len({name for row in opts["sweep"] for name in row}) > 16:
            raise ValueError("Limit a sweep to 16 distinct controls")
        if not any(opts["sweep"]):
            raise ValueError("A sweep must name at least one control")
        if "frames" in opts and len(opts["frames"]) != len(seq):
            raise ValueError("Specify one control map per requested frame")
    if "mesh" in given and "sweep" not in given:
        raise ValueError("mesh selects a control owner and requires sweep")
    if kind in {"audit_deformation", "inspect_expression"} and not {"frames", "sweep"} & opts.keys():
        raise ValueError("Supply a shape-key sweep or explicit animation frames")
    if kind == "render_comparison":
        for k in ("before", "after"):
            opts[k] = _controls(given.get(k, {}))
        if "frame" in given:
            opts["frames"] = [_num(given["frame"], -100000, 100000, "frame", True)]
    if "motion_path" in given and "frames" not in opts:
        raise ValueError("External motion requires explicit frame selection")
    if kind.startswith("render_"):
        for k, default, high in (("width", 640, 1920), ("height", 480, 1920)):
            opts[k] = _num(given.get(k, default), 64, high, k, True)
            if opts[k] % 2:
                raise ValueError("Use even pixel dimensions")
        opts["samples"] = _num(given.get("samples", 4), 1, 64, "samples", True)
        opts["yaw"] = _num(given.get("yaw", 0), -180, 180, "yaw")
        opts["span"] = _num(given.get("span", 0), 0, 10000, "span")
        center = given.get("center", [])
        if not isinstance(center, list) or len(center) not in {0, 3}:
            raise ValueError("center requires three world coordinates or []")
        opts["center"] = [_num(x, -10000, 10000, "center") for x in center]
        count = 2
        if kind == "render_motion_test":
            opts["fps"] = _num(given.get("fps", 30), 1, 60, "fps", True)
            count = len(opts.get("frames", opts.get("sweep", [])))
            if count < 2:
                raise ValueError("Motion needs 2 to 240 samples")
        if opts["width"] * opts["height"] * opts["samples"] * count > 1_000_000_000:
            raise ValueError("Reduce the frame count, resolution or samples per pixel")
    return opts


def _source(service, value, motion=False):
    if not service.character_roots:
        raise ValueError("Character tools require explicit character_roots in the local config")
    path = service.character_path(value)
    if path.suffix.lower() not in ({".fbx"} if motion else {".fbx", ".blend"}):
        raise ValueError("Use an FBX motion or a self-contained .blend or .fbx character")
    return path


def run(service, kind, path, settings=None, other=None):
    params = {} if settings is None else settings
    opts = options(kind, params)
    sources = [_source(service, path)]
    if kind == "render_comparison":
        sources.append(_source(service, other))
    elif other is not None:
        raise ValueError("Second input is only available for comparisons")
    if "motion_path" in params:
        sources.append(_source(service, params["motion_path"], True))
    with service.job(kind) as job:
        inputs, seen = [], {}
        for i, source in enumerate(sources):
            if source not in seen:
                target = job / f"input-{i}{source.suffix.lower()}"
                digest = service.snapshot(source, target)
                seen[source] = {"file": target.name, "sha256": digest, "bytes": target.stat().st_size}
            inputs.append(seen[source])
        request = {"kind": kind, "options": {**opts, "threads": service.threads},
                   "inputs": inputs, "external_motion": "motion_path" in params,
                   "bpy_site": str(service.bpy_site) if service.bpy_site else None}
        request_file = job / "request.json"
        request_file.write_text(json.dumps(request, allow_nan=False), encoding="utf-8")
        worker = Path(__file__).with_name("character_worker.py").resolve()
        process = service.execute(service.runtime_command(worker, request_file), job)
        result = {**process, "job_id": job.name, "job_directory": str(job), "kind": kind,
                  "inputs": inputs, "outputs": []}
        try:
            if process["status"] == "completed":
                report = service.character_report(job / "report.json")
                if (report.get("schema") != SCHEMA or report.get("kind") != kind
                        or report.get("status") not in ("passed", "review")
                        or report.get("inputs") != inputs or not isinstance(report.get("measurements"), dict)
                        or report["measurements"].get("status") != report["status"]):
                    raise ValueError("Invalid character report")
                json.dumps(report, allow_nan=False)
                for source, entry in seen.items():
                    if (service.character_output(job, entry["file"]) != entry
                            or service.character_digest(source) != entry["sha256"]):
                        raise ValueError("Character source or snapshot changed during job")
                artifacts = [service.character_output(job, name) for name in OUTPUTS.get(kind, ())]
                if artifacts != report.get("outputs"):
                    raise ValueError("Character artifacts differ from the worker report")
                result.update(status="passed", character=report, outputs=artifacts)
            elif (job / "diagnostic.json").is_file():
                result["diagnostic"] = service.character_report(job / "diagnostic.json").get("detail")
        except (ValueError, OSError, TypeError) as exc:
            result.update(status="invalid_report", diagnostic=str(exc)[:512])
        (job / "receipt.json").write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
        return result


def register(server, service, invoke):
    """The optional companion is enabled only for trusted local character directories."""
    @server.tool()
    def inspect_rig(path: str) -> dict[str, Any]:
        """Inventory a trusted, self-contained .blend or .fbx rig, weights, morphs and embedded textures."""
        return invoke(run, service, "inspect_rig", path)

    @server.tool()
    def audit_fbx_roundtrip(path: str, tolerance_mm: float = 0.05) -> dict[str, Any]:
        """Reimport a new static FBX snapshot and compare the rig and morphs. Inspect character.status."""
        return invoke(run, service, "audit_fbx_roundtrip", path, {"tolerance_mm": tolerance_mm})

    @server.tool()
    def audit_deformation(path: str, settings: dict[str, Any]) -> dict[str, Any]:
        """Check stretch and changed triangle orientation over frames or a sweep of shape-key maps. Optional mesh, motion_path and stretch_limit."""
        return invoke(run, service, "audit_deformation", path, settings)

    @server.tool()
    def audit_intersections(path: str, pairs: list[list[str]], settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Check 1–8 explicit pairs of mesh names at rest or over frames or a sweep. Optional mesh and motion_path."""
        return invoke(run, service, "audit_intersections", path, {**(settings or {}), "pairs": pairs})

    @server.tool()
    def inspect_expression(path: str, sweep: list[dict[str, float]], mesh: str | None = None,
                           regions: dict[str, str] | None = None, tolerance_mm: float = .05) -> dict[str, Any]:
        """Sample relative controls at one pose. Optional landmark groups: allowed, left_eye/right_eye, upper_lid_left/lower_lid_left and right equivalents."""
        settings = {"sweep": sweep, "regions": regions or {}, "tolerance_mm": tolerance_mm}
        if mesh is not None:
            settings["mesh"] = mesh
        return invoke(run, service, "inspect_expression", path, settings)

    @server.tool()
    def render_comparison(before_path: str, after_path: str, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        """Two matched PNGs. Optional before/after control maps, frame, motion_path, width, height, yaw, span, center and samples."""
        return invoke(run, service, "render_comparison", before_path, settings, after_path)

    @server.tool()
    def render_motion_test(path: str, settings: dict[str, Any]) -> dict[str, Any]:
        """Render 2–240 frames or sweep entries to a silent H.264 clip. Optional motion_path, mesh, fps and comparison camera settings."""
        return invoke(run, service, "render_motion_test", path, settings)
