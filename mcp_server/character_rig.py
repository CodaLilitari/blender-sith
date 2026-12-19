# SPDX-License-Identifier: GPL-3.0-or-later
"""Inspect an imported character and compare a static FBX exchange in a disposable worker.

The comparison deliberately keeps vertex, polygon and loop order significant. It does
not try to repair or remap a changed mesh. All report samples are bounded independently
of how much data was compared.
"""
import hashlib
import math
import json
import os
from pathlib import Path

import bpy
import numpy as np


# Limits apply to both sides of the comparison, before allocating coordinate tables.
MAX_VERTICES = 1_000_000
MAX_CORNERS = 4_000_000
MAX_MORPH_POINTS = 6_000_000
MAX_UV_POINTS = 8_000_000
MAX_WEIGHTS = 4_000_000
MAX_BONES = 4096
MAX_MESHES = 256
MAX_IMAGES = 256
MAX_TEXTURE_BYTES = 128 * 1024 * 1024
WEIGHT_EPS = 1e-5


def _bounded(items, count):
    return list(items)[:count]


def _finite(a):
    if not np.isfinite(a).all():
        raise ValueError("Non-finite rig data")
    return a


def _array(items, prop, columns=1, dtype=np.float32):
    data = np.empty(len(items) * columns, dtype=dtype)
    items.foreach_get(prop, data)
    return _finite(data.reshape(-1, columns))


def _xyz(items, matrix):
    return _array(items, "co", 3) @ matrix[:3, :3].T + matrix[:3, 3]


def _max_error(a, b):
    return float(np.linalg.norm(a - b, axis=1).max(initial=0.0))


def _digest(items, prop):
    return hashlib.sha256(_array(items, prop, dtype=np.int32)).digest()


def _component_count(mesh):
    """Undirected edge connectivity, including disconnected single vertices."""
    roots = np.arange(len(mesh.vertices), dtype=np.int32)
    pairs = _array(mesh.edges, "vertices", 2, np.int32)
    while len(pairs):
        pairs = roots[pairs]
        pairs = pairs[pairs[:, 0] != pairs[:, 1]]
        if not len(pairs):
            break
        # Hook larger roots to smaller ones, then flatten the trees.
        np.minimum.at(roots, pairs.max(axis=1), pairs.min(axis=1))
        while not np.array_equal(roots[roots], roots):
            roots = roots[roots]
    return int(np.count_nonzero(roots == np.arange(len(roots))))


def _arms(mesh):
    return [m.object for m in mesh.modifiers
            if m.type == 'ARMATURE' and m.object and m.show_viewport]


def _limits(meshes):
    if not meshes or len(meshes) > MAX_MESHES or any(o.type != 'MESH' for o in meshes):
        raise ValueError("Expected 1 to 256 meshes")
    if len({o.name for o in meshes}) != len(meshes):
        raise ValueError("Ambiguous mesh names")
    shape_points = uv_points = corners = vertices = edges = weights = 0
    for obj in meshes:
        m = obj.data
        vertices += len(m.vertices)
        corners += len(m.loops)
        edges += len(m.edges)
        uv_points += len(m.loops) * len(m.uv_layers)
        if m.shape_keys:
            shape_points += len(m.vertices) * len(m.shape_keys.key_blocks)
        if (vertices > MAX_VERTICES or corners > MAX_CORNERS or edges > MAX_CORNERS or
                shape_points > MAX_MORPH_POINTS or uv_points > MAX_UV_POINTS):
            raise ValueError("Character geometry exceeds rig inspection limits")
        weights += sum(len(v.groups) for v in m.vertices)
        if weights > MAX_WEIGHTS:
            raise ValueError("Character exceeds weight inspection limit")
    arms = sorted({a for o in meshes for a in _arms(o)}, key=lambda a: a.name)
    if sum(len(a.data.bones) for a in arms) > MAX_BONES:
        raise ValueError("Too many bones for rig inspection")
    return arms


def _packed(images):
    if len(images) > MAX_IMAGES:
        raise ValueError("Too many image datablocks")
    textures = {}
    total = 0
    for image in images:
        if image.type in {'RENDER_RESULT', 'COMPOSITING'}:
            continue
        if image.source != 'FILE' or not image.packed_file or len(image.packed_files) != 1:
            raise ValueError("Only single, embedded image files are supported")
        total += image.packed_file.size
        if total > MAX_TEXTURE_BYTES:
            raise ValueError("Packed textures exceed inspection limit")
        textures[image.name] = hashlib.sha256(image.packed_file.data).hexdigest()
    return textures


def _skin(obj, bone_names):
    """Keep sparse weights by vertex group name. Exclude selection and mask groups."""
    groups = {g.index: g.name for g in obj.vertex_groups if g.name in bone_names}
    used = {}
    unweighted = unnormalized = over_four = peak = 0
    count = len(obj.data.vertices)
    for v in obj.data.vertices:
        n = total = 0
        for g in v.groups:
            if g.group not in groups:
                continue
            if not math.isfinite(g.weight) or not 0 <= g.weight <= 1:
                raise ValueError("Invalid skin weight")
            if g.weight > WEIGHT_EPS:
                name = groups[g.group]
                if name not in used:
                    used[name] = ([], [])
                indices, weights = used[name]
                indices.append(v.index)
                weights.append(g.weight)
                n += 1
                total += g.weight
        peak = max(peak, n)
        unweighted += int(n == 0 and bool(bone_names))
        unnormalized += int(n > 0 and abs(total - 1) > 1e-4)
        over_four += int(n > 4)
    sparse = {name: (np.asarray(ids, dtype=np.int32), np.asarray(ws, dtype=np.float32))
              for name, (ids, ws) in used.items()}
    return sparse, {"vertices": count, "used_groups": len(used), "unweighted": unweighted,
                    "unnormalized": unnormalized, "over_four_influences": over_four,
                    "max_influences": peak}


def _controls(obj, matrix, rest, findings):
    keys = obj.data.shape_keys
    if not keys:
        return {}, []
    if not keys.use_relative:
        findings.append(f"{obj.name}: absolute shape keys")
    components, summaries = {}, []
    for key in keys.key_blocks[1:]:
        if not math.isfinite(key.value):
            raise ValueError("Invalid shape key default")
        delta = _xyz(key.data, matrix) - rest
        if key.relative_key != keys.reference_key or key.vertex_group or key.mute:
            findings.append(f"{obj.name}: non-basic shape key {key.name}")
        if abs(key.value) > 1e-6:
            findings.append(f"{obj.name}: non-neutral default on {key.name}")
        components[key.name] = (float(key.value), delta)
        if len(summaries) < 8:
            extent = np.linalg.norm(delta, axis=1)
            summaries.append({"name": key.name, "default": float(key.value),
                              "affected_vertices": int(np.count_nonzero(extent > 1e-4)),
                              "travel_mm": float(extent.max(initial=0.0))})
    if all(abs(components.get("Look toward " + axis, (0,))[0]) > 1e-6 for axis in ("+X", "-X")):
        findings.insert(0, f"{obj.name}: opposing gaze controls are active together")
    return components, summaries


def _snapshot(meshes):
    arms = _limits(meshes)
    textures = _packed(bpy.data.images)
    scale = 1000.0 * bpy.context.scene.unit_settings.scale_length
    if not math.isfinite(scale) or scale <= 0:
        raise ValueError("Invalid scene unit scale")
    findings, skeletons, geometry, rows = [], {}, {}, []
    for arm in arms:
        bones = {}
        for b in arm.data.bones:
            matrix = arm.matrix_world @ b.matrix_local
            head = _finite(np.array(matrix.translation, dtype=float) * scale)
            orientation = _finite(np.array(matrix.to_quaternion().normalized(), dtype=float))
            bones[b.name] = (b.parent.name if b.parent else None, head, orientation)
        skeletons[arm.name] = bones
    for obj in sorted(meshes, key=lambda o: o.name):
        mesh = obj.data
        parents = _arms(obj)
        if len(parents) > 1 or any(m.type != 'ARMATURE' or not m.object for m in obj.modifiers):
            findings.append(f"{obj.name}: unsupported modifier stack")
        if not mesh.vertices:
            findings.append(f"{obj.name}: empty mesh")
        names = {b.name for a in parents for b in a.data.bones if b.use_deform}
        skin, weights = _skin(obj, names)
        if weights["unnormalized"] or weights["unweighted"]:
            findings.append(f"{obj.name}: check deform weights")
        matrix = _finite(np.array(obj.matrix_world, dtype=float) * scale)
        rest = _xyz(mesh.vertices, matrix)
        controls, summaries = _controls(obj, matrix, rest, findings)
        materials = []
        for slot in obj.material_slots:
            mat = slot.material
            images = []
            if mat and mat.node_tree:
                images = sorted(n.image.name for n in mat.node_tree.nodes if n.type == 'TEX_IMAGE' and n.image)
            materials.append((mat.name if mat else None, images))
        uvs = {layer.name: _array(layer.data, "uv", 2) for layer in mesh.uv_layers}
        geometry[obj.name] = {
            "armatures": sorted(a.name for a in parents), "rest": rest, "weights": skin,
            "controls": controls, "materials": materials, "uv": uvs,
            "faces": (_digest(mesh.loops, "vertex_index"), _digest(mesh.polygons, "loop_total")),
            "slots": _digest(mesh.polygons, "material_index"),
        }
        if len(rows) < 12:
            rows.append({"name": obj.name, "polygons": len(mesh.polygons),
                         "components": _component_count(mesh),
                         "armatures": _bounded(geometry[obj.name]["armatures"], 4), "weights": weights,
                         "shape_key_count": len(controls), "shape_keys": summaries,
                         "material_count": len(materials), "materials": [m[0] for m in materials[:8]],
                         "uv_count": len(uvs), "uv_layers": _bounded(uvs, 8)})
    report = {
        "mesh_count": len(geometry), "meshes": rows,
        "armature_count": len(arms),
        "armatures": [{"name": k, "bone_count": len(v), "bones": _bounded(v, 12)}
                      for k, v in _bounded(skeletons.items(), 6)],
        "texture_count": len(textures),
        "textures": [{"name": k, "sha256": v} for k, v in _bounded(sorted(textures.items()), 16)],
        "limitations": ["Rows and names are samples. Counts and checks use the entire supported input.",
                        "Rest meshes and raw relative keys in world millimeters. No animation or shader evaluation.",
                        "Weights use deform groups over 0.00001. Four influences is a reference count."],
    }
    return report, findings, skeletons, geometry, textures


def _result(report, findings):
    report.update(status="review" if findings else "passed",
                  findings_count=len(findings), findings=findings[:24])
    if len(json.dumps(report, allow_nan=False)) > 128 * 1024:
        # A few hundred long Unicode names can still overflow the worker's receipt.
        report["meshes"] = report["meshes"][:1]
        report["armatures"] = report["armatures"][:1]
        report["textures"] = report["textures"][:2]
        report["findings"] = report["findings"][:4]
        report["limitations"].append("Name and finding samples shortened for the receipt.")
    return report


def inspect_rig(meshes, options):
    """Inventory imported meshes, associated armatures, weights, morphs and embedded media."""
    report, findings, *_ = _snapshot(meshes)
    return _result(report, findings)


def _compare(old, new, tolerance, findings):
    """Measure matched objects. Missing components are findings, never zero-error matches."""
    _, _, arms, objects, textures = old
    _, _, after_arms, after_objects, after_textures = new
    checks = {"tolerance_mm": tolerance, "max_vertex_error_mm": 0.0, "max_shape_delta_error_mm": 0.0,
              "max_weight_error": 0.0, "max_uv_error": 0.0,
              "max_joint_error_mm": 0.0, "max_joint_angle_deg": 0.0,
              "meshes_compared": 0, "joints_compared": 0, "shape_keys_compared": 0,
              "packed_textures_match": textures == after_textures}

    def check(metric, value, limit, name):
        checks[metric] = max(checks[metric], value)
        if value > limit:
            findings.append(f"{name}: {metric} exceeds {limit:g}")

    def shared(left, right, label):
        if left.keys() != right.keys():
            findings.append(f"{label}: names changed")
        return sorted(left.keys() & right.keys())

    if textures != after_textures:
        findings.append("Packed image names or bytes changed")
    for arm in shared(arms, after_arms, "Armatures"):
        for name in shared(arms[arm], after_arms[arm], f"{arm} bones"):
            parent, head, rotation = arms[arm][name]
            parent2, head2, rotation2 = after_arms[arm][name]
            checks["joints_compared"] += 1
            if parent != parent2:
                findings.append(f"{name}: bone parent changed")
            check("max_joint_error_mm", float(np.linalg.norm(head - head2)), tolerance, name)
            dot = abs(rotation @ rotation2) / (np.linalg.norm(rotation) * np.linalg.norm(rotation2))
            check("max_joint_angle_deg", math.degrees(2 * math.acos(min(1.0, dot))), 0.1, name)
    for name in shared(objects, after_objects, "Meshes"):
        a, b = objects[name], after_objects[name]
        checks["meshes_compared"] += 1
        for field in ("faces", "materials", "slots", "armatures"):
            if a[field] != b[field]:
                findings.append(f"{name}: {field} changed")
        if a["rest"].shape != b["rest"].shape:
            findings.append(f"{name}: vertex count changed")
            continue
        check("max_vertex_error_mm", _max_error(a["rest"], b["rest"]), tolerance, name)
        for key in shared(a["controls"], b["controls"], f"{name} shape keys"):
            default, delta = a["controls"][key]
            default2, delta2 = b["controls"][key]
            checks["shape_keys_compared"] += 1
            if abs(default - default2) > 1e-6:
                findings.append(f"{name}: {key} default changed")
            check("max_shape_delta_error_mm", _max_error(delta, delta2), tolerance, f"{name} {key}")
        for layer in shared(a["uv"], b["uv"], f"{name} UV layers"):
            if a["uv"][layer].shape != b["uv"][layer].shape:
                findings.append(f"{name}: {layer} corner count changed")
            else:
                check("max_uv_error", _max_error(a["uv"][layer], b["uv"][layer]), 1e-5, name)
        for group in shared(a["weights"], b["weights"], f"{name} deform groups"):
            indices, weights = a["weights"][group]
            indices2, weights2 = b["weights"][group]
            if not np.array_equal(indices, indices2):
                findings.append(f"{name}: {group} weighted vertices changed")
            else:
                check("max_weight_error", float(np.abs(weights - weights2).max(initial=0.0)),
                      WEIGHT_EPS, f"{name} {group}")
    return checks


def audit_fbx_roundtrip(meshes, options, output, reload_fbx):
    """Export one fixed, static job product and read it back through the worker's loader."""
    tolerance = options.get("tolerance_mm", 0.05)
    if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("Expected a finite, non-negative millimeter tolerance")
    output = Path(output)
    if not output.is_absolute() or output.suffix.lower() != ".fbx" or os.path.lexists(output):
        raise ValueError("Round-trip output must be a new absolute .fbx path")
    before = _snapshot(meshes)
    report, findings = before[:2]
    selected = set(meshes) | {arm for obj in meshes for arm in _arms(obj)}
    for obj in bpy.context.view_layer.objects:
        obj.select_set(obj in selected)
    if set(bpy.context.selected_objects) != selected:
        raise ValueError("Invisible or non-selectable character objects")
    result = bpy.ops.export_scene.fbx(
        filepath=str(output), use_selection=True, object_types={'ARMATURE', 'MESH'},
        use_mesh_modifiers=False, apply_unit_scale=True, apply_scale_options='FBX_SCALE_UNITS',
        path_mode='COPY', embed_textures=True, add_leaf_bones=False, use_armature_deform_only=False,
        bake_anim=False, axis_forward='-Z', axis_up='Y', use_custom_props=False, mesh_smooth_type='OFF')
    if result != {'FINISHED'} or not output.is_file() or not output.stat().st_size:
        raise ValueError("FBX export did not produce the expected file")
    after = _snapshot(reload_fbx(output))
    findings.extend("Reimport: " + item for item in after[1] if item not in findings)
    report["checks"] = _compare(before, after, tolerance, findings)
    report["limitations"].append(
        "Static FBX reimport. Vertex and corner order matter. Rest joint origins and rotations "
        "are compared, not bone lengths or animation. Materials compare slot and image assignments, "
        "not shader graphs.")
    return _result(report, findings)
