# SPDX-License-Identifier: GPL-3.0-or-later
"""Reproducible studio shots from the character worker's isolated, evaluated meshes.

The loader is replayed to measure the whole take before locking the camera. The
studio receives posed geometry, never a source camera, light, compositor or world.
"""
from contextlib import contextmanager
from array import array
import hashlib
import math
import os
from pathlib import Path
import subprocess
import tempfile

import bpy
from mathutils import Vector


def _camera_axes(yaw):
    a = math.radians(yaw)
    return Vector((math.cos(a), math.sin(a), 0)), Vector((math.sin(a), -math.cos(a), 0)), Vector((0, 0, 1))


def _project(point, axes):
    return Vector(tuple(point.dot(axis) for axis in axes))


def _geometry_hash(meshes):
    """A PNG can contain different render times or sampling noise for a still pose."""
    digest = hashlib.sha256()
    for obj in meshes:
        values = array("f", [0.0]) * (len(obj.data.vertices) * 3)
        obj.data.vertices.foreach_get("co", values)
        digest.update(len(values).to_bytes(8, "little"))
        digest.update(array("f", (v for row in obj.matrix_world for v in row)))
        digest.update(values)
    return digest.digest()


def _frames(load, index, motion):
    meshes, samples = load(index)
    if not meshes:
        raise ValueError("Rendering requires at least one mesh")
    for i, label in enumerate(samples):
        if i >= 240:
            raise ValueError("Motion is limited to 240 frames")
        bpy.context.view_layer.update()
        graph = bpy.context.evaluated_depsgraph_get()
        yield str(label), [obj.evaluated_get(graph) for obj in meshes], graph
        if not motion:
            return


def _measure(load, indices, options, motion=False):
    """Project all posed bounds into the same orthographic camera basis."""
    axes = _camera_axes(options["yaw"])
    low, high = [float("inf")] * 3, [float("-inf")] * 3
    labels = []
    for index in indices:
        for label, meshes, _ in _frames(load, index, motion):
            labels.append(label)
            for obj in meshes:
                if not len(obj.data.polygons):
                    continue
                for corner in obj.bound_box:
                    point = _project(obj.matrix_world @ Vector(corner), axes)
                    for axis, x in enumerate(point):
                        if not math.isfinite(x):
                            raise ValueError("Invalid evaluated mesh bounds")
                        low[axis], high[axis] = min(low[axis], x), max(high[axis], x)
    if not all(math.isfinite(x) for x in low):
        raise ValueError("No visible polygon bounds")
    if len(labels) < 2:
        raise ValueError("A comparison needs two poses and a motion test needs at least two frames")
    origin = sum((a * ((lo + hi) / 2) for a, lo, hi in zip(axes, low, high)), Vector((0, 0, 0)))
    center = Vector(options["center"]) if options["center"] else origin
    cx, cy, cz = _project(center, axes)
    aspect = options["width"] / options["height"]
    span = options["span"] or 2.14 * max(cx - low[0], high[0] - cx,
                                          (cz - low[2]) * aspect, (high[2] - cz) * aspect)
    if not math.isfinite(span) or span <= 1e-7:
        raise ValueError("Projected mesh is too small to frame")
    depth = max(cy - low[1], high[1] - cy)
    return labels, {"center": list(center), "span": span, "yaw": options["yaw"],
                    "distance": depth + 3 * span, "type": "ORTHO"}


def _studio(options, framing):
    scene = bpy.data.scenes.new("Character studio")
    r = scene.render
    r.engine = "CYCLES"
    r.threads_mode, r.threads = "FIXED", options["threads"]
    r.use_compositing = r.use_sequencer = r.use_motion_blur = False
    scene.cycles.device = "CPU"
    scene.cycles.samples = options["samples"]
    scene.cycles.max_bounces = 3
    scene.cycles.seed = 27
    scene.cycles.use_animated_seed = False
    scene.cycles.use_denoising = True
    r.resolution_x, r.resolution_y, r.resolution_percentage = options["width"], options["height"], 100
    r.image_settings.file_format, r.image_settings.color_mode, r.image_settings.color_depth = "PNG", "RGB", "8"
    r.image_settings.compression = 12
    r.use_stamp = False
    scene.view_settings.view_transform = "AgX"
    scene.view_settings.look = "AgX - Medium High Contrast"
    scene.world = bpy.data.worlds.new("Studio background")
    scene.world.color = (0.064, 0.076, 0.115)
    center = Vector(framing["center"])
    width, distance = framing["span"], framing["distance"]
    right, front, up = _camera_axes(framing["yaw"])

    def add(data, offset):
        obj = bpy.data.objects.new(data.name, data)
        scene.collection.objects.link(obj)
        obj.location = center + offset
        obj.rotation_euler = (-offset).to_track_quat("-Z", "Y").to_euler()
        return obj

    camera = bpy.data.cameras.new("Matched camera")
    camera.type = "ORTHO"
    camera.sensor_fit = "HORIZONTAL"
    camera.ortho_scale = width
    camera.clip_start, camera.clip_end = max(0.000001, width * 0.0001), distance * 3
    scene.camera = add(camera, front * distance)
    # Area and power scale together so centimeter and meter scenes have equal exposure.
    scale = max(width, width * options["height"] / options["width"])
    for name, x, y, z, color, power, size in (
        ("Key", -0.95, 1.4, 1.2, (1, 0.88, 0.80), 110, 1.4),
        ("Fill", 1.0, 1.5, 0.35, (0.72, 0.83, 1), 55, 1.8),
        ("Rim", 0.65, -0.8, 1, (0.83, 0.76, 1), 96, 1.1),
    ):
        lamp = bpy.data.lights.new(name, "AREA")
        lamp.color, lamp.shape, lamp.size, lamp.energy = color, "DISK", scale * size, power * scale ** 2
        add(lamp, scale * (x * right + y * front + z * up))
    return scene


def _shot(scene, evaluated, graph, path):
    """Freeze only the sampled mesh geometry into this separate render scene."""
    copies = []
    try:
        for mesh in evaluated:
            data = bpy.data.meshes.new_from_object(mesh, depsgraph=graph, preserve_all_data_layers=True)
            obj = bpy.data.objects.new("Sample", data)
            copies.append((obj, data))
            scene.collection.objects.link(obj)
            obj.matrix_world = mesh.matrix_world
            for i, slot in enumerate(mesh.material_slots):
                if slot.link == "OBJECT":
                    obj.material_slots[i].material = slot.material
        scene.render.filepath = str(path)
        if "FINISHED" not in bpy.ops.render.render(scene=scene.name, write_still=True):
            raise RuntimeError("Studio render did not finish")
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError("Missing rendered frame")
    finally:
        for obj, data in copies:
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.meshes.remove(data)


def _report(options, framing, labels):
    return {"status": "passed", "width": options["width"], "height": options["height"],
            "camera": framing, "sample_labels": labels, "renderer": "Cycles CPU",
            "samples_per_pixel": options["samples"], "blender": bpy.app.version_string,
            "limits": ["Evaluated meshes under studio lighting. Source scene effects are excluded.",
                       "Compare visually. A rendered pose alone does not certify animation or collision quality."]}


def render_comparison(load, options, folder):
    paths = [folder / "before.png", folder / "after.png"]
    if any(p.exists() for p in paths):
        raise FileExistsError("Comparison outputs already exist")
    labels, framing = _measure(load, (0, 1), options)
    for index, path in enumerate(paths):
        label, meshes, graph = next(_frames(load, index, False))
        if label != labels[index]:
            raise ValueError("The comparison pose changed on replay")
        _shot(_studio(options, framing), meshes, graph, path)
    return _report(options, framing, labels)


def _ffmpeg():
    """Use only the wheel's own binary, never its PATH or override fallbacks."""
    try:
        import imageio_ffmpeg
        from imageio_ffmpeg._definitions import FNAME_PER_PLATFORM, get_platform
        directory = Path(imageio_ffmpeg.__file__).resolve().parent / "binaries"
        binary = directory / FNAME_PER_PLATFORM[get_platform()]
        if binary.is_file() and binary.resolve().parent == directory:
            return binary
    except (ImportError, KeyError, OSError):
        pass
    raise ValueError("Motion encoding needs the bundled imageio-ffmpeg wheel in the worker runtime. "
                     "Use the Python/bpy route with that wheel, or render a still comparison.")


def _encoder_env():
    # Do not inherit an FFREPORT setting that writes debug logs outside the job.
    return {k: v for k, v in os.environ.items() if k.upper() != "FFREPORT"}


@contextmanager
def _encoder(ffmpeg, path, fps, threads):
    args = [str(ffmpeg), "-nostdin", "-hide_banner", "-loglevel", "error", "-n",
            "-threads", str(threads), "-f", "image2pipe", "-framerate", str(fps),
            "-c:v", "png", "-i", "pipe:0", "-an", "-filter_threads", str(threads),
            "-vf", "scale=out_color_matrix=bt709", "-pix_fmt", "yuv420p",
            "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
            "-c:v", "libx264", "-threads", str(threads), "-crf", "16", "-preset", "fast",
            "-movflags", "+faststart", str(path)]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, env=_encoder_env()) as child:
        try:
            yield child.stdin
            child.stdin.close()
            if child.wait(timeout=60):
                raise RuntimeError("FFmpeg could not encode the motion sample")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


def _verify_movie(ffmpeg, path, count, options):
    threads = options["threads"]
    command = [str(ffmpeg), "-nostdin", "-loglevel", "error", "-xerror", "-threads", str(threads),
               "-i", str(path), "-an", "-threads", str(threads), "-f", "framemd5", "pipe:1"]
    frames = subprocess.run(command, check=True, stdout=subprocess.PIPE, timeout=60,
                            env=_encoder_env()).stdout.splitlines()
    dimensions = "#dimensions 0: {width}x{height}".format(**options)
    time_base = "#tb 0: 1/{fps}".format(**options)
    if dimensions.encode() not in frames or time_base.encode() not in frames:
        raise RuntimeError("Decoded dimensions or frame rate differ from the requested clip")
    hashes = [line.rsplit(b",", 1)[-1].strip() for line in frames if line.startswith(b"0,")]
    if len(hashes) != count:
        raise RuntimeError("Decoded frame count differs from the motion sample")
    return len(set(hashes))


def render_motion_test(load, options, folder):
    if options["width"] % 2 or options["height"] % 2:
        raise ValueError("H.264 requires even width and height")
    ffmpeg = _ffmpeg()
    out, preview = folder / "motion.mp4", folder / "preview.png"
    if out.exists() or preview.exists():
        raise FileExistsError("Motion outputs already exist")
    labels, framing = _measure(load, (0,), options, motion=True)
    frames = _frames(load, 0, True)
    unique = set()
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        path = Path(scratch) / "frame.png"
        clip = Path(scratch) / "encoded.mp4"
        with _encoder(ffmpeg, clip, options["fps"], options["threads"]) as pipe:
            rendered = 0
            for i, (label, meshes, graph) in enumerate(frames):
                if i >= len(labels) or label != labels[i]:
                    raise ValueError("Motion samples changed on replay")
                if i == 0:
                    scene = _studio(options, framing)
                unique.add(_geometry_hash(meshes))
                if path.exists():
                    path.unlink()
                _shot(scene, meshes, graph, path)
                png = path.read_bytes()
                if i == 0:
                    preview.write_bytes(png)
                pipe.write(png)
                rendered += 1
            if rendered != len(labels):
                raise ValueError("Missing samples on motion replay")
        decoded = _verify_movie(ffmpeg, clip, rendered, options)
        clip.rename(out)
    result = _report(options, framing, labels)
    result.update(fps=options["fps"], frames=rendered, duration_seconds=rendered / options["fps"],
                  distinct_poses=len(unique), distinct_decoded_frames=decoded, codec="H.264", encoder=ffmpeg.name)
    if len(unique) == 1 or decoded == 1:
        result["status"] = "review"
        result["limits"].append("No change in sampled vertices/transforms or in decoded frames. Check the action and camera.")
    return result
