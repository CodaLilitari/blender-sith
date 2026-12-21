#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Fixed audit worker for the MCP companion. Not an arbitrary script execution endpoint.

The server writes one request that names an audit from a fixed set, the snapshot files of its job and
parameters it has already checked. The worker runs in the configured runtime (background Blender or
Python with bpy), because that runtime supplies the NumPy the add-on uses inside Blender. It loads the
configured add-on's native resource modules by path. Only the optional PNG input decoder uses Blender data, inside the isolated worker.

It writes three files beside the request:

- ``report.json``: the complete plain-data reports of the add-on's audit functions;
- ``result.json``: a bounded summary for the MCP result. Lists are cut to ``ROWS`` entries (face
  index lists to ``FACES``, the budget's geoset rows to ``GEOSETS``), worst entries first, and
  each cut list has a ``*_total`` count;
- ``progress.json``: the stage and the KEYs done so far, rewritten as the audit runs, so that a job
  stopped at its deadline can say how far it got.

Texture previews and MAT bakes write to ``textures``. The KEY reseat pass writes only into ``reseated`` beside the request:
a reseated copy of each KEY that changes. ``result.json`` then lists every file there under
``outputs`` by name, with its size and SHA-256, and the server checks them before it reports them.
The pass also copies the stand KEY's snapshot into ``stand`` under the stand KEY's own name, because
``reseatKeyFiles`` records that name as the seat source.
"""
from dataclasses import asdict
import hashlib
import importlib
import importlib.util
import inspect
import json
import math
from pathlib import Path
import platform
import sys
import time

SCHEMA = "blender-sith-mcp-audit-v1"
PACKAGE = "sith_mcp_audit"
ROWS = 64
FACES = 256
# Geoset rows in the budget summary: the retail limit. Each row keeps up to ROWS mesh rows, so the
# summary stays far below the server's report limit however many geosets the model has.
GEOSETS = 4
STATUS_ORDER = {"incompatible": 0, "unreadable": 0, "review": 1, "consistent": 2, "no_tracks": 3}


class Progress:
    """Small JSON progress record, replaced atomically."""

    def __init__(self, path, kind):
        self.path = Path(path)
        self.data = {"kind": kind, "stage": "starting", "keys_done": 0, "keys_total": None, "current": None}
        self.started = time.monotonic()

    def update(self, **fields):
        self.data.update(fields)
        self.data["elapsed_seconds"] = round(time.monotonic() - self.started, 3)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(json.dumps(self.data), encoding="utf-8")
        temporary.replace(self.path)


def load_addon(root):
    """Import the configured add-on as a package by path, without calling its register()."""
    spec = importlib.util.spec_from_file_location(PACKAGE, Path(root) / "__init__.py",
                                                  submodule_search_locations=[str(root)])
    addon = importlib.util.module_from_spec(spec)
    sys.modules[PACKAGE] = addon
    spec.loader.exec_module(addon)


def native(name):
    try:
        return importlib.import_module(PACKAGE + "." + name)
    except ModuleNotFoundError as exc:
        if exc.name == PACKAGE + "." + name:
            raise ValueError("The selected add-on lacks the native audit modules. Configure matching Blender-Sith source.") from exc
        raise


def runtime():
    bpy = sys.modules.get("bpy")
    import numpy
    return {"python": platform.python_version(), "numpy": numpy.__version__,
            "blender": bpy.app.version_string if bpy is not None else None}


def plain(value, notes):
    """JSON-safe copy: NumPy values to Python, tuples to lists, non-finite floats to null."""
    import numpy
    if isinstance(value, dict):
        return {str(key): plain(item, notes) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value) if isinstance(value, (set, frozenset)) else value
        return [plain(item, notes) for item in items]
    if isinstance(value, numpy.ndarray):
        return plain(value.tolist(), notes)
    if isinstance(value, (bool, numpy.bool_)):
        return bool(value)
    if isinstance(value, (int, numpy.integer)):
        return int(value)
    if isinstance(value, (float, numpy.floating)):
        value = float(value)
        if not math.isfinite(value):
            notes["nonfinite"] = notes.get("nonfinite", 0) + 1
            return None
        return value
    if value is None or isinstance(value, str):
        return value
    return str(value)


def cut(summary, name, rows, limit=ROWS):
    """Keep at most ``limit`` rows under ``name`` and their full count under ``name_total``."""
    rows = list(rows)
    summary[name] = rows[:limit]
    summary[name + "_total"] = len(rows)


def faces(entry, field):
    values = entry.get(field)
    if isinstance(values, list) and len(values) > FACES:
        entry[field + "_total"] = len(values)
        entry[field] = values[:FACES]


def pick(report, names):
    return {name: report[name] for name in names if name in report}


# ------------------------------------------------------------------------------------------ inputs

def load_model(path):
    loader = native("model.model3doLoader")
    try:
        model, version = loader.load3do(path)
    except (ValueError, AssertionError, EOFError, OSError) as exc:
        raise ValueError(f"3DO reader: {exc}") from exc
    if not model.meshHierarchy or not model.geosets or not model.geosets[0].meshes:
        raise ValueError("No 3DO geometry/hierarchy found")
    info = {"format_version": getattr(version, "value", str(version)), "geosets": len(model.geosets),
            "hierarchy_nodes": len(model.meshHierarchy), "meshes": len(model.geosets[0].meshes)}
    return model, info


def load_keys(paths, *, strict=True):
    """KEYs by file name in the given order. A KEY that fails to load is listed, not fatal.

    As in ``sith.audit.articulation.loadKeyFolder``, any error of one file is reported with it.
    """
    loader = native("key.keyLoader")
    keys, skipped = {}, []
    for path in paths:
        path = Path(path)
        try:
            keys[path.name] = loader.loadKey(path, strictTracks=strict)
        except Exception as exc:  # one unreadable KEY is reported, not fatal
            skipped.append({"key": path.name, "error": f"{type(exc).__name__}: {exc}"[:256]})
    return keys, skipped


def require_keys(keys, skipped):
    if not keys:
        first = skipped[0]["error"] if skipped else "no KEY files"
        raise ValueError(f"No KEY could be loaded ({first})")


def reference_pose(request, model, geoset):
    """The reference pose the request names: the rest pose, or a KEY's positions with or without rotations."""
    articulation = native("audit.articulation")
    reference = request["parameters"]["reference"]
    if reference["pose"] == "rest":
        return articulation.referencePose(model, geoset=geoset)
    loader = native("key.keyLoader")
    path = request["inputs"]["reference"]
    try:
        key = loader.loadKey(path)
    except Exception as exc:  # the reference is required: report why it cannot be read
        raise ValueError(f"Reference KEY reader: {type(exc).__name__}: {exc}") from exc
    key.name = reference["name"]
    return articulation.referencePose(model, key, reference["frame"], zeroRotations=reference["zero_rotations"],
                                      geoset=geoset)


def to_end(request, *functions):
    """Keyword arguments that make the named audit functions sample each KEY's last interval too.

    Nothing is passed unless the request asks for it, so an add-on from before ``toEnd`` runs as it
    did. Asked of such an add-on, the audit is refused instead of sampling less than was asked.
    """
    if not request["parameters"].get("to_end"):
        return {}
    for function in functions:
        if "toEnd" not in inspect.signature(function).parameters:
            raise ValueError("The selected add-on's audits cannot sample the last frame (to_end). "
                             "Configure matching Blender-Sith source.")
    return {"toEnd": True}


# ------------------------------------------------------------------------------------------ audits

def audit_budget(request, progress):
    budget = native("audit.budget")
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    progress.update(stage="auditing")
    report = budget.auditBudget(model, request["parameters"]["target"])
    # The warnings and issue_counts come from the complete report; only the per-geoset rows are cut.
    warnings = budget.budgetWarnings(report)
    summary = dict(report)
    rows = []
    for row in report["geosets"][:GEOSETS]:
        row = dict(row)
        cut(row, "mesh_counts", row["mesh_counts"])
        rows.append(row)
    summary["geosets"] = rows
    summary["geosets_total"] = len(report["geosets"])
    summary["warnings"] = warnings
    return {"model": info}, {"budget": {**report, "warnings": warnings}}, {"budget": summary}


def audit_segmentation(request, progress):
    segmentation = native("audit.segmentation")
    parameters = request["parameters"]
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    reference = reference_pose(request, model, parameters["geoset"])
    inputs = {"model": info, "reference": reference.description}
    poses = None
    if request["inputs"].get("keys"):
        progress.update(stage="loading KEYs")
        keys, skipped = load_keys(request["inputs"]["keys"])
        require_keys(keys, skipped)
        poses = segmentation.testPoses(list(keys.values()), step=parameters["step"],
                                       **to_end(request, segmentation.testPoses))
        inputs["keys"] = {"loaded": len(keys), "skipped": skipped, "poses": len(poses)}
    progress.update(stage="auditing")
    report = segmentation.auditSegmentation(model, geoset=parameters["geoset"],
                                            reference=None if parameters["reference"]["pose"] == "rest" else reference,
                                            poses=poses, detail=parameters["detail"])
    summary = pick(report, ("status", "geoset", "reference", "reference_diagnostic", "parameters", "issue_counts", "severity_counts",
                            "findings_truncated", "poses"))
    summary["findings"] = []
    for finding in report["findings"]:
        finding = dict(finding, meshes=[dict(mesh) for mesh in finding.get("meshes", [])])
        for mesh in finding["meshes"]:
            faces(mesh, "faces")
        summary["findings"].append(finding)
    flagged = []
    for mesh in report["meshes"]:
        if mesh["high_faces"] or mesh["review_faces"]:
            mesh = dict(mesh)
            faces(mesh, "high_faces")
            faces(mesh, "review_faces")
            flagged.append(mesh)
    cut(summary, "meshes_flagged", flagged)
    summary["meshes_total"] = len(report["meshes"])
    cut(summary, "parts", report["parts"])
    cut(summary, "unplaced_meshes", report["unplaced_meshes"])
    cut(summary, "shared_meshes", report["shared_meshes"])
    return inputs, {"segmentation": report}, {"segmentation": summary}


def audit_articulation(request, progress):
    articulation = native("audit.articulation")
    parameters = request["parameters"]
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    progress.update(stage="loading KEYs")
    keys, skipped = load_keys(request["inputs"]["keys"])
    require_keys(keys, skipped)
    reference = reference_pose(request, model, parameters["geoset"])
    settings = articulation.AnchorSettings().scaled(parameters["scale"])
    joints = articulation.KYLE_JOINTS if parameters["joints"] == "kyle" else None
    last = to_end(request, articulation.auditArticulation, articulation.seatOffsets)
    done = {"current": None, "keys": 0, "poses": 0}

    def onPose(name, frame, perPose):
        if name != done["current"]:
            if done["current"] is not None:
                done["keys"] += 1
            done["current"] = name
            progress.update(keys_done=done["keys"], poses_done=done["poses"], current=name)
        done["poses"] += 1

    progress.update(stage="joint gaps", keys_total=len(keys))
    report = articulation.auditArticulation(model, keys, step=parameters["step"], joints=joints, reference=reference,
                                            settings=settings, geoset=parameters["geoset"], onPose=onPose, **last)
    full = {"articulation": report}
    summary = pick(report, ("status", "issue_counts", "findings", "findings_truncated", "totals", "geometry",
                            "parameters", "reading", "reference_diagnostic"))
    cut(summary, "joints", report["joints"])
    daylight = sorted((row for row in report["keys"] if row["poses_with_daylight"]),
                      key=lambda row: (-row["lines"], row["name"].casefold(), row["name"]))
    cut(summary, "keys_with_daylight", daylight)
    summaries = {"articulation": summary}
    if parameters["seat_offsets"]:
        progress.update(stage="seat offsets", keys_done=len(keys), current=None)
        seats = articulation.seatOffsets(model, keys, reference=None if parameters["reference"]["pose"] == "rest"
                                         else reference, **last)
        full["seat_offsets"] = seats
        seated = pick(seats, ("status", "issue_counts", "findings", "findings_truncated", "parameters"))
        cut(seated, "nodes", seats["nodes"])
        rows = []
        for row in seats["keys"]:
            if row["off_seat"]:
                top = row["off_seat"][0]
                rows.append({"name": row["name"], "tracks": row["tracks"], "nodes_off_seat": len(row["off_seat"]),
                             "largest": {"node": top["node"], "name": top["name"], "offset": top["offset"],
                                         "frame": top["frame"]}})
        rows.sort(key=lambda row: (-row["largest"]["offset"], row["name"].casefold(), row["name"]))
        cut(seated, "keys_off_seat", rows)
        seated["keys_total"] = len(seats["keys"])
        summaries["seat_offsets"] = seated
    inputs = {"model": info, "keys": {"loaded": len(keys), "skipped": skipped}, "reference": reference.description}
    return inputs, full, summaries


def audit_ground(request, progress):
    ground = native("audit.ground")
    parameters = request["parameters"]
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    progress.update(stage="loading KEYs")
    keys, skipped = load_keys(request["inputs"]["keys"])
    require_keys(keys, skipped)
    floor = parameters["floor"]
    crouchFloor = None
    if floor == "engine":
        level = ground.thingFloorHeight(model, parameters["move_size"], height=parameters["thing_height"])
        crouchFloor = ground.thingFloorHeight(model, parameters["move_size"], crouching=True)
    elif floor == "rest":
        level = None
    else:
        level = float(floor)
    crouch = set(parameters["crouch_keys"])
    travel = parameters["travel"]
    last = to_end(request, ground.keySequence, ground.auditFloorContact)
    sequences = [ground.keySequence(key, parameters["step"], direction=travel.get(name),
                                    floor=crouchFloor if name in crouch else None, name=name, **last)
                 for name, key in keys.items()]
    progress.update(stage="floor contact", keys_total=len(keys))
    report = ground.auditFloorContact(model, sequences, floor=level, contacts=parameters["contacts"],
                                      step=parameters["step"], geoset=parameters["geoset"], **last)
    summary = pick(report, ("status", "floor", "floor_source", "contacts", "slip_nodes", "step", "to_end", "tolerance",
                            "float_tolerance", "contact_band", "stance_band", "slip_tolerance", "samples",
                            "issue_counts", "findings", "findings_truncated"))
    cut(summary, "nodes", report["nodes"])
    rows = []
    for row in report["sequences"]:
        over = sum(entry["over_tolerance"] for entry in row["slip"])
        if row["below_samples"] or row["floating_samples"] or over:
            rows.append({**pick(row, ("name", "samples", "floor", "travel", "lowest_min", "lowest_min_time",
                                      "lowest_max", "lowest_max_time", "contact_min", "contact_max",
                                      "below_samples", "floating_samples")), "slip_over_tolerance": over})
    rows.sort(key=lambda row: (row["name"].casefold(), row["name"]))
    cut(summary, "sequences_flagged", rows)
    summary["sequences_total"] = len(report["sequences"])
    if crouchFloor is not None:
        summary["crouch_floor"] = crouchFloor
    inputs = {"model": info, "keys": {"loaded": len(keys), "skipped": skipped}}
    return inputs, {"ground": report}, {"ground": summary}


def _lint_findings(name, header, pops):
    """Findings of one KEY, each with its KEY and check, in the order header, binding, pops."""
    out = []
    for check, report in (("header", header), ("binding", (header or {}).get("binding")), ("pops", pops)):
        for finding in (report or {}).get("findings", []):
            out.append({"key": name, "check": check, **finding})
    return out


def audit_lint(request, progress):
    keylint = native("audit.keylint")
    loader = native("key.keyLoader")
    parameters = request["parameters"]
    model, info = None, None
    if request["inputs"].get("model"):
        progress.update(stage="loading model")
        model, info = load_model(request["inputs"]["model"])
    paths = [Path(path) for path in request["inputs"]["keys"]]
    progress.update(stage="KEY lint", keys_total=len(paths))
    rows, perKey, counts = [], {}, {}
    for done, path in enumerate(paths):
        progress.update(keys_done=done, current=path.name)
        row = {"key": path.name}
        try:
            key = loader.loadKey(path, strictTracks=False)
        except Exception as exc:  # one unreadable KEY is reported, not fatal
            error = f"{type(exc).__name__}: {exc}"[:256]
            row.update(status="unreadable", error=error)
            counts["unreadable_key"] = counts.get("unreadable_key", 0) + 1
            rows.append((row, [{"key": path.name, "check": "load", "code": "unreadable_key", "detail": error}]))
            perKey[path.name] = {"error": error}
            continue
        header = keylint.lintKeyHeader(key, model, target=parameters["target"])
        pops = None
        if parameters["pops"]:
            loopKw = {}
            if parameters.get("loop_seam", False):
                if "loopSeam" not in inspect.signature(keylint.scanKeyPops).parameters:
                    raise RuntimeError("This add-on does not support loop_seam wrap checks; update the add-on")
                loopKw = {"loopSeam": parameters["loop_seam"]}
            try:
                pops = keylint.scanKeyPops(key, model, **loopKw)
            except ValueError as exc:
                pops = {"status": "not_scanned", "reason": str(exc)[:256], "issue_counts": {}, "findings": []}
        statuses = [header["status"]] + ([pops["status"]] if pops and pops["status"] != "not_scanned" else [])
        status = min(statuses, key=lambda value: STATUS_ORDER.get(value, 1))
        if pops and pops["status"] == "not_scanned" and STATUS_ORDER.get(status, 1) > 1:
            status = "review"
        keyCounts = dict(header["issue_counts"])
        for report in (header.get("binding"), pops):
            for code, total in ((report or {}).get("issue_counts") or {}).items():
                keyCounts[code] = keyCounts.get(code, 0) + total
        if pops and pops["status"] == "not_scanned":
            keyCounts["pops_not_scanned"] = 1
        for code, total in keyCounts.items():
            counts[code] = counts.get(code, 0) + total
        row.update(status=status, header=header["status"], pops=None if pops is None else pops["status"],
                   joints=header["declared_joints"], issue_counts=keyCounts)
        rows.append((row, _lint_findings(path.name, header, pops)))
        perKey[path.name] = {"header": header, "pops": pops}
    progress.update(keys_done=len(paths), current=None)

    # Worst KEYs first; at most 4 findings per KEY, then the remaining slots in the same order.
    order = sorted(range(len(rows)), key=lambda i: (STATUS_ORDER.get(rows[i][0]["status"], 1), i))
    findings, taken = [], [0] * len(rows)
    for share in (4, None):
        for i in order:
            found = rows[i][1]
            stop = len(found) if share is None else min(len(found), share)
            while taken[i] < stop and len(findings) < 32:
                findings.append(found[taken[i]])
                taken[i] += 1
    allFindings = sum(len(found) for _, found in rows)
    statuses = [row["status"] for row, _ in rows]
    status = ("incompatible" if "incompatible" in statuses else
              "review" if any(value in ("review", "unreadable") for value in statuses) else
              "no_tracks" if statuses and all(value == "no_tracks" for value in statuses) else "consistent")
    summary = {"status": status, "issue_counts": counts, "findings": findings,
               "findings_truncated": allFindings > len(findings),
               "totals": {"keys": len(rows), **{value: statuses.count(value) for value in
                          ("incompatible", "review", "consistent", "no_tracks", "unreadable")}},
               "recommendations": {"joints_64": sum(1 for row, _ in rows
                                                    if row.get("joints") not in (None, keylint.RECOMMENDED_JOINTS))},
               "parameters": {"target": parameters["target"], "pops": parameters["pops"],
                              "limits": asdict(keylint.PopLimits()) if parameters["pops"] else None}}
    flagged = [rows[i][0] for i in order if rows[i][0]["status"] != "consistent"]
    cut(summary, "keys_flagged", flagged)
    inputs = {"keys": {"loaded": len(rows) - statuses.count("unreadable"), "unreadable": statuses.count("unreadable")}}
    if info is not None:
        inputs["model"] = info
    full = {"lint": {**{name: summary[name] for name in ("status", "issue_counts", "totals", "recommendations",
                                                          "parameters")},
                     "keys": [row for row, _ in rows], "reports": perKey}}
    return inputs, full, {"lint": summary}


def audit_track_slots(request, progress):
    keylint = native("audit.keylint")
    parameters = request["parameters"]
    characters, inputs = [], {"characters": []}
    progress.update(stage="loading characters", keys_total=len(request["inputs"]["characters"]))
    for done, item in enumerate(request["inputs"]["characters"]):
        progress.update(keys_done=done, current=item["name"])
        model, info = load_model(item["model"])
        keys, skipped = load_keys(item["keys"])
        require_keys(keys, skipped)
        characters.append(keylint.Character(item["name"], model, list(keys.values())))
        inputs["characters"].append({"name": item["name"], "model": info,
                                     "keys": {"loaded": len(keys), "skipped": skipped}})
    progress.update(stage="track slots", keys_done=len(characters), current=None)
    custom = parameters["custom"]
    report = keylint.trackRegistry(characters, custom=custom if not isinstance(custom, list) else set(custom))
    summary = pick(report, ("status", "custom_rule", "issue_counts", "findings", "findings_truncated"))
    summary["characters"] = []
    for row in report["characters"]:
        row = dict(row)
        cut(row, "slots", row["slots"])
        summary["characters"].append(row)
    return inputs, {"track_slots": report}, {"track_slots": summary}


def audit_slot_ownership(request, progress):
    """Coda's slot-ownership audit (``sith.audit.slotownership.auditFiles``) on the job's snapshots.

    The model is always a loose 3DO here: the server copies a packed model's member out of its GOB
    and records ``model_member``. With a puppet, its KEY rows are resolved in the snapshot KEY folder and ``direct_keys`` names the
    KEYs checked besides; without one, every snapshot KEY is checked. A KEY or model that cannot be
    read stops the audit, as it stops the command-line tool: the verdict is about every KEY named.
    """
    ownership = native("audit.slotownership")
    parameters, inputs = request["parameters"], request["inputs"]
    paths = [Path(path) for path in inputs["keys"]]
    puppet = Path(inputs["puppet"]) if inputs.get("puppet") else None
    if puppet is None:
        direct, folder = paths, None
    else:
        wanted = {name.casefold() for name in parameters["direct_keys"] or ()}
        direct, folder = [path for path in paths if path.name.casefold() in wanted], paths[0].parent
    progress.update(stage="slot ownership", keys_total=len(paths))
    try:
        report = ownership.auditFiles(Path(inputs["reference_model"]), Path(inputs["model"]), puppet, folder, direct,
                                      parameters["body_slots"], None, parameters["body_nodes"])
    except Exception as exc:  # every input here is required: report why one cannot be read
        raise ValueError(f"Slot ownership: {type(exc).__name__}: {exc}"[:512]) from exc
    findings = sorted(report["findings"], key=lambda row: (row["classification"] != "foreign_body_motion",
                                                           row["key"], row["slot"]))
    counts = {}
    for row in findings:
        counts[row["classification"]] = counts.get(row["classification"], 0) + 1
    summary = pick(report, ("status", "keys_checked", "reference_nodes", "target_nodes", "declared_body_slots"))
    summary["issue_counts"] = counts
    cut(summary, "findings", findings)
    flagged = {}
    for row in findings:
        flagged.setdefault(row["key"], []).append(row["slot"])
    cut(summary, "keys_flagged", [{"key": name, "slots": slots} for name, slots in flagged.items()])
    used = sum(1 for entry in report["keys"].values() if entry["uses"])
    checked = {"checked": len(report["keys"]), "from_puppet": used, "direct": len(report["keys"]) - used,
               "in_folder": len(paths)}
    return {"keys": checked, "model_member": parameters["model_member"]}, {"slot_ownership": report}, \
        {"slot_ownership": summary}


RESEAT_ORDER = {"unreadable": 0, "fail": 0, "skipped": 1, "review": 1, "reseated": 2, "unchanged": 3}


def audit_reseat(request, progress):
    """Reseat the snapshot KEYs with ``reseatKeyFiles``; the changed ones are written into ``reseated``."""
    reseat = native("key.keyReseat")
    loader = native("key.keyLoader")
    parameters = request["parameters"]
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    stand = None
    if parameters["stand"] is not None:
        # reseatKeyFiles names the seat source after the stand KEY's file name, in its report and in
        # the header comment of every KEY it writes; the snapshot is called reference.key.
        name = Path(parameters["stand"]["name"]).name
        if not name.lower().endswith(".key"):
            raise ValueError("The stand KEY needs a .key file name")
        stand = Path(request["result"]).with_name("stand") / name
        stand.parent.mkdir()
        stand.write_bytes(Path(request["inputs"]["reference"]).read_bytes())
        try:
            loader.loadKey(stand)
        except Exception as exc:  # the stand KEY is required: report why it cannot be read
            raise ValueError(f"Stand KEY reader: {type(exc).__name__}: {exc}") from exc
    paths = request["inputs"]["keys"]
    progress.update(stage="reseating", keys_total=len(paths))
    report = reseat.reseatKeyFiles(model, paths, Path(request["result"]).with_name("reseated"), standKeyPath=stand,
                                   standFrame=parameters["stand"]["frame"] if stand is not None else 0.0,
                                   waistTuck=parameters["waist_tuck"], waistLift=parameters["waist_lift"],
                                   check=parameters["check"])
    progress.update(keys_done=len(paths))

    # One row per KEY, failed checks and unreadable KEYs first. Unreadable KEYs are not in per_key.
    rows = [{"key": name, "status": entry["status"], "hip_rule": entry["hip_rule"], "check": entry.get("check"),
             "written": "written" in entry, "tracks": entry["tracks"]} for name, entry in report["per_key"].items()]
    rows += [{"key": Path(path).name, "status": "unreadable", "hip_rule": None, "check": None, "written": False,
              "tracks": {}} for path in paths if Path(path).name not in report["per_key"]]
    rows.sort(key=lambda row: (0 if row["check"] == "fail" else RESEAT_ORDER.get(row["status"], 1),
                               row["key"].casefold(), row["key"]))
    summary = pick(report, ("status", "seats", "keys", "unchanged_keys", "check", "issue_counts", "findings",
                            "findings_truncated"))
    cut(summary, "changed_keys", report["changed_keys"])
    cut(summary, "per_key", rows)
    outputs = []
    for path in map(Path, report["written"]):
        data = path.read_bytes()
        outputs.append({"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    inputs = {"model": info, "keys": {"count": len(paths), "unreadable": len(paths) - len(report["per_key"])},
              "seats": report["seats"]}
    # "outputs" goes to the top level of result.json, where the server looks for written files.
    return inputs, {"reseat": report}, {"reseat": summary, "outputs": outputs}


def audit_motion(request, progress):
    inputs = request["inputs"]
    job = dict(request["parameters"])
    if job.get("operation") not in ("body", "whirl"):
        raise ValueError("only read-only motion audits are admitted")
    name = job.pop("model_name")
    paths = inputs.get("keys", [])
    job.update(model=inputs["model"], keys={Path(p).name: p for p in paths}, attachments=inputs.get("attachments", []))
    progress.update(stage="measuring " + job["operation"], keys_total=len(paths))
    report, candidate = native("motion").runJob(job, Path(request["report"]).parent, maxPairs=128, maxEntries=16384)
    if candidate is not None:
        raise ValueError("motion audit unexpectedly returned a candidate")
    report["model"] = name
    summary = pick(report, ("status", "operation", "model", "frames", "floor", "limits"))
    cut(summary, "findings", report["findings"], 32)
    for field, metric in (("pairs", "depth"), ("feet", "lowest"), ("crossfade", "degrees")):
        if field in report:
            cut(summary, field, sorted(report[field], key=lambda r: r[metric], reverse=field!="feet"))
    if "within" in report:
        entries = [dict(clip=label, **row) for label, rows in report["within"].items() for row in rows]
        entries.sort(key=lambda r: max(r["degrees"],r["jumpDegrees"]), reverse=True)
        cut(summary, "within", entries)
    progress.update(keys_done=len(paths))
    return {"model": name, "keys": len(paths)}, {"motion": report}, {"motion": summary}


def audit_mats(request, progress):
    """Audit loose MATs, a MAT folder, or every MAT referenced by a loose or GOB-packed 3DO."""
    materials = native("audit.materials")
    parameters = request["parameters"]
    req_inputs = request["inputs"]
    progress.update(stage="auditing MATs")
    mat_dir = req_inputs.get("mat_dir")
    model_path = None
    model_member = None
    if req_inputs.get("model_gob"):
        model_path = req_inputs["model_gob"]
        model_member = parameters.get("model_member")
    elif req_inputs.get("model"):
        model_path = req_inputs["model"]
        if mat_dir is None:
            empty = Path(request["result"]).with_name("empty_mats")
            empty.mkdir(exist_ok=True)
            mat_dir = str(empty)
    report = materials.auditMats(
        matPaths=req_inputs.get("mat_files") or (),
        matDir=mat_dir,
        modelPath=model_path,
        modelMember=model_member,
        palette=req_inputs.get("cmp"),
        skyMats=parameters.get("sky_mats") or (),
        checkStoneSaturation=parameters.get("check_stone_saturation", True),
    )
    summary = pick(report, ("status", "materials_checked", "missing_materials", "issue_counts", "findings_truncated"))
    findings = report["findings"]
    summary["findings"] = findings[:32]
    summary["findings_truncated"] = bool(report["findings_truncated"] or len(findings) > 32)
    flagged = [row for row in report["materials"] if row["status"] != "clear"]
    cut(summary, "materials_flagged", flagged)
    summary["materials_total"] = len(report["materials"])
    inputs = {"materials_checked": report["materials_checked"], "missing_materials": len(report["missing_materials"]),
              "model_member": model_member}
    return inputs, {"materials": report}, {"materials": summary}


def audit_editions(request, progress):
    """Audit paired 8-bit and 16-bit GOB editions for exact asset parity and retail MAT rules."""
    materials = native("audit.materials")
    req_inputs = request["inputs"]
    progress.update(stage="auditing GOB editions")
    report = materials.auditEditions(req_inputs["gob_8bit"], req_inputs["gob_16bit"], cmpPath=req_inputs.get("cmp"))
    summary = pick(report, ("status", "totals", "issue_counts", "findings_truncated"))
    findings = report["findings"]
    summary["findings"] = findings[:32]
    summary["findings_truncated"] = bool(report["findings_truncated"] or len(findings) > 32)
    inputs = {"gob_8bit": pick(report["gob_8bit"], ("size", "sha256")),
              "gob_16bit": pick(report["gob_16bit"], ("size", "sha256"))}
    return inputs, {"editions": report}, {"editions": summary}


def audit_hierarchy_links(request, progress):
    """Red's hierarchy link audit (``sith.audit.hierarchylinks.auditHierarchyLinks``) on the model snapshot.

    The engine walks a model by each node's first-child and next-sibling columns and takes the child
    count on trust; the parent column is what tools read. The audit compares them.
    """
    links = native("audit.hierarchylinks")
    progress.update(stage="loading model")
    model, info = load_model(request["inputs"]["model"])
    progress.update(stage="auditing")
    report = links.auditHierarchyLinks(model)
    counts = {}
    for row in report["findings"]:
        counts[row["kind"]] = counts.get(row["kind"], 0) + 1
    summary = pick(report, ("status", "nodes"))
    summary["issue_counts"] = counts
    if "reserved_slot" in report:
        summary["reserved_slot"] = report["reserved_slot"]
    cut(summary, "roots", report["roots"])
    cut(summary, "findings", report["findings"])
    return {"model": info}, {"hierarchy_links": report}, {"hierarchy_links": summary}


def close_seams(request, progress):
    """Red's seam closures (``sith.model.seamClosures.closeSeamsFiles``); the closed 3DO is written into ``closed``.

    The model and KEYs are the job's snapshots. With a puppet only the KEYs it lists are read from
    the snapshot folder; without one every snapshot KEY is. A KEY or model that cannot be read stops
    the job, and so does a puppet none of whose KEYs is in the folder, because which seams count as
    joints depends on every KEY given. The written file is read back and counted against the
    target's limits before it is reported.
    """
    seams = native("model.seamClosures")
    budget = native("audit.budget")
    parameters, inputs = request["parameters"], request["inputs"]
    name = Path(parameters["output_name"]).name
    if not name.lower().endswith(".3do"):
        raise ValueError("The closed model needs a .3do file name")
    folder = Path(request["result"]).with_name("closed")
    folder.mkdir()
    paths = [Path(path) for path in inputs.get("keys") or ()]
    puppet = inputs.get("puppet")
    progress.update(stage="loading model")
    _, info = load_model(inputs["model"])
    progress.update(stage="closing seams", keys_total=len(paths))
    try:
        report = seams.closeSeamsFiles(inputs["model"], folder / name, keyPaths=paths if paths else None,
                                       puppetPath=puppet, comment=parameters["comment"],
                                       geoset=parameters["geoset"], height=parameters["height"],
                                       rows=parameters["rows"], minEdges=parameters["min_edges"],
                                       target=parameters["target"])
    except Exception as exc:  # every input here is required: report why one cannot be read or closed
        raise ValueError(f"Seam closures: {type(exc).__name__}: {exc}"[:512]) from exc
    progress.update(keys_done=len(paths))

    made = [row for row in report["closures"] if "faces_added" in row]
    left = [row for row in report["closures"] if "left_open" in row]
    reasons = {}
    for row in left:
        reasons[row["left_open"]] = reasons.get(row["left_open"], 0) + 1
    # One row per closure, those left open first. The rim, the steps tried and the measures stay in report.json.
    rows = [{"node": row["node"], "name": row["name"], "mesh": row["mesh"], "neighbours": row["neighbours"],
             "closed_loop": row["closed_loop"], "edges": row["edges"],
             "faces_added": row.get("faces_added"), "shape": row.get("shape"),
             "carried_by": (row.get("carried_by") or {}).get("name"), "left_open": row.get("left_open")}
            for row in left + made]
    summary = pick(report, ("status", "geoset", "height", "rows", "min_edges", "target", "keys", "closures_made",
                            "closures_left_open", "faces_added", "vertices_added", "texture_vertices_added",
                            "largest_mesh"))
    summary["closures_carried"] = sum(1 for row in made if row.get("carried_by"))
    summary["left_open_counts"] = reasons
    summary["passes"] = len(report["passes"])
    summary["written"] = report["written"] is not None
    cut(summary, "closures", rows)
    cut(summary, "seams", report["seams"])
    cut(summary, "shared_meshes", report["shared_meshes"])
    if "puppet_keys_not_found" in report:
        summary["puppet_keys_complete"] = report["puppet_keys_complete"]
        cut(summary, "puppet_keys_not_found", report["puppet_keys_not_found"])
    outputs = []
    record = {"model": info, "keys": {"count": len(paths), "read": report["keys"]}}
    if report["written"] is not None:
        path = Path(report["written"])
        data = path.read_bytes()
        outputs.append({"name": path.name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        closed, back = load_model(path)
        counted = budget.auditBudget(closed, parameters["target"])
        summary["read_back"] = {**back, "budget": counted["status"], "budget_issue_counts": counted["issue_counts"]}
    # "outputs" goes to the top level of result.json, where the server looks for written files.
    return record, {"seam_closures": report}, {"seam_closures": summary, "outputs": outputs}


def texture_job(request, progress):
    """Native geometry, explicit MAT snapshots and fixed-name job outputs only."""
    kind, inputs, params = request["kind"], request["inputs"], request["parameters"]
    uv = native("audit.uv_coverage")
    info = {}
    if inputs.get("model"):
        progress.update(stage="reading native model")
        model, info = load_model(inputs["model"])
        logical = params["logical_size"]
        if info["format_version"] != 2.1:
            if logical not in (0, 1):
                raise ValueError("Only version 2.1 supports logical UV size limits")
            logical = 1
    if kind == "uv_coverage":
        progress.update(stage="testing texel centres")
        report = uv.auditUvCoverage(model, uv.readUvDimensions(inputs["mats"]),
                                    logical_size=logical, mip_levels=params["mip_levels"],
                                    swatch_materials=params["swatch_materials"], detail_limit=None)
        summary = pick(report, ("status", "counts", "per_level", "logical_size", "mip_levels"))
        cut(summary, "examples", report["examples"], 32)
        cut(summary, "materials", report["materials"], 8)
        return info, {kind: report}, {kind: summary}

    texture = native("audit.texture")
    files = {}
    if inputs.get("model"):
        progress.update(stage="previewing MAT colours and joints")
        key = native("key.keyLoader").loadKey(inputs["reference"]) if inputs.get("reference") else None
        surface = texture.loadSurface(model, inputs["mats"], logical_size=logical, palette=inputs.get("cmp"),
                                      level=params.get("mip", 0), key=key, frame=params.get("frame", 0))
        albedo, parts, report, camera = texture.preview(surface, **params["camera"])
        files.update({"albedo.png": texture.pngBytes(albedo), "joints.png": texture.pngBytes(parts)})
        report.update(status="rendered", frame=params.get("frame"), posed=key is not None)
    if kind == "rgb565":
        progress.update(stage="reading PNG")
        pixels = native("material.png_source").loadPng(inputs["png"], mask=bool(inputs.get("model")))
        extra = {}
        if inputs.get("model"):
            progress.update(stage="projecting visible masked texels")
            names = [Path(name.replace("\\", "/")).name.casefold() for name in model.materials]
            name = params["material"].casefold()
            if names.count(name) != 1:
                raise ValueError("Select one unique material basename in the model")
            source = next(p for p in inputs["mats"] if Path(p).name.casefold() == name)
            original = native("material.mat").readMatRaw(source)
            texture.checkTarget(original)
            pixels, painted, extra = texture.project(surface, camera, names.index(name), pixels,
                                            params["anchors"], strength=params["strength"])
        progress.update(stage="encoding RGB565")
        writer = native("material.matWriter")
        h, w = pixels.shape[:2]
        data = writer.encodeMat([writer.MatCel(w, h, pixels[::-1])], "RGB565", maxMips=params["max_mips"],
                                rgb565DitherSeed=params["dither_seed"])
        if inputs.get("model"):
            data = texture.preserveOutsideMask(original, data, painted)
        decoded = native("material.mat").readMatRaw(data)
        levels = decoded.cels[0].levels
        files["baked.mat"] = data
        report = dict(extra, status="baked", width=w, height=h, levels=len(levels),
                      mip_bytes=[len(b) for b in levels], exceeds_retail_dimensions=max(w, h) > 256)
    folder = Path(request["result"]).parent / "textures"
    folder.mkdir()
    if kind == "rgb565":
        (folder / "baked.mat").write_bytes(files.pop("baked.mat"))
        page, _, _ = texture._page(folder / "baked.mat", None, 0)
        files["decoded.png"] = texture.pngBytes(page[:, :, :3])
        if inputs.get("model"):
            surface.pages[names.index(name)] = page
            result = texture.preview(surface, **params["camera"])[0]
            files["after.png"] = texture.pngBytes(result)
    for name, data in files.items():
        (folder / name).write_bytes(data)
    outputs = [{"name": path.name, "size": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
               for path in sorted(folder.iterdir())]
    summary = {k: v for k, v in report.items() if k not in ("actual_levels", "visible_nodes")}
    if "visible_nodes" in report:
        cut(summary, "visible_nodes", report["visible_nodes"])
    return info, {kind: report, "outputs": outputs}, {kind: summary, "outputs": outputs}



AUDITS = {"uv_coverage": texture_job, "material_preview": texture_job, "rgb565": texture_job,
          "budget": audit_budget, "segmentation": audit_segmentation, "articulation": audit_articulation,
          "ground": audit_ground, "lint": audit_lint, "track_slots": audit_track_slots,
          "slot_ownership": audit_slot_ownership, "reseat": audit_reseat,
          "materials": audit_mats, "editions": audit_editions, "motion": audit_motion,
          "hierarchy_links": audit_hierarchy_links, "seam_closures": close_seams}


def run(request):
    if request.get("bpy_site"):
        sys.path.insert(0, request["bpy_site"])
    kind = request["kind"]
    if kind not in AUDITS:
        raise ValueError(f"Unknown audit {kind!r}")
    progress = Progress(request["progress"], kind)
    progress.update(stage="loading add-on")
    load_addon(request["addon"])
    started = time.monotonic()
    inputs, full, summaries = AUDITS[kind](request, progress)
    elapsed = round(time.monotonic() - started, 3)
    notes = {}
    common = {"schema": SCHEMA, "kind": kind, "runtime": runtime(), "audit_seconds": elapsed,
              "parameters": request["parameters"]}
    report = plain({**common, "inputs": inputs, **full}, notes)
    Path(request["report"]).write_text(json.dumps(report, indent=1, allow_nan=False) + "\n", encoding="utf-8")
    result = plain({**common, "inputs": inputs, **summaries,
                    "limits": {"rows": ROWS, "face_indices": FACES, "findings": 32, "geosets": GEOSETS},
                    "full_report": Path(request["report"]).name}, notes)
    if notes:
        result["nonfinite_values_as_null"] = notes.get("nonfinite", 0)
    progress.update(stage="done")
    Path(request["result"]).write_text(json.dumps(result, indent=1, allow_nan=False) + "\n", encoding="utf-8")


def main():
    sys.dont_write_bytecode = True
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    request = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    try:
        run(request)
    except (ValueError, RuntimeError, ImportError) as exc:
        detail = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else f"{type(exc).__name__}: {exc}"
        Path(request["result"]).with_name("diagnostic.json").write_text(
            json.dumps({"detail": detail[:512]}), encoding="utf-8")
        raise


if __name__ == "__main__":
    main()
