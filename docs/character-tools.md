# Local character tools

The [MCP companion](MCP.md) adds seven tools when the operator sets `character_roots` to a nonempty list. Omit the field or use `[]` to retain the 14 native tools alone. Nothing here modifies a live Blender scene, exports a game character, publishes files or changes the original model.

## Configure a private workspace

Add these fields to the companion JSON, using your own absolute paths.

```json
{
  "character_roots": ["C:/Studio/ApprovedRigs", "C:/Studio/ApprovedTakes"],
  "character_job_root": "C:/Studio/PrivateJobs"
}
```

Keep the existing runtime, add-on, native `read_roots` and `job_root` settings. Character files are eligible only under the character roots, even if a wider directory is configured for native tools. The optional `character_job_root` defaults to the ordinary job directory. Choose a private folder outside source trees, cloud sync and Git. Reconnect the client and check `server_info` for all 30 tools (23 native and seven character tools) and the intended paths.

Use trusted, local, self-contained inputs. A fresh background Blender process appends objects from packed .blend files or imports embedded-media .fbx files. The worker uses a factory scene, automatic script execution disabled, and a separate studio camera and lights. The importer substitutes local placeholders for external FBX textures, then requires embedded image data. Apply other modifiers, bake drivers and NLA, pack single-file images and make linked assets local. Blender can resolve dependencies as it reads a file. The checks cannot isolate untrusted input from the host.

The tested runtime is Python 3.13 with bpy 5.1.2 and NumPy. Movie rendering also needs the executable bundled in the worker's `imageio-ffmpeg` wheel. A missing encoder fails just that call. No job downloads dependencies. The server uses the configured thread count, serialized job lock and deadline.

## Choose the evidence

| Tool | What to pass | What to check |
| --- | --- | --- |
| `inspect_rig` | `path` | Mesh and armature names, joints, connected components, weights, material and UV slots, embedded texture hashes and relative controls. Long lists show samples. |
| `audit_fbx_roundtrip` | `path`, optional `tolerance_mm` (0.05) | A static `roundtrip.fbx` is exported and imported again. Compare rest geometry, mesh order within each object, joint origins and rotations, parentage, weights, material assignments, texture content, UVs and shape deltas. It excludes animation, shader equivalence and bone lengths. |
| `audit_deformation` | `path`, `settings` with frames or a sweep | Counts degenerate triangles in the reference once, then flags area below 1% of the original, reversed normals and edges stretching beyond `stretch_limit` (2 by default). Bent limbs can turn a face through 90° legitimately. |
| `audit_intersections` | `path`, `pairs`, optional `settings` | Test one to eight distinct mesh pairs, such as `[["Pendant", "Body"]]`. Read the peak sample and triangle examples. Surface overlap tests can miss containment, coplanar contact and motion between samples. |
| `inspect_expression` | `path`, `sweep`, optional `mesh`, `regions`, `tolerance_mm` (0.05) | At a fixed pose, count moving vertices and measure travel. Optional vertex groups test spill, left/right travel and eyelid gaps. Without groups, those measurements are unavailable. |
| `render_comparison` | `before_path`, `after_path`, optional `settings` | Two PNGs with the same framing and lights. Supply the same path twice to isolate a control. Both views share one snapshot in that case. |
| `render_motion_test` | `path`, `settings` with 2–240 samples | A silent H.264 `motion.mp4` and first-frame `preview.png`. The worker decodes the output to check dimensions, rate, frame count and variety. A still pose or repeated single decoded image triggers review. |

## Drive a pose

A sweep is an ordered list of relative shape-key maps. Values must fall within the slider range and 0–1. Use up to 16 distinct controls. All named controls must belong to one mesh. If needed, name that mesh with `mesh`. The reference zeros the named controls and each step zeros omitted members of the sweep. Other controls keep their original defaults. Whole-body deformation still includes neighboring meshes.

For example, these are arguments for `inspect_expression`. Substitute actual names from the rig. Remove `regions` if the mask groups do not exist.

```json
{
  "path": "C:/Studio/ApprovedRigs/Actor.blend",
  "mesh": "Portrait",
  "sweep": [{}, {"Look toward +X": 0.5}, {"Look toward +X": 1}, {}],
  "regions": {"allowed": "Eyes", "left_eye": "Iris.L", "right_eye": "Iris.R"}
}
```

For eyelids, pair `upper_lid_left` with `lower_lid_left`, or use the right equivalents. Eyelid centroid distance approximates closure. The check compares both displacement vectors and travel distances. A mismatch may reflect intentional convergence. These centroid checks cannot establish a gaze target. Check a matched close-up with these `render_comparison` settings.

```json
{
  "before": {"Look toward +X": 0},
  "after": {"Look toward +X": 0.8},
  "width": 640, "height": 432, "samples": 6,
  "center": [0, -0.06, 1.58], "span": 0.215, "yaw": 0
}
```

The camera faces the model from negative Y at zero yaw. Yaw is in degrees. Center and horizontal span use world coordinates. Omit them for automatic framing across all samples. The fresh scene assumes one meter per unit. For .blend files, original project unit and timing metadata stay with the source scene. Supply assets at meter scale.

## Play a take

Use strictly increasing integer `frames` for an embedded active action or add a skeleton-only `motion_path` for an unanimated character. The external source needs one armature with matching bone names and parents. The worker transfers relative rotations and root translation, retaining target bone lengths. This requires compatible rest axes and scale. For comparisons use one `frame` instead of `frames`. Reports include the selected action and matched bone count for external takes.

```json
{
  "path": "C:/Studio/ApprovedRigs/Actor.fbx",
  "settings": {
    "motion_path": "C:/Studio/ApprovedTakes/Gesture.fbx",
    "frames": [26, 27, 28, 29, 30, 31],
    "sweep": [{}, {}, {"Blink": 0.4}, {"Blink": 1}, {"Blink": 0.4}, {}],
    "fps": 30, "width": 320, "height": 240, "samples": 3
  }
}
```

FBX is sampled on a 30 fps scene. Each requested frame or sweep entry contributes one output frame. Use consecutive frames at 30 fps for normal speed. Skipped frame numbers compress time. Select one sweep row per frame when combining the two.

## Read a result

A top-level `status` of `passed` means the job finished and its receipt matched the files. Always read `character.status`, `character.measurements`, and `character.sampling`. A `review` verdict can identify an existing problem, an intentional contact or an inconclusive test. A rejected request, timeout or invalid receipt provides no verified output.

Inputs are limited to 64 MiB each and 128 meshes with a combined million vertices. Numerical audits also cap evaluated triangles and contact work. Use even dimensions from 64 to 1920 pixels and 1–64 samples per pixel. The product of dimensions, frame count and samples may not exceed one billion. Start small to stay within the configured wall-clock timeout.

Each unique job folder retains private input copies, request, logs, reports and verified products. Identical inputs within one job share a copy. The host checks original and snapshot hashes on successful jobs and verifies every declared product. Keep the receipt and hashes with the reviewed take. Replaying requires the same source files, compatible runtime and settings.

Run host tests from the repository root with `python -B -m unittest discover -s tests -p test_character_jobs.py`. Use a disposable Python process with bpy for `python -B -m unittest discover -s mcp_server -p "test_character*.py"`. The second suite clears the factory scene between fixtures.
