# SPDX-License-Identifier: GPL-3.0-or-later
"""One background Blender process per authorized local character job."""
import hashlib
import json
from pathlib import Path
import re
import sys

if __package__:
    from . import characters
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import characters


def artifact(path):
    with path.open("rb") as stream:
        return {"file": path.name, "bytes": path.stat().st_size,
                "sha256": hashlib.file_digest(stream, "sha256").hexdigest()}


def import_fbx(path):
    import bpy
    from bpy_extras import image_utils

    # FBX can name an absolute texture even with use_image_search=False. Leave
    # decoding to the importer when it finds embedded Content for that image.
    def placeholder(filename, *args, **kwargs):
        name = re.sub(r"[^A-Za-z0-9_. -]", "_", str(filename).replace("\\", "/").split("/")[-1])
        if not name.strip(". "):
            raise ValueError("Invalid FBX texture name")
        im = bpy.data.images.new(name, width=1, height=1)
        im.source = "FILE"
        im.filepath = "//" + name
        return im

    previous = image_utils.load_image
    image_utils.load_image = placeholder
    try:
        result = bpy.ops.import_scene.fbx(filepath=str(path), use_anim=True, use_image_search=False,
                                          automatic_bone_orientation=False, ignore_leaf_bones=False,
                                          use_custom_props=False)
    finally:
        image_utils.load_image = previous
    if result != {"FINISHED"}:
        raise ValueError("Could not import FBX")


def validate_scene(path):
    import bpy
    for lib in bpy.data.libraries:
        if Path(bpy.path.abspath(lib.filepath)).resolve() != path:
            raise ValueError("Linked libraries are unsupported. Make the rig local first")
    if bpy.data.cache_files or bpy.data.movieclips or bpy.data.volumes:
        raise ValueError("Character inputs must be self-contained")
    if len(bpy.data.images) > 256:
        raise ValueError("Too many texture datablocks")
    packed_bytes = 0
    for image in bpy.data.images:
        if image.source != "FILE" or len(image.packed_files) != 1 or not image.packed_file:
            raise ValueError(f"Embed or pack all textures first ({image.name})")
        packed_bytes += image.packed_file.size
        if packed_bytes > 128 * 1024 * 1024:
            raise ValueError("Packed texture budget exceeded")
        if min(image.size) < 1:
            raise ValueError("Unreadable packed texture")
    for obj in bpy.context.scene.objects:
        if obj.instance_type != "NONE" or any(mod.type != "ARMATURE" for mod in obj.modifiers):
            raise ValueError("Apply non-armature modifiers and instances before transfer")
    for data in (bpy.data.objects, bpy.data.meshes, bpy.data.armatures, bpy.data.shape_keys,
                 bpy.data.materials, bpy.data.node_groups):
        for block in data:
            anim = block.animation_data
            if anim and (anim.drivers or anim.nla_tracks):
                raise ValueError("Bake drivers and NLA into an active action before transfer")


def load_model(path):
    import bpy
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False
    scene = bpy.context.scene
    scene.render.fps = 30
    if path.suffix.lower() == ".blend":
        # Append into an empty scene. Never run the supplied file as a project.
        with bpy.data.libraries.load(str(path), link=False) as (src, dst):
            dst.objects = src.objects
        for obj in dst.objects:
            if obj and obj.type in {"MESH", "ARMATURE", "EMPTY"}:
                scene.collection.objects.link(obj)
    else:
        import_fbx(path)
    validate_scene(path)
    bpy.context.view_layer.update()
    meshes = [o for o in scene.objects if o.type == "MESH"]
    if not 1 <= len(meshes) <= 128 or sum(len(o.data.vertices) for o in meshes) > 1_000_000:
        raise ValueError("Use 1–128 meshes with at most one million vertices")
    return meshes


def actions(objects):
    blocks = list(objects)
    blocks.extend(o.data.shape_keys for o in objects if o.type == "MESH" and o.data.shape_keys)
    return [b.animation_data.action for b in blocks if b.animation_data and b.animation_data.action]


def motion_source(path, frames, info):
    import bpy
    scene = bpy.context.scene
    active = actions(scene.objects)
    if path:
        rigs = [obj for obj in scene.objects if obj.type == "ARMATURE"]
        if len(rigs) != 1 or active:
            raise ValueError("External motion requires one unanimated target armature")
        target, = rigs
        old = set(bpy.data.objects)
        images = set(bpy.data.images)
        import_fbx(path)
        if set(bpy.data.images) != images:
            raise ValueError("Motion FBX must not introduce textures")
        new = set(bpy.data.objects) - old
        if len(new) != 1 or next(iter(new)).type != "ARMATURE":
            raise ValueError("Motion FBX must contain one armature and no other objects")
        source, = new
        source.hide_render = True
        active = actions([source])
        for bone in source.pose.bones:
            dest = target.pose.bones.get(bone.name)
            if not dest or getattr(dest.parent, "name", None) != getattr(bone.parent, "name", None):
                raise ValueError("Motion skeleton mismatch at " + bone.name)
        info["matched_bones"] = len(source.pose.bones)
        info["target_bones"] = len(target.pose.bones)
        info["mode"] = "external same-hierarchy rotations and root translation"
    else:
        info["mode"] = "embedded action"
    if not active or not any(a.frame_range[0] <= frames[0] and frames[-1] <= a.frame_range[1] for a in active):
        raise ValueError("Requested frames need a covering active action")
    info["actions"] = [{"name": a.name, "range": list(a.frame_range)} for a in active]
    info["frames"] = frames
    info["scene_fps"] = scene.render.fps / scene.render.fps_base

    def pose(frame):
        scene.frame_set(frame)
        if not path:
            return
        for bone in source.pose.bones:
            dest = target.pose.bones[bone.name]
            q = bone.matrix.to_quaternion()
            rest = dest.bone.matrix_local.to_quaternion()
            if bone.parent:
                q = bone.parent.matrix.to_quaternion().inverted() @ q
                rest = dest.parent.bone.matrix_local.to_quaternion().inverted() @ rest
            else:
                dest.location = bone.location.copy()
            dest.rotation_mode = "QUATERNION"
            dest.rotation_quaternion = rest.inverted() @ q
    return pose


def controls(meshes, rows, owner):
    names = {name for row in rows for name in row}
    if not names:
        return None
    candidates = [o for o in meshes if (owner is None or o.name == owner) and o.data.shape_keys
                  and names.issubset(o.data.shape_keys.key_blocks.keys())]
    if len(candidates) != 1:
        raise ValueError("Controls require one unambiguous mesh with all named shape keys")
    obj, = candidates
    keys = obj.data.shape_keys
    if not keys.use_relative or (keys.animation_data and keys.animation_data.action):
        raise ValueError("Use unanimated relative shape keys for explicit controls")
    for name in names:
        k = keys.key_blocks[name]
        values = [row.get(name, 0) for row in rows] + [0]
        if k == keys.reference_key or k.mute or min(values) < k.slider_min or max(values) > k.slider_max:
            raise ValueError("Unavailable or out-of-range shape key " + name)
        k.value = 0
    return obj, {name: keys.key_blocks[name] for name in names}


def prepare(meshes, opts, motion, info, index):
    import bpy
    frames = opts.get("frames", [])
    rows = opts.get("sweep", [])
    if "before" in opts:
        rows = [opts[("before", "after")[index]]]
    pose = motion_source(motion, frames, info) if frames else None
    controlled = controls(meshes, rows, opts.get("mesh"))
    if controlled:
        obj, keys = controlled
        info["control_owner"] = obj.name
        info["controls"] = sorted(keys)
        # Explicit sweeps are relative to the named keys at zero.
        info["reference"] = "selected controls zeroed"
    bpy.context.view_layer.update()

    def samples():
        for i in range(len(frames) or len(rows) or 1):
            if pose:
                pose(frames[i])
            if controlled:
                for name, key in keys.items():
                    key.value = rows[i].get(name, 0.)
            bpy.context.view_layer.update()
            if controlled and any(abs(k.value - rows[i].get(n, 0.)) > 1e-5 for n, k in keys.items()):
                raise ValueError("Requested control value changed during evaluation")
            yield f"frame {frames[i]}" if frames else f"pose {i + 1}"
    return samples()


def run(job, request):
    kind = request["kind"]
    if kind not in characters.TOOLS:
        raise ValueError("Unknown character job")
    inputs = request["inputs"]
    count = 1 + int(kind == "render_comparison") + int(request["external_motion"])
    if len(inputs) != count:
        raise ValueError("Incorrect input count")
    paths = []
    for entry in inputs:
        if not re.fullmatch(r"input-[0-2]\.(fbx|blend)", entry["file"]):
            raise ValueError("Unexpected snapshot name")
        path = (job / entry["file"]).resolve(strict=True)
        if path.parent != job or artifact(path) != entry:
            raise ValueError("Input snapshot mismatch")
        paths.append(path)
    if request.get("bpy_site"):
        sys.path.insert(0, request["bpy_site"])
    import bpy
    if not bpy.app.background:
        raise RuntimeError("Only headless character jobs are supported")
    if __package__:
        from . import character_geometry, character_render, character_rig
    else:
        import character_geometry
        import character_render
        import character_rig

    opts = request["options"]
    motion = paths.pop() if request["external_motion"] else None
    metadata = [{} for _ in paths]

    def load(index):
        meshes = load_model(paths[index])
        samples = prepare(meshes, opts, motion, metadata[index], index)
        return meshes, samples

    if kind == "render_comparison":
        result = character_render.render_comparison(load, opts, job)
    elif kind == "render_motion_test":
        result = character_render.render_motion_test(load, opts, job)
    else:
        meshes, samples = load(0)
        if kind == "inspect_rig":
            result = character_rig.inspect_rig(meshes, opts)
        elif kind == "audit_fbx_roundtrip":
            result = character_rig.audit_fbx_roundtrip(meshes, opts, job / "roundtrip.fbx", load_model)
        else:
            audit = {"audit_deformation": character_geometry.audit_deformation,
                     "audit_intersections": character_geometry.audit_intersections,
                     "inspect_expression": character_geometry.inspect_expression}[kind]
            if kind == "inspect_expression":
                opts["mesh"] = metadata[0]["control_owner"]
            result = audit(meshes, samples, opts)
    report = {"schema": characters.SCHEMA, "kind": kind, "status": result["status"],
              "inputs": inputs, "measurements": result, "sampling": metadata,
              "blender": bpy.app.version_string,
              "outputs": [artifact(job / name) for name in characters.OUTPUTS.get(kind, ())]}
    (job / "report.json").write_text(json.dumps(report, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    request_file = Path(sys.argv[-1]).resolve(strict=True)
    try:
        run(request_file.parent, json.loads(request_file.read_text(encoding="utf-8")))
    except Exception as exc:
        (request_file.parent / "diagnostic.json").write_text(
            json.dumps({"detail": str(exc)[:512]}), encoding="utf-8")
        raise
