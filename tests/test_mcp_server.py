# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the optional MCP companion; SDK/Blender are not required."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sith_mcp_test", ROOT / "mcp_server" / "server.py")
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

# Synthetic two-part character (JK units): a lower box under node 0 and an upper box under node 1
# that overlap by 2 * O at the seat between them. Hand-written text, not the add-on's writer.
R, D, H, O = 0.01, 0.012, 0.02, 0.001


def box(lo, hi):
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    corners = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
               (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    return corners, [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]


def grid(size):
    """size x size vertices and (size - 1)^2 quads in one flat mesh."""
    vertices = [(0.01 * x, 0.01 * y, 0.0) for y in range(size) for x in range(size)]
    quads = [(r * size + c, r * size + c + 1, (r + 1) * size + c + 1, (r + 1) * size + c)
             for r in range(size - 1) for c in range(size - 1)]
    return vertices, quads


def model_text(meshes, nodes, geosets=1):
    """meshes: [(name, vertices, polygons)]; nodes: [(name, parent, mesh, position)] -> 3DO 2.1 text.

    ``geosets`` writes that many identical geosets of the meshes."""
    lines = ["# Synthetic test model", "SECTION: HEADER", "3DO 2.1", "SECTION: MODELRESOURCE", "MATERIALS 0",
             "SECTION: GEOMETRYDEF", "RADIUS 1", "INSERT OFFSET 0 0 0", f"GEOSETS {geosets}"]
    for geoset in range(geosets):
        lines += [f"GEOSET {geoset}", f"MESHES {len(meshes)}"]
        for m, (name, vertices, polygons) in enumerate(meshes):
            lines += [f"MESH {m}", f"NAME {name}", "RADIUS 1", "GEOMETRYMODE 4", "LIGHTINGMODE 3", "TEXTUREMODE 3",
                      f"VERTICES {len(vertices)}"]
            lines += [f"{i}: {x!r} {y!r} {z!r} 0" for i, (x, y, z) in enumerate(vertices)]
            lines += ["TEXTURE VERTICES 1", "0: 0 0", "VERTEX NORMALS"] + [f"{i}: 0 0 1" for i in range(len(vertices))]
            lines += [f"FACES {len(polygons)}"]
            lines += [f"{i}: -1 0 4 3 3 0 {len(p)} " + " ".join(f"{v},0" for v in p) for i, p in enumerate(polygons)]
            lines += ["FACE NORMALS"] + [f"{i}: 0 0 1" for i in range(len(polygons))]
    lines += ["SECTION: HIERARCHYDEF", f"HIERARCHY NODES {len(nodes)}"]
    for i, (name, parent, mesh, (x, y, z)) in enumerate(nodes):
        children = [j for j, node in enumerate(nodes) if node[1] == i]
        siblings = [j for j, node in enumerate(nodes) if node[1] == parent and j > i]
        lines.append(f"{i}: 0x0 0x0 {mesh} {parent} {children[0] if children else -1} {siblings[0] if siblings else -1} "
                     f"{len(children)} {x!r} {y!r} {z!r} 0 0 0 0 0 0 {name}")
    return "\n".join(lines) + "\n"


def two_boxes():
    return model_text([("lower", *box((-R, -D, -H), (R, D, O))), ("upper", *box((-R, -D, -O), (R, D, H)))],
                      [("hip", -1, 0, (0, 0, 0)), ("torso", 0, 1, (0, 0, 0))])


def tube(z0, z1, sides=8, radius=R):
    """An open tube along z: two rings of ``sides`` vertices and the quads between them, facing out. No end faces."""
    import math
    ring = [(radius * math.cos(2 * math.pi * i / sides), radius * math.sin(2 * math.pi * i / sides)) for i in range(sides)]
    vertices = [(x, y, z0) for x, y in ring] + [(x, y, z1) for x, y in ring]
    return vertices, [(i, (i + 1) % sides, sides + (i + 1) % sides, sides + i) for i in range(sides)]


def two_tubes():
    """A thigh and a calf that are open tubes meeting in one ring at z = 0: eight shared edges, both ends open."""
    return model_text([("thigh", *tube(0.0, 4 * H)), ("calf", *tube(-4 * H, 0.0))],
                      [("thigh", -1, 0, (0, 0, 0)), ("calf", 0, 1, (0, 0, 0))])


def key_text(tracks, joints=2, frames=10):
    """tracks: [(node, [(frame, (x, y, z))])] -> text KEY with position-only entries."""
    lines = ["# Synthetic test KEY", "SECTION: HEADER", "FLAGS 0x0", "TYPE 0x0", f"FRAMES {frames}", "FPS 15",
             f"JOINTS {joints}", "SECTION: KEYFRAME NODES", f"NODES {len(tracks)}"]
    for node, entries in tracks:
        lines += [f"NODE {node}", f"MESH NAME n{node}", f"ENTRIES {len(entries)}"]
        lines += [f"{k}: {frame!r} 0x0 {x!r} {y!r} {z!r} 0 0 0\n   0 0 0 0 0 0"
                  for k, (frame, (x, y, z)) in enumerate(entries)]
    return "\n".join(lines) + "\n"


def lift_key(lift, start=2):
    """The upper box seated until ``start``, then lifted by ``lift`` along +z."""
    return key_text([(0, [(0, (0, 0, 0))]), (1, [(0, (0, 0, 0)), (start, (0, 0, lift))])])


def end_lift_key(lift, node=1, frames=10):
    """``node`` on its seat at every whole frame, then moved ``lift`` along +z over the last interval.

    The last entry sits at ``FRAMES - 1`` and its delta carries the move, so only a sample at
    ``FRAMES`` itself shows it: the pose a KEY that holds at its end stops on.
    """
    lines = ["# Synthetic test KEY", "SECTION: HEADER", "FLAGS 0x0", "TYPE 0x0", f"FRAMES {frames}", "FPS 15",
             "JOINTS 2", "SECTION: KEYFRAME NODES", "NODES 2"]
    for index in (0, 1):
        rate = lift if index == node else 0.0
        lines += [f"NODE {index}", f"MESH NAME n{index}", "ENTRIES 2", "0: 0 0x0 0 0 0 0 0 0\n   0 0 0 0 0 0",
                  f"1: {frames - 1} 0x1 0 0 0 0 0 0\n   0 0 {rate!r} 0 0 0"]
    return "\n".join(lines) + "\n"


# The slot-ownership fixtures: the KEYs' own rig, and a model that hangs its torso from an extra slot.
OWNER_RIG = [("root", -1, -1, (0, 0, 0)), ("hip", 0, 0, (0, 0, 0)), ("torso", 0, 1, (0, 0, 0))]
PICKER_RIG = [("root", -1, -1, (0, 0, 0)), ("hip", 0, 0, (0, 0, 0)), ("torso", 3, 1, (0, 0, 0)),
              ("carrier", 0, -1, (0, 0, 0))]


def rig_text(nodes):
    return model_text([("lower", *box((-R, -D, -H), (R, D, O))), ("upper", *box((-R, -D, -O), (R, D, H)))], nodes)


def slot_key(slot, offset):
    """One track on ``slot`` that holds its node ``offset`` along +x from the origin."""
    return key_text([(slot, [(0, (offset, 0, 0))])], joints=slot + 1)


def gob_bytes(members):
    """A JK/MotS version 20 GOB of (internal name, payload) members."""
    data, index = bytearray(), bytearray()
    for name, payload in members:
        index += struct.pack("<II128s", 12 + len(data), len(payload), name.encode())
        data += payload
    return struct.pack("<4sII", b"GOB ", 20, 12 + len(data)) + bytes(data) + struct.pack("<I", len(members)) + bytes(index)


# Kyle's layout, which the KEY reseat pass needs: the hip and the torso's carrier hang from the
# root, the torso from the carrier, the thighs from the hip, and the eight seated joints above the
# torso. The root carries one box so that the model has geometry.
KYLE = [("$$$dummy", -1, 0, (0, 0, 0)), ("$$$dummy", 0, -1, (0, 0, 0.01)), ("k_hip", 0, -1, (0, 0, -0.01)),
        ("k_torso", 1, -1, (0, 0, 0.006)), ("k_lthigh", 2, -1, (-0.008, 0, -0.001)),
        ("k_rthigh", 2, -1, (0.008, 0, -0.001)), ("k_lshouldr", 3, -1, (-0.02, 0, 0.036)),
        ("k_lforearm", 6, -1, (-0.011, 0, -0.033)), ("k_lhand", 7, -1, (-0.002, 0, -0.028)),
        ("k_rshouldr", 3, -1, (0.02, 0, 0.036)), ("k_rforearm", 9, -1, (0.011, 0, -0.033)),
        ("k_rhand", 10, -1, (0.002, 0, -0.028)), ("k_neck", 3, -1, (0, 0, 0.044)), ("k_head", 12, -1, (0, 0, 0.006))]
HIP, THIGHS = 2, (4, 5)


def kyle_model():
    return model_text([("box", *box((-R, -D, -H), (R, D, O)))], KYLE)


def kyle_key(drop, frames=4):
    """Every joint at its rest position, except that the hip sits ``drop`` low and both thighs push up
    into it by as much: the fault of the stock saber KEYs. The legs stay where they were."""
    tracks = []
    for index, (_, _, _, (x, y, z)) in enumerate(KYLE):
        z += -drop if index == HIP else drop if index in THIGHS else 0
        tracks.append((index, [(0, (x, y, z))]))
    return key_text(tracks, joints=len(KYLE), frames=frames)


# A stand-in for the audit worker: it writes one file into job/reseated and lists it, or lists
# something else, so that the server's own checks of written files can be tested.
FORGED_WORKER = '''
import hashlib, json, sys
from pathlib import Path
request = json.loads(Path(sys.argv[1]).read_text())
case, outside = sys.argv[2], Path(sys.argv[3])
job = Path(request["result"]).parent
folder = job / "reseated"
folder.mkdir()
written = folder / "a.key"
written.write_text("reseated")

def record(path, name=None):
    data = Path(path).read_bytes()
    return {"name": name or Path(path).name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

outputs = [record(written)]
if case == "outside":
    outputs = [record(outside, str(outside))]
elif case == "other_job_file":
    outputs = [record(job / "input.3do", "../input.3do")]
elif case == "hash":
    outputs[0]["sha256"] = "0" * 64
elif case == "size":
    outputs[0]["size"] += 1
elif case == "unlisted":
    (folder / "b.key").write_text("not listed")
elif case == "twice":
    outputs.append(record(written))
elif case == "not_a_list":
    outputs = {"a.key": outputs[0]}
status = {"reseat": "reseated", "budget": "within_limits"}[request["kind"]]
Path(request["report"]).write_text("{}")
Path(request["result"]).write_text(json.dumps({"schema": "blender-sith-mcp-audit-v1", "kind": request["kind"],
                                                request["kind"]: {"status": status}, "outputs": outputs}))
'''


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sith-mcp-test-")
        self.root = Path(self.temp.name).resolve()
        self.read = self.root / "inputs"
        self.read.mkdir()
        self.input = self.read / "sample.3do"
        self.input.write_text("not a model", encoding="utf-8")
        addon = self.root / "checkout-source" / "sith"
        addon.mkdir(parents=True)
        (addon.parent / "LICENSE").write_text("fixture")
        (addon / "blender_manifest.toml").write_text('id = "sith"\nversion = "0.0.7"\n')
        (addon / "__init__.py").write_text("# minimal trusted unit-test addon\n", encoding="utf-8")
        self.config = {"python": str(Path(sys.executable).resolve()), "read_roots": [str(self.read)],
                       "addon": str(addon), "job_root": str(self.root / "jobs"), "timeout": 30}
        self.service = server.Service(self.config)

    def tearDown(self):
        self.temp.cleanup()

    def test_mat_folder_budget_is_configured_separately(self):
        mib = 1 << 20
        self.assertEqual(self.service.info()["mat_folder_limits"]["bytes"], 64 * mib)
        for invalid in (0, True, 129, 1.5, "128", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "mat_folder_mib"):
                server.Service({**self.config, "mat_folder_mib": invalid})
        large = server.Service({**self.config, "mat_folder_mib": 128})
        info = large.info()
        self.assertEqual(info["mat_folder_limits"]["bytes"], 128 * mib)
        for key in ("input_limit_bytes", "key_folder_limits", "job_input_limit_bytes"):
            self.assertEqual(info[key], self.service.info()[key])
        # Inspect sizes only. Do not allocate or stage a large texture in this test.
        with (self.read / "base.mat").open("wb") as f:
            f.truncate(64 * mib)
        (self.read / "detail.mat").write_bytes(b"x")
        with self.assertRaisesRegex(ValueError, "64 MiB folder"):
            self.service.mat_folder(str(self.read))
        self.assertEqual(len(large.mat_folder(str(self.read))["files"]), 2)
        with (self.read / "base.mat").open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "per-file"):
            large.mat_folder(str(self.read))

    def test_material_snapshots_enforce_actual_size(self):
        service = server.Service({**self.config, "mat_folder_mib": 1})
        mat = self.read / "base.mat"
        mat.write_bytes(b"x" * (1 << 20))
        listing = service.mat_folder(str(self.read))
        manifest, _ = service.snapshot_keys(listing, self.root / "fits", materials=True)
        self.assertEqual(manifest["bytes"], 1 << 20)
        with mat.open("ab") as f:
            f.write(b"x")
        with self.assertRaisesRegex(ValueError, "MAT folder grew beyond the 1 MiB"):
            service.snapshot_keys(listing, self.root / "grown", materials=True)
        with self.assertRaisesRegex(ValueError, "1 MiB folder"):
            service.mat_folder(str(self.read))

    def test_native_surface_budget_counts_polygons_before_conversion(self):
        from types import SimpleNamespace
        worker = server.load_helper("sith_worker", ROOT / "mcp_server" / "worker.py")
        geo = SimpleNamespace(meshes=[SimpleNamespace(faces=[
            SimpleNamespace(vertexIdxs=range(n)) for n in (2, 3, 4, 5)])])
        self.assertEqual(worker.geoset_topology(1, geo), {"index": 1, "meshes": 1, "triangles": 1, "quads": 1,
                         "ngons": 1, "fewer_than_three_corners": 1, "triangle_equivalents": 6})

    def test_info_does_not_launch_runtime(self):
        info = self.service.info()
        self.assertEqual(info["transport"], "stdio")
        self.assertEqual(len(info["tools"]), 23)
        self.assertCountEqual(info["tools"], [
            "server_info", "inspect_motion_routes", "inspect_3do", "audit_model_key", "convert_3do_to_blend",
            "run_regression", "build_extension", "audit_budget", "audit_segmentation", "audit_articulation",
            "audit_ground", "lint_keys", "audit_track_slots", "audit_slot_ownership", "reseat_keys",
            "audit_mats", "audit_editions", "audit_motion", "audit_hierarchy_links", "close_seams",
            "audit_uv_coverage", "render_material_preview", "bake_rgb565",
        ])
        self.assertIn("No game-runtime compatibility claim", info["limits"])
        self.assertTrue(any("human or a game test" in line for line in info["limits"]))
        self.assertEqual(info["key_folder_limits"], {"files": 512, "bytes": 64 * 1024 * 1024})
        self.assertFalse(list((self.root / "jobs").iterdir()))

    def test_motion_routes_uses_allowlist_and_needs_no_runtime_job(self):
        script = self.read / "routing.cog"
        script.write_text("symbols\nend\ncode\nfire:\nPlayMode(p, 12);\nend\n")
        self.assertEqual(self.service.motion_routes(str(script))["layer_counts"], {"puppet_mode": 1})
        outside = self.root / "outside.cog"
        outside.write_bytes(script.read_bytes())
        with self.assertRaisesRegex(ValueError, "outside"):
            self.service.motion_routes(str(outside))
        self.assertFalse(list(self.service.job_root.iterdir()))

    def test_allowlist_accepts_exact_input(self):
        self.assertEqual(self.service.source(str(self.input)), self.input)

    def test_outside_and_prefix_neighbor_rejected(self):
        other = self.root / "inputs-neighbor"
        other.mkdir()
        path = other / "sample.3do"
        path.write_text("x")
        with self.assertRaisesRegex(ValueError, "outside"):
            self.service.source(str(path))

    def test_traversal_relative_and_wrong_type_rejected(self):
        for path in ("sample.3do", str(self.read / ".." / "inputs" / "sample.3do"), str(self.read)):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.service.source(path)
        text = self.read / "script.py"
        text.write_text("print('x')")
        with self.assertRaisesRegex(ValueError, ".3do"):
            self.service.source(str(text))

    def test_symlink_escape_rejected(self):
        link = self.read / "link.3do"
        try:
            link.symlink_to(self.input)
        except OSError as exc:
            self.skipTest("Host cannot create symlinks: " + str(exc))
        with self.assertRaisesRegex(ValueError, "Symlink"):
            self.service.source(str(link))

    def test_key_is_checked_before_job_creation(self):
        outside = self.root / "outside.key"
        outside.write_text("fixture")
        for key_path, target in ((str(outside), "JKDF2"), (str(self.input), "MOTS"), (str(self.input), "OTHER")):
            with self.subTest(key_path=key_path, target=target), self.assertRaises(ValueError):
                self.service.model_job(str(self.input), False, key_path, target)
        self.assertFalse(list(self.service.job_root.iterdir()))

    @unittest.skipUnless(os.name == "nt", "Windows App Execution Aliases")
    def test_store_exception_only_for_configured_blender_alias(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        folder = self.root / "Microsoft" / "WindowsApps"
        folder.mkdir(parents=True)
        alias = folder / "blender-launcher.exe"
        alias.touch()
        original = Path.lstat
        tag = SimpleNamespace(st_mode=0, st_file_attributes=0x400, st_reparse_tag=0x8000001B)
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}):
            with patch.object(Path, "lstat", lambda p: tag if p == alias else original(p)):
                self.assertEqual(server.checked_path(str(alias), blender_alias=True), alias)
                with self.assertRaisesRegex(ValueError, "Symlink"):
                    server.checked_path(str(alias))
                tag.st_reparse_tag = 0xA000000C  # conventional symlink
                with self.assertRaisesRegex(ValueError, "Symlink"):
                    server.checked_path(str(alias), blender_alias=True)

    def test_installed_layout_cannot_silently_package_server_checkout(self):
        (self.service.addon.parent / "LICENSE").unlink()
        with self.assertRaisesRegex(ValueError, "configured source"):
            self.service.package()

    def test_size_limit(self):
        from unittest.mock import patch
        with patch.object(server, "MAX_INPUT", 4), self.assertRaisesRegex(ValueError, "64 MiB"):
            self.service.source(str(self.input))

    def test_configuration_rejects_unbounded_or_ambiguous_options(self):
        for updates in ({"blender": sys.executable}, {"timeout": float("nan")}, {"timeout": 0},
                        {"timeout": 1801}, {"threads": True}, {"threads": 65}, {"shell": "x"}, {"read_roots": []}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                server.Service({**self.config, **updates})

    def test_job_root_git_ancestor_rejected_at_start_and_runtime(self):
        root = self.root / "checkout"
        root.mkdir()
        (root / ".git").write_text("gitdir: elsewhere")
        with self.assertRaisesRegex(ValueError, "Git"):
            server.Service({**self.config, "job_root": str(root / "outputs")})
        (self.root / "jobs" / ".git").mkdir()
        with self.assertRaisesRegex(ValueError, "Git"):
            with self.service.job("test"):
                pass

    def test_jobs_unique_and_serialized(self):
        with self.service.job("test") as first:
            with self.assertRaisesRegex(RuntimeError, "running"):
                with self.service.job("test"):
                    pass
        with self.service.job("test") as second:
            self.assertNotEqual(first, second)
            self.assertTrue(first.is_dir())

    def test_environment_isolates_and_clears_python_injection(self):
        from unittest.mock import patch
        with self.service.job("test") as job, patch.dict(os.environ, {"PYTHONPATH": "bad", "PYTHONHOME": "bad", "PYTHONOPTIMIZE": "2", "BLENDER_USER_RESOURCES": "ambient resources"}):
            env = self.service.environment(job)
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)
        self.assertNotIn("PYTHONOPTIMIZE", env)
        self.assertFalse("BLENDER_USER_RESOURCES" in env, "Ambient Blender resource override survived")
        self.assertEqual(env["PYTHONNOUSERSITE"], "1")
        self.assertTrue(Path(env["BLENDER_USER_CONFIG"]).is_relative_to(job))

    def test_process_output_is_bounded_and_captured(self):
        from unittest.mock import patch
        # Check truncation without benchmarking the host's external filesystem.
        with patch.object(server, "MAX_LOG", 4096), self.service.job("test") as job:
            result = self.service.execute([sys.executable, "-c", "import sys; sys.stdout.write('x'*8192); sys.stderr.write('err')"], job)
        self.assertEqual(result["status"], "completed")
        self.assertEqual((job / "stdout.log").stat().st_size, 4096)
        self.assertEqual((job / "stderr.log").read_text(), "err")

    def test_timeout_is_failure_with_cleanup_receipt(self):
        with self.service.job("test") as job:
            result = self.service.execute([sys.executable, "-c", "import time; time.sleep(60)"], job, timeout=0.2)
        self.assertEqual(result["status"], "timeout")
        self.assertIs(result["owned_tree_cleanup_succeeded"], True)
        self.assertEqual(json.loads((job / "process.json").read_text())["status"], "timeout")

    def test_nonzero_process_is_not_success(self):
        with self.service.job("test") as job:
            result = self.service.execute([sys.executable, "-c", "raise SystemExit(7)"], job)
        self.assertEqual(result["status"], "process_failed")
        self.assertEqual(result["exit_code"], 7)

    def test_success_exit_without_report_is_not_success(self):
        from unittest.mock import patch
        with patch.object(self.service, "runtime_command", return_value=[sys.executable, "-c", "pass"]):
            result = self.service.model_job(str(self.input), False)
        self.assertEqual(result["status"], "invalid_report")
        self.assertEqual(self.input.read_text(), "not a model")

    def test_blender_command_disables_autoexec(self):
        self.service.route = "blender"
        command = self.service.runtime_command(Path("worker.py"), Path("request.json"))
        self.assertIn("--factory-startup", command)
        self.assertIn("--disable-autoexec", command)
        self.assertIn("--background", command)
        self.assertIn("--offline-mode", command)

    def test_regression_blender_command_uses_offline_mode(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import Mock, patch
        process = Mock(returncode=0)
        process.wait.return_value = 0
        runner_processes = Mock(wraps=subprocess)
        runner_processes.Popen.return_value = process
        with patch.object(server.runner, "subprocess", runner_processes), redirect_stdout(io.StringIO()):
            code = server.runner.main(["--blender", str(Path(sys.executable).resolve()), "--addon", str(self.service.addon),
                                       "--output", str(self.root / "regression-output")])
        # Deliberately no child report: an otherwise successful exit still fails.
        self.assertEqual(code, 1)
        self.assertIn("--offline-mode", runner_processes.Popen.call_args.args[0])

    def package_with_fake_validator(self, validation_status="completed"):
        from unittest.mock import patch
        calls = []

        def execute(command, job, **kwargs):
            calls.append((command, job))
            if "--source-dir" in command:
                output = job / "package"
                output.mkdir()
                archive = output / "sith-test.zip"
                archive.write_bytes(b"synthetic-test-archive")
                (output / "sith-test.receipt.json").write_text(json.dumps({"archive": {
                    "name": archive.name, "sha256": server.runner.digest(archive), "size": archive.stat().st_size}}))
                return {"status": "completed", "exit_code": 0}
            return {"status": validation_status, "exit_code": 0 if validation_status == "completed" else 1}

        with patch.object(self.service, "execute", side_effect=execute):
            return self.service.package(), calls

    def test_build_reads_the_configured_checkout_bytes(self):
        import zipfile
        result = self.service.package()
        self.assertEqual(result["status"], "passed", result)
        with zipfile.ZipFile(result["archive"]["path"]) as archive:
            self.assertEqual(archive.read("__init__.py"), b"# minimal trusted unit-test addon\n")
            self.assertEqual(archive.read("LICENSE"), b"fixture")
            self.assertIn(b'0.0.7', archive.read("blender_manifest.toml"))

    def test_package_python_route_explicitly_skips_official_validator(self):
        result, calls = self.package_with_fake_validator()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["validator"]["status"], "not_run")
        self.assertIn("no configured Blender CLI", result["validator"]["reason"])
        self.assertEqual(len(calls), 1)
        command, _ = calls[0]
        self.assertEqual(command[command.index("--source-dir") + 1], str(self.service.addon.parent))
        self.assertEqual(result["source"], str(self.service.addon))

    def test_package_blender_route_validates_exact_archive_in_isolated_job(self):
        self.service.route = "blender"
        result, calls = self.package_with_fake_validator()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["validator"]["status"], "passed")
        self.assertEqual(len(calls), 2)
        command, validation_job = calls[1]
        self.assertEqual(command[-4:], ["--command", "extension", "validate", result["archive"]["path"]])
        self.assertIn("--offline-mode", command)
        self.assertIn("--disable-autoexec", command)
        self.assertEqual(validation_job.parent, calls[0][1])
        self.assertNotEqual(validation_job, calls[0][1])

    def test_package_validator_failure_cannot_pass(self):
        self.service.route = "blender"
        for status in ("process_failed", "timeout", "launch_failed"):
            with self.subTest(status=status):
                result, _ = self.package_with_fake_validator(status)
                self.assertEqual(result["status"], "validation_failed")
                self.assertEqual(result["validator"]["status"], status)
                self.assertIn("archive", result)

    def test_report_limit(self):
        path = self.root / "report.json"
        path.write_text("[]")
        with self.assertRaises(ValueError):
            server.bounded_json(path)
        path.write_bytes(b" " * (server.MAX_REPORT + 1))
        with self.assertRaises(ValueError):
            server.bounded_json(path)


class AuditInputTests(unittest.TestCase):
    """KEY folders and audit parameters are checked before any job exists."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sith-mcp-audit-input-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.read = self.root / "inputs"
        self.keys = self.read / "key"
        self.keys.mkdir(parents=True)
        for name in ("b.key", "A.key", "c.KEY"):
            (self.keys / name).write_text(lift_key(0.0))
        (self.keys / "notes.txt").write_text("not a KEY")
        (self.keys / "nested").mkdir()
        (self.keys / "nested" / "inner.key").write_text(lift_key(0.0))
        self.model = self.read / "model.3do"
        self.model.write_text(two_boxes())
        self.service = server.Service({"python": str(Path(sys.executable).resolve()), "read_roots": [str(self.read)],
                                       "addon": str(ROOT / "sith"), "job_root": str(self.root / "jobs"), "timeout": 30})

    def assertNoJob(self):
        self.assertFalse(list(self.service.job_root.iterdir()))

    def test_motion_only_accepts_read_only_operations_and_snapshotted_inputs(self):
        outside = self.root / "separate.3do"
        outside.write_text(two_boxes())
        for settings, attachments in [
                ({"operation":"arms"}, None),
                ({"operation":"body","frames":[0],"model":"other.3do"}, None),
                ({"operation":"body","frames":[0],"layers":[{"key":"absent.key"}]}, None),
                ({"operation":"body","frames":list(range(257))}, None),
                ({"operation":"body","frames":[0]}, [{"name":"demo","joint":1,"model_path":str(outside)}])]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.service.audit_motion(str(self.model), str(self.keys), ["A.key"], settings, attachments)
        self.assertNoJob()

    def test_folder_lists_regular_key_files_in_order_and_counts_links(self):
        try:
            (self.keys / "link.key").symlink_to(self.keys / "b.key")
        except OSError as exc:
            self.skipTest("Host cannot create symlinks: " + str(exc))
        listing = self.service.key_folder(str(self.keys))
        self.assertEqual([name for name, _, _ in listing["files"]], ["A.key", "b.key", "c.KEY"])
        self.assertEqual(listing["skipped"], {"links": 1, "not_regular": 0})
        self.assertEqual(listing["files"][0][2], (self.keys / "A.key").stat().st_size)
        subset = self.service.key_folder(str(self.keys), ["C.key", "a.KEY"])
        self.assertEqual([name for name, _, _ in subset["files"]], ["A.key", "c.KEY"])
        self.assertNoJob()

    def test_folder_routes_names_and_case_clashes_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "x.key").write_text(lift_key(0.0))
        cases = [(str(outside), None), (str(self.model), None), (str(self.keys / "missing"), None),
                 ("key", None), (str(self.keys), ["missing.key"]), (str(self.keys), ["nested/inner.key"]),
                 (str(self.keys), ["..\\b.key"]), (str(self.keys), ["b.key", "B.KEY"]), (str(self.keys), []),
                 (str(self.keys), ["notes.txt"]), (str(self.keys), "b.key"), (str(self.read), None)]
        for folder, names in cases:
            with self.subTest(folder=folder, names=names), self.assertRaises(ValueError):
                self.service.key_folder(folder, names)
        (self.keys / "B.key").write_text(lift_key(0.0))
        if len({p.name for p in self.keys.iterdir()}) == 7:   # a case-sensitive file system
            with self.assertRaisesRegex(ValueError, "differ only in case"):
                self.service.key_folder(str(self.keys))
            self.assertEqual(len(self.service.key_folder(str(self.keys), ["A.key"])["files"]), 1)
        self.assertNoJob()

    def test_folder_count_and_size_limits(self):
        from unittest.mock import patch
        with patch.object(server, "MAX_KEY_FILES", 2), self.assertRaisesRegex(ValueError, "at most 2"):
            self.service.key_folder(str(self.keys))
        with patch.object(server, "MAX_KEY_BYTES", 10), self.assertRaisesRegex(ValueError, "64 MiB"):
            self.service.key_folder(str(self.keys))
        self.assertNoJob()

    def test_folder_symlink_route_is_refused(self):
        link = self.read / "linked"
        try:
            link.symlink_to(self.keys, target_is_directory=True)
        except OSError as exc:
            self.skipTest("Host cannot create symlinks: " + str(exc))
        with self.assertRaisesRegex(ValueError, "Symlink"):
            self.service.key_folder(str(link))

    def test_parameters_are_checked_before_job_creation(self):
        model, keys, stand = str(self.model), str(self.keys), str(self.keys / "A.key")
        two = [{"name": "A", "model_path": model, "key_dir": keys}, {"name": "B", "model_path": model, "key_dir": keys}]
        (self.read / "pack.gob").write_bytes(gob_bytes([("3do\\a.3do", b"")]))
        (self.read / "role.pup").write_text("Mode=0\nstand A.key 0 0 0\n")
        gob, pup = str(self.read / "pack.gob"), str(self.read / "role.pup")
        calls = [
            ("target must be one of", lambda: self.service.audit_budget(model, "IJIM2")),
            ("must be a .3do file", lambda: self.service.audit_budget(stand)),
            ("step must be a finite number", lambda: self.service.audit_articulation(model, keys, step=0)),
            ("step must be a finite number", lambda: self.service.audit_articulation(model, keys, step=float("nan"))),
            ("step must be a finite number", lambda: self.service.audit_articulation(model, keys, step=True)),
            ("joints must be one of", lambda: self.service.audit_articulation(model, keys, joints="all")),
            ("scale must be a finite number", lambda: self.service.audit_articulation(model, keys, scale=0)),
            ("seat_offsets must be true or false", lambda: self.service.audit_articulation(model, keys, seat_offsets="yes")),
            ("geoset must be a whole number", lambda: self.service.audit_articulation(model, keys, geoset=-1)),
            ("state zero_rotations", lambda: self.service.audit_articulation(model, keys, reference_key=stand)),
            ("zero_rotations needs reference_key", lambda: self.service.audit_articulation(model, keys, zero_rotations=True)),
            ("reference_frame needs reference_key", lambda: self.service.audit_articulation(model, keys, reference_frame=3.0)),
            ("zero_rotations must be true or false",
             lambda: self.service.audit_articulation(model, keys, reference_key=stand, zero_rotations=1)),
            ("must be a .key file", lambda: self.service.audit_articulation(model, keys, reference_key=model, zero_rotations=True)),
            ("give key_dir", lambda: self.service.audit_segmentation(model, keys=["A.key"])),
            ("to_end samples the test poses", lambda: self.service.audit_segmentation(model, to_end=True)),
            ("to_end must be true or false", lambda: self.service.audit_segmentation(model, key_dir=keys, to_end=1)),
            ("to_end must be true or false", lambda: self.service.audit_articulation(model, keys, to_end="yes")),
            ("to_end must be true or false", lambda: self.service.audit_ground(model, keys, to_end=None)),
            ("detail must be one of", lambda: self.service.audit_segmentation(model, detail="all")),
            ("floor must be", lambda: self.service.audit_ground(model, keys, floor="moon")),
            ("use floor='engine'", lambda: self.service.audit_ground(model, keys, floor="rest", crouch_keys=["A.key"])),
            ("use floor='engine'", lambda: self.service.audit_ground(model, keys, floor=0.0, move_size=0.07)),
            ("not among the selected KEYs", lambda: self.service.audit_ground(model, keys, crouch_keys=["kycrchgn.key"])),
            ("nonzero", lambda: self.service.audit_ground(model, keys, travel={"A.key": [0, 0]})),
            ("nonzero", lambda: self.service.audit_ground(model, keys, travel={"A.key": [0, 1, 0]})),
            ("not among the selected KEYs", lambda: self.service.audit_ground(model, keys, travel={"missing.key": [0, 1]})),
            ("contacts must list", lambda: self.service.audit_ground(model, keys, contacts=[])),
            ("contacts must list", lambda: self.service.audit_ground(model, keys, contacts=[True])),
            ("target must be one of", lambda: self.service.lint_keys(keys, target="IJIM")),
            ("pops must be true or false", lambda: self.service.lint_keys(keys, pops=None)),
            ("regular file", lambda: self.service.lint_keys(keys, model_path=keys)),
            ("2 to 8 characters", lambda: self.service.audit_track_slots(two[:1])),
            ("given twice", lambda: self.service.audit_track_slots([two[0], {**two[1], "name": "a"}])),
            ("Each character is", lambda: self.service.audit_track_slots([two[0], {**two[1], "x": 1}])),
            ("custom must be", lambda: self.service.audit_track_slots(two, custom="all")),
            ("custom slots must be", lambda: self.service.audit_track_slots(two, custom=[-1])),
            ("must be a .3do file", lambda: self.service.audit_slot_ownership(stand, model, keys)),
            ("must be a .3do file", lambda: self.service.audit_slot_ownership(model, stand, keys)),
            ("needs model_member", lambda: self.service.audit_slot_ownership(model, gob, keys)),
            ("needs model_member", lambda: self.service.audit_slot_ownership(model, gob, keys, model_member="../a.3do")),
            ("needs model_member", lambda: self.service.audit_slot_ownership(model, gob, keys, model_member="3do/a.key")),
            ("needs model_member", lambda: self.service.audit_slot_ownership(model, gob, keys, model_member="c:/a.3do")),
            ("model_path is not a .gob",
             lambda: self.service.audit_slot_ownership(model, model, keys, model_member="3do/a.3do")),
            ("must be a .pup file", lambda: self.service.audit_slot_ownership(model, model, keys, pup_path=model)),
            ("body_slots must list", lambda: self.service.audit_slot_ownership(model, model, keys, body_slots=[1, 1])),
            ("body_slots must list", lambda: self.service.audit_slot_ownership(model, model, keys, body_slots=[True])),
            ("body_nodes must list", lambda: self.service.audit_slot_ownership(model, model, keys, body_nodes=[" "])),
            ("body_nodes must list",
             lambda: self.service.audit_slot_ownership(model, model, keys, body_nodes=["hip", "HIP"])),
            ("no regular file named",
             lambda: self.service.audit_slot_ownership(model, model, keys, keys=["missing.key"], pup_path=pup)),
            ("no regular file named", lambda: self.service.audit_slot_ownership(model, model, keys, keys=["missing.key"])),
            ("Give stand_key", lambda: self.service.reseat_keys(model, keys)),
            ("not both", lambda: self.service.reseat_keys(model, keys, stand_key=stand, rest_seats=True)),
            ("stand_frame needs stand_key", lambda: self.service.reseat_keys(model, keys, rest_seats=True, stand_frame=2.0)),
            ("stand_frame must be a finite number",
             lambda: self.service.reseat_keys(model, keys, stand_key=stand, stand_frame=-1)),
            ("waist_tuck must be a finite number",
             lambda: self.service.reseat_keys(model, keys, stand_key=stand, waist_tuck=0.02)),
            ("waist_tuck must be a finite number",
             lambda: self.service.reseat_keys(model, keys, stand_key=stand, waist_tuck=True)),
            ("waist_lift must be a finite number",
             lambda: self.service.reseat_keys(model, keys, stand_key=stand, waist_lift=float("nan"))),
            ("waist_lift must be a finite number",
             lambda: self.service.reseat_keys(model, keys, stand_key=stand, waist_lift=-0.001)),
            ("rest_seats must be true or false", lambda: self.service.reseat_keys(model, keys, rest_seats=1)),
            ("check must be true or false", lambda: self.service.reseat_keys(model, keys, rest_seats=True, check="yes")),
            ("must be a .key file", lambda: self.service.reseat_keys(model, keys, stand_key=model)),
            ("must be a .3do file", lambda: self.service.reseat_keys(stand, keys, stand_key=stand)),
            ("no regular file named", lambda: self.service.reseat_keys(model, keys, keys=["missing.key"], rest_seats=True)),
        ]
        for index, (message, call) in enumerate(calls):
            with self.subTest(case=index, message=message), self.assertRaisesRegex(ValueError, message):
                call()
        self.assertNoJob()

    def test_seam_closure_parameters_are_checked_before_job_creation(self):
        model, keys = str(self.model), str(self.keys)
        (self.read / "role.pup").write_text("Mode=0\nstand A.key 0 0 0\n")
        pup = str(self.read / "role.pup")
        calls = [
            ("target must be one of", lambda: self.service.close_seams(model, target="IJIM")),
            ("height must be a finite number", lambda: self.service.close_seams(model, height=0)),
            ("height must be a finite number", lambda: self.service.close_seams(model, height=True)),
            ("rows must be a whole number", lambda: self.service.close_seams(model, rows=0)),
            ("rows must be a whole number", lambda: self.service.close_seams(model, rows=1.0)),
            ("min_edges must be a whole number", lambda: self.service.close_seams(model, min_edges=0)),
            ("geoset must be a whole number", lambda: self.service.close_seams(model, geoset=64)),
            ("give key_dir", lambda: self.service.close_seams(model, keys=["A.key"])),
            ("give key_dir", lambda: self.service.close_seams(model, pup_path=pup)),
            ("not both", lambda: self.service.close_seams(model, keys, keys=["A.key"], pup_path=pup)),
            ("must be a .pup file", lambda: self.service.close_seams(model, keys, pup_path=model)),
            ("must be a .3do file", lambda: self.service.close_seams(pup)),
            ("must be a .3do file", lambda: self.service.audit_hierarchy_links(pup)),
            ("no regular file named", lambda: self.service.close_seams(model, keys, keys=["absent.key"])),
        ]
        for message, call in calls:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                call()
        self.assertNoJob()

    def test_reference_rule_is_explicit(self):
        self.assertEqual(self.service.reference_input(None, 0.0, None), (None, {"pose": "rest"}))
        self.assertEqual(self.service.reference_input(None, 0, False)[1], {"pose": "rest"})
        path, pose = self.service.reference_input(str(self.keys / "A.key"), 2, True)
        self.assertEqual(path, self.keys / "A.key")
        self.assertEqual(pose, {"pose": "key", "name": "A.key", "frame": 2.0, "zero_rotations": True})
        with self.assertRaisesRegex(ValueError, "state zero_rotations"):
            self.service.reference_input(str(self.keys / "A.key"), 0.0, None)

    def test_job_inputs_are_bounded_together(self):
        from unittest.mock import patch
        listing = self.service.key_folder(str(self.keys))
        with patch.object(server, "MAX_JOB_INPUT", 100), self.assertRaisesRegex(ValueError, "256 MiB"):
            self.service.audit_job("lint", {"target": "JKDF2", "pops": False}, {"lint": server.AUDIT_STATUSES["lint"]},
                                   model=self.model, keys=listing)
        self.assertNoJob()


class AuditJobTests(unittest.TestCase):
    """Each audit through the fixed worker, with the real add-on in this Python (no bpy import)."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sith-mcp-audit-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.read = self.root / "inputs"
        self.keys = self.read / "key"
        self.keys.mkdir(parents=True)
        self.model = self.read / "boxes.3do"
        self.model.write_text(two_boxes())
        (self.keys / "lift.key").write_text(lift_key(0.004))
        (self.keys / "still.key").write_text(lift_key(0.0))
        (self.keys / "stand.key").write_text(key_text([(0, [(0, (0, 0, 0))]), (1, [(0, (0, 0, 0))])]))
        # Track 2 lies past JOINTS 2: the strict loader refuses it, the engine (and the lint) read it.
        (self.keys / "past.key").write_text(key_text([(0, [(0, (0, 0, 0))]), (2, [(0, (0, 0, 0))])]))
        self.before = {p: p.read_bytes() for p in self.read.rglob("*") if p.is_file()}
        self.service = server.Service({"python": str(Path(sys.executable).resolve()), "read_roots": [str(self.read)],
                                       "addon": str(ROOT / "sith"), "job_root": str(self.root / "jobs"), "timeout": 120})

    def tearDown(self):
        for path, data in self.before.items():
            self.assertEqual(path.read_bytes(), data, f"{path.name} changed")

    def assertPassed(self, result):
        self.assertEqual(result["status"], "passed", result.get("diagnostic") or result)
        job = Path(result["job_directory"])
        self.assertEqual(job.parent, self.service.job_root)
        self.assertTrue(result["source_unchanged"])
        self.assertEqual(json.loads((job / "receipt.json").read_text()), result)
        self.assertEqual(result["report"]["sha256"], sha256(job / "report.json"))
        self.assertEqual(result["audit"]["schema"], server.AUDIT_SCHEMA)
        self.assertLessEqual((job / "result.json").stat().st_size, server.MAX_REPORT)
        full = json.loads((job / "report.json").read_text())
        self.assertEqual(full["kind"], result["audit_kind"])
        return result["audit"], full

    def test_budget_counts_the_snapshot_and_returns_warnings(self):
        big = self.read / "grid.3do"
        big.write_text(model_text([("grid", *grid(25))], [("root", -1, 0, (0, 0, 0))]))
        audit, full = self.assertPassed(self.service.audit_budget(str(big), "MOTS"))
        budget = audit["budget"]
        self.assertEqual(budget["status"], "over_limits")
        self.assertEqual(budget["issue_counts"], {"too_many_vertices": 1, "too_many_faces": 1})
        self.assertEqual(budget["warnings"][0], "Mesh 0 'grid' has 625 vertices; MOTS allows 512 per mesh (113 over) in geoset 0")
        self.assertEqual(full["budget"]["geosets"][0]["vertices"], 625)
        self.assertEqual(audit["full_report"], "report.json")
        self.assertEqual(audit["inputs"]["model"]["hierarchy_nodes"], 1)

    def test_motion_body_and_whirl_reports_share_the_cli_gates(self):
        body = {"operation":"body","frames":[0,2],"timelineFps":15,"samples":8,"pairs":[["cap",0]],
                "limits":{"footBelowStand":0}}
        attachments = [{"name":"cap","joint":1,"model_path":str(self.model)}]
        result = self.service.audit_motion(str(self.model),None,[],body,attachments)
        audit, full = self.assertPassed(result)
        self.assertNotIn("outputs",result)
        self.assertEqual(result["inputs"]["attachments"][0]["sha256"],sha256(self.model))
        self.assertEqual(audit["motion"]["status"],"insufficient_coverage")
        self.assertEqual(full["motion"]["pairs"][0]["source"],"cap")
        settings = {"operation":"whirl","outgoing":"STILL.key","incoming":"lift.key","outgoingFrames":[0],
                    "incomingFrames":[0,1],"limits":{"crossfadeDegrees":1}}
        result = self.service.audit_motion(str(self.model),str(self.keys),["still.key","lift.key"],settings)
        audit, full = self.assertPassed(result)
        self.assertEqual(audit["motion"]["status"],"within_limits")
        self.assertIn("incomingSeconds",full["motion"]["crossfade"][0])

    def test_budget_summary_of_a_model_with_many_geosets_stays_bounded(self):
        # 40 geosets of 64 meshes with long names: each geoset row of the full report holds 64 mesh
        # rows of about 300 bytes, so the summary would pass the 256 KiB result limit uncut.
        meshes = [(f"mesh_{m:03d}_" + "x" * 100, [(0, 0, 0), (1, 0, 0), (0, 1, 0)], [(0, 1, 2)]) for m in range(64)]
        nodes = [(f"node{i}", i - 1, i, (0, 0, 0)) for i in range(64)]
        big = self.read / "geosets.3do"
        big.write_text(model_text(meshes, nodes, geosets=40))
        audit, full = self.assertPassed(self.service.audit_budget(str(big)))
        budget = audit["budget"]
        self.assertEqual((budget["status"], budget["issue_counts"]), ("over_limits", {"too_many_geosets": 1}))
        self.assertEqual(budget["warnings"], ["Model has 40 geosets; JKDF2 allows 4 (36 over)"])
        self.assertEqual(([row["geoset"] for row in budget["geosets"]], budget["geosets_total"]), ([0, 1, 2, 3], 40))
        self.assertEqual(budget["geoset_count"], 40)
        self.assertEqual(len(budget["geosets"][3]["mesh_counts"]), 64)
        self.assertEqual(audit["limits"]["geosets"], 4)
        self.assertEqual(len(full["budget"]["geosets"]), 40)

    def test_articulation_and_seat_offsets_with_a_stand_reference(self):
        result = self.service.audit_articulation(str(self.model), str(self.keys), step=1.0,
                                                 reference_key=str(self.keys / "stand.key"), zero_rotations=True)
        audit, full = self.assertPassed(result)
        manifest = result["inputs"]["keys"]
        self.assertEqual([f["name"] for f in manifest["files"]], ["lift.key", "past.key", "stand.key", "still.key"])
        for item in manifest["files"]:
            self.assertEqual(item["sha256"], sha256(self.keys / item["name"]))
        self.assertEqual(result["inputs"]["model"]["sha256"], sha256(self.model))
        self.assertEqual(result["inputs"]["reference_key"]["sha256"], sha256(self.keys / "stand.key"))
        self.assertEqual(audit["inputs"]["keys"]["loaded"], 3)
        self.assertEqual([s["key"] for s in audit["inputs"]["keys"]["skipped"]], ["past.key"])
        self.assertIn("stand.key frame 0: KEY positions with zero rotation", audit["inputs"]["reference"])
        gaps = audit["articulation"]
        self.assertEqual(gaps["status"], "review")
        self.assertEqual([row["name"] for row in gaps["keys_with_daylight"]], ["lift.key"])
        self.assertTrue(all(f["key"] == "lift.key" for f in gaps["findings"] if f["code"] == "daylight"))
        seats = audit["seat_offsets"]
        self.assertEqual(seats["status"], "off_seat")
        self.assertEqual([row["name"] for row in seats["keys_off_seat"]], ["lift.key"])
        self.assertAlmostEqual(seats["keys_off_seat"][0]["largest"]["offset"], 0.004, places=9)
        self.assertEqual(gaps["reference_diagnostic"], full["articulation"]["reference_diagnostic"])
        self.assertEqual(gaps["reference_diagnostic"]["key_driven_nodes"], 2)
        self.assertEqual(len(full["articulation"]["keys"]), 3)

    def test_articulation_key_subset_and_rows_are_bounded(self):
        for i in range(70):
            (self.keys / f"lift{i:02d}.key").write_text(lift_key(0.003 + i * 1e-5))
        result = self.service.audit_articulation(str(self.model), str(self.keys), step=5.0)
        audit, full = self.assertPassed(result)
        self.assertEqual(audit["seat_offsets"]["keys_off_seat_total"], 71)
        self.assertEqual(len(audit["seat_offsets"]["keys_off_seat"]), 64)
        self.assertEqual([row["name"] for row in audit["seat_offsets"]["keys_off_seat"][:2]], ["lift.key", "lift69.key"])
        self.assertEqual(len(full["seat_offsets"]["keys"]), 73)
        subset = self.service.audit_articulation(str(self.model), str(self.keys), keys=["still.key", "LIFT.key"],
                                                 seat_offsets=False)
        audit, _ = self.assertPassed(subset)
        self.assertNotIn("seat_offsets", audit)
        self.assertEqual([f["name"] for f in subset["inputs"]["keys"]["files"]], ["lift.key", "still.key"])
        self.assertEqual(audit["articulation"]["totals"]["keys"], 2)

    def test_lint_reads_tracks_the_strict_loader_refuses(self):
        result = self.service.lint_keys(str(self.keys), model_path=str(self.model))
        audit, full = self.assertPassed(result)
        lint = audit["lint"]
        self.assertEqual(lint["status"], "incompatible")
        self.assertEqual(lint["totals"]["keys"], 4)
        self.assertEqual(lint["keys_flagged"][0]["key"], "past.key")
        self.assertEqual(lint["keys_flagged"][0]["status"], "incompatible")
        self.assertIn("track_past_joints", lint["issue_counts"])
        self.assertEqual(lint["recommendations"]["joints_64"], 4)
        self.assertIn("past.key", full["lint"]["reports"])
        self.assertEqual(full["lint"]["reports"]["past.key"]["header"]["status"], "incompatible")

    def test_ground_below_the_rest_floor(self):
        (self.keys / "sink.key").write_text(key_text([(0, [(0, (0, 0, -0.01))]), (1, [(0, (0, 0, 0))])]))
        result = self.service.audit_ground(str(self.model), str(self.keys), keys=["sink.key", "still.key"],
                                           floor="rest", contacts=["hip"], travel={"STILL.key": [0, 1]})
        audit, full = self.assertPassed(result)
        ground = audit["ground"]
        self.assertEqual(ground["status"], "review")
        below = [f for f in ground["findings"] if f["code"] == "below_floor"]
        self.assertEqual([f["sequence"] for f in below], ["sink.key"])
        self.assertAlmostEqual(below[0]["depth"], 0.01, places=9)
        self.assertEqual(ground["floor_source"], "rest_pose")
        self.assertEqual(audit["parameters"]["travel"], {"still.key": [0.0, 1.0]})
        self.assertEqual(ground["sequences_total"], 2)

    def test_ground_engine_floor_with_crouch_keys(self):
        result = self.service.audit_ground(str(self.model), str(self.keys), keys=["still.key"], crouch_keys=["still.key"])
        audit, _ = self.assertPassed(result)
        self.assertAlmostEqual(audit["ground"]["crouch_floor"], -0.075, places=9)   # insert z 0 - (0.065 + 0.01)
        self.assertAlmostEqual(audit["ground"]["floor"], -0.07, places=9)           # insert z 0 - (0.065 + 0.005)

    def test_segmentation_with_rest_and_stand_references(self):
        audit, _ = self.assertPassed(self.service.audit_segmentation(str(self.model)))
        self.assertIn(audit["segmentation"]["status"], {"clean", "review", "suspect"})
        self.assertEqual(audit["segmentation"]["reference"], "rest")
        self.assertEqual(audit["segmentation"]["reference_diagnostic"]["frames_different_from_rest"], 0)
        result = self.service.audit_segmentation(str(self.model), reference_key=str(self.keys / "stand.key"),
                                                 zero_rotations=True, key_dir=str(self.keys), keys=["lift.key"], step=1.0)
        audit, _ = self.assertPassed(result)
        self.assertEqual(audit["segmentation"]["reference"], "given")
        self.assertEqual(audit["segmentation"]["poses"], 10)
        self.assertEqual(audit["inputs"]["keys"]["poses"], 10)

    def test_track_slots_collide_in_a_shared_pack(self):
        other = self.read / "other"
        other.mkdir()
        (other / "lift.key").write_text(lift_key(0.002))
        characters = [{"name": "First", "model_path": str(self.model), "key_dir": str(self.keys), "keys": ["lift.key"]},
                      {"name": "Second", "model_path": str(self.model), "key_dir": str(other)}]
        result = self.service.audit_track_slots(characters, custom=0)
        audit, _ = self.assertPassed(result)
        slots = audit["track_slots"]
        self.assertEqual(slots["status"], "incompatible")
        self.assertEqual(slots["findings"][0]["code"], "slot_collision")
        self.assertEqual(slots["findings"][0]["slot"], 1)
        self.assertEqual([c["name"] for c in result["inputs"]["characters"]], ["First", "Second"])
        self.assertEqual(result["inputs"]["characters"][1]["keys"]["files"][0]["sha256"], sha256(other / "lift.key"))

    def test_to_end_samples_the_last_interval(self):
        (self.keys / "late.key").write_text(end_lift_key(0.004))
        (self.keys / "sinks.key").write_text(end_lift_key(-0.01, node=0))
        stand = str(self.keys / "stand.key")
        seats = {}
        for last in (False, True):
            result = self.service.audit_articulation(str(self.model), str(self.keys), keys=["late.key"], step=1.0,
                                                     reference_key=stand, zero_rotations=True, to_end=last)
            audit, full = self.assertPassed(result)
            self.assertIs(audit["parameters"]["to_end"], last)
            self.assertIs(full["articulation"]["parameters"]["toEnd"], last)
            seats[last] = audit["seat_offsets"]
        self.assertEqual(seats[False]["status"], "on_seat")
        self.assertEqual(seats[True]["status"], "off_seat")
        largest = seats[True]["keys_off_seat"][0]["largest"]
        self.assertAlmostEqual(largest["offset"], 0.004, places=9)
        self.assertEqual(largest["frame"], 10.0)
        floors = {}
        for last in (False, True):
            audit, _ = self.assertPassed(self.service.audit_ground(str(self.model), str(self.keys), keys=["sinks.key"],
                                                                   floor="rest", to_end=last))
            self.assertIs(audit["ground"]["to_end"], last)
            floors[last] = [f["code"] for f in audit["ground"]["findings"]]
        self.assertNotIn("below_floor", floors[False])
        self.assertIn("below_floor", floors[True])
        poses = {}
        for last in (False, True):
            audit, _ = self.assertPassed(self.service.audit_segmentation(str(self.model), key_dir=str(self.keys),
                                                                         keys=["late.key"], step=1.0, to_end=last))
            poses[last] = audit["segmentation"]["poses"]
        self.assertEqual(poses, {False: 10, True: 11})

    def ownership_files(self):
        """The KEYs' own rig, a model that hangs its torso from slot 3, KEYs on slot 3 and a puppet."""
        folder = self.read / "roles"
        keys = folder / "key"
        keys.mkdir(parents=True)
        (folder / "owner.3do").write_text(rig_text(OWNER_RIG))
        (folder / "picker.3do").write_text(rig_text(PICKER_RIG))
        (keys / "fidget.key").write_text(slot_key(3, 0.01))
        (keys / "fire.key").write_text(slot_key(3, 0.02))
        (keys / "hold.key").write_text(slot_key(3, 0.0))
        (folder / "picker.pup").write_text("# fidget2 other.key\nMode=0\nstand HOLD.KEY 0 0 0\n"
                                           "Mode=1, BasedOn=0\nfidget fidget.key 32 1 1\n")
        return folder, keys

    def test_slot_ownership_finds_tracks_that_move_foreign_body(self):
        folder, keys = self.ownership_files()
        result = self.service.audit_slot_ownership(str(folder / "owner.3do"), str(folder / "picker.3do"), str(keys))
        audit, full = self.assertPassed(result)
        job = Path(result["job_directory"])
        self.assertEqual(result["inputs"]["reference_model"]["sha256"], sha256(folder / "owner.3do"))
        self.assertEqual(result["inputs"]["model"]["sha256"], sha256(job / "input.3do"))
        self.assertNotIn("puppet", result["inputs"])
        owned = audit["slot_ownership"]
        self.assertEqual(owned["status"], "conflict")
        self.assertEqual(owned["issue_counts"], {"foreign_body_motion": 2})
        self.assertEqual([(f["key"], f["slot"], f["target_node"], f["new_body_slots"]) for f in owned["findings"]],
                         [("fidget.key", 3, "carrier", [2]), ("fire.key", 3, "carrier", [2])])
        self.assertEqual(owned["keys_flagged"], [{"key": "fidget.key", "slots": [3]}, {"key": "fire.key", "slots": [3]}])
        self.assertEqual(audit["inputs"]["keys"], {"checked": 3, "from_puppet": 0, "direct": 3, "in_folder": 3})
        self.assertEqual(full["slot_ownership"]["findings"], owned["findings"])
        # The KEYs' own rig owns every slot the same way.
        same = self.service.audit_slot_ownership(str(folder / "owner.3do"), str(folder / "owner.3do"), str(keys),
                                                 keys=["fidget.key"])
        audit, _ = self.assertPassed(same)
        self.assertEqual((audit["slot_ownership"]["status"], audit["slot_ownership"]["findings_total"]), ("clear", 0))

    def test_slot_ownership_reads_the_puppet_and_the_named_keys(self):
        folder, keys = self.ownership_files()
        arguments = (str(folder / "owner.3do"), str(folder / "picker.3do"), str(keys))
        result = self.service.audit_slot_ownership(*arguments, pup_path=str(folder / "picker.pup"))
        audit, full = self.assertPassed(result)
        self.assertEqual(result["inputs"]["puppet"]["sha256"], sha256(folder / "picker.pup"))
        self.assertEqual(audit["inputs"]["keys"], {"checked": 2, "from_puppet": 2, "direct": 0, "in_folder": 3})
        self.assertEqual([f["key"] for f in audit["slot_ownership"]["findings"]], ["fidget.key"])
        self.assertEqual(full["slot_ownership"]["keys"]["hold.key"]["uses"], [{"mode": 0, "action": "stand"}])
        result = self.service.audit_slot_ownership(*arguments, pup_path=str(folder / "picker.pup"), keys=["FIRE.key"])
        audit, _ = self.assertPassed(result)
        self.assertEqual(audit["parameters"]["direct_keys"], ["fire.key"])
        self.assertEqual(audit["inputs"]["keys"], {"checked": 3, "from_puppet": 2, "direct": 1, "in_folder": 3})
        self.assertEqual([f["key"] for f in audit["slot_ownership"]["findings"]], ["fidget.key", "fire.key"])
        # A KEY row the folder cannot supply stops the audit: the verdict covers every row.
        (folder / "short.pup").write_text("Mode=0\nstand hold.key 0 0 0\nwalk absent.key 0 0 0\n")
        result = self.service.audit_slot_ownership(*arguments, pup_path=str(folder / "short.pup"))
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("absent.key", result["diagnostic"])
        self.assertNotIn("audit", result)

    def test_slot_ownership_of_a_packed_model_and_declared_body(self):
        folder, keys = self.ownership_files()
        gob = folder / "roles.gob"
        gob.write_bytes(gob_bytes([("3do\\other.3do", b"not a model"),
                                   ("3DO\\world\\Picker.3do", (folder / "picker.3do").read_bytes())]))
        result = self.service.audit_slot_ownership(str(folder / "owner.3do"), str(gob), str(keys), keys=["fire.key"],
                                                   model_member="3do/world/picker.3do")
        audit, full = self.assertPassed(result)
        job = Path(result["job_directory"])
        packed = result["inputs"]["model"]
        self.assertEqual((packed["source"], packed["member"]), (str(gob), "3DO/world/Picker.3do"))
        self.assertEqual(packed["sha256"], sha256(folder / "picker.3do"))
        self.assertEqual(packed["archive"], {"sha256": sha256(gob), "size": gob.stat().st_size})
        # Only the member is copied into the job, as its model.
        self.assertEqual((job / "input.3do").read_bytes(), (folder / "picker.3do").read_bytes())
        self.assertFalse(list(job.glob("*.gob")))
        self.assertEqual(audit["inputs"]["model_member"], "3do/world/picker.3do")
        self.assertEqual(full["slot_ownership"]["model"]["sha256"], sha256(folder / "picker.3do"))
        self.assertEqual(audit["slot_ownership"]["status"], "conflict")
        # A GOB larger than one loose input is read, because its member is what the job holds.
        from unittest.mock import patch
        large = folder / "large.gob"
        large.write_bytes(gob_bytes([("3do\\padding.3do", b"x" * 8192), ("3do\\picker.3do", (folder / "picker.3do").read_bytes())]))
        with patch.object(server, "MAX_INPUT", 6000):
            self.assertGreater(large.stat().st_size, server.MAX_INPUT)
            again = self.service.audit_slot_ownership(str(folder / "owner.3do"), str(large), str(keys), keys=["fire.key"],
                                                      model_member="3do\\picker.3do")
            self.assertEqual(again["status"], "passed", again.get("diagnostic"))
            with self.assertRaisesRegex(ValueError, "GOB member exceeds"):
                self.service.audit_slot_ownership(str(folder / "owner.3do"), str(large), str(keys),
                                                  model_member="3do/padding.3do")
        before = len(list(self.service.job_root.iterdir()))
        twice = folder / "twice.gob"
        twice.write_bytes(gob_bytes([("3do\\a.3do", b"one"), ("3DO/A.3do", b"two")]))
        (folder / "not.gob").write_bytes(b"GOB \x15\x00\x00\x00" + bytes(16))
        for path, member, message in ((gob, "3do/picker.3do", "Missing exact GOB member"),
                                      (twice, "3do/a.3do", "Ambiguous GOB member"),
                                      (folder / "not.gob", "3do/a.3do", "version 20 GOB")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                self.service.audit_slot_ownership(str(folder / "owner.3do"), str(path), str(keys), model_member=member)
        self.assertEqual(len(list(self.service.job_root.iterdir())), before)
        # A prop on a formerly empty slot is an advisory until it is declared body.
        (folder / "prop.3do").write_text(model_text(
            [("lower", *box((-R, -D, -H), (R, D, O))), ("upper", *box((-R, -D, -O), (R, D, H))),
             ("prop", *box((-R, -D, H), (R, D, 2 * H)))],
            OWNER_RIG + [("blade", 2, 2, (0, 0, 0))]))
        arguments = (str(folder / "owner.3do"), str(folder / "prop.3do"), str(keys))
        audit, _ = self.assertPassed(self.service.audit_slot_ownership(*arguments, keys=["fire.key"]))
        self.assertEqual(audit["slot_ownership"]["status"], "review")
        self.assertEqual(audit["slot_ownership"]["issue_counts"], {"review_attachment": 1})
        audit, _ = self.assertPassed(self.service.audit_slot_ownership(*arguments, keys=["fire.key"], body_nodes=["BLADE"]))
        self.assertEqual(audit["slot_ownership"]["status"], "conflict")
        self.assertEqual(audit["slot_ownership"]["declared_body_slots"], [{"slot": 3, "name": "blade"}])
        audit, _ = self.assertPassed(self.service.audit_slot_ownership(*arguments, keys=["fire.key"], body_slots=[3]))
        self.assertEqual(audit["slot_ownership"]["status"], "conflict")

    def kyle_files(self):
        """A Kyle-named model and a KEY folder: the stand KEY, a still KEY and a saber-like KEY."""
        folder = self.read / "kyle"
        keys = folder / "key"
        keys.mkdir(parents=True)
        model = folder / "kyle.3do"
        model.write_text(kyle_model())
        (keys / "stand.key").write_text(kyle_key(0.0, frames=1))
        (keys / "still.key").write_text(kyle_key(0.0))
        (keys / "saber.key").write_text(kyle_key(0.004))
        return model, keys, {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}

    def test_reseat_writes_only_the_changed_keys_into_the_job(self):
        model, keys, before = self.kyle_files()
        result = self.service.reseat_keys(str(model), str(keys), stand_key=str(keys / "stand.key"))
        audit, full = self.assertPassed(result)
        self.assertEqual({path: path.read_bytes() for path in before}, before)
        job = Path(result["job_directory"])
        reseat = audit["reseat"]
        self.assertEqual((reseat["status"], reseat["seats"], reseat["keys"], reseat["unchanged_keys"]),
                         ("reseated", "stand.key frame 0", 3, 2))
        self.assertEqual((reseat["changed_keys"], reseat["changed_keys_total"]), (["saber.key"], 1))
        self.assertEqual([row["key"] for row in reseat["per_key"]], ["saber.key", "stand.key", "still.key"])
        row = reseat["per_key"][0]
        self.assertEqual((row["status"], row["hip_rule"], row["check"], row["written"]), ("reseated", "applied", "pass", True))
        self.assertEqual(sorted(row["tracks"]), ["2", "4", "5"])
        for shift in row["tracks"].values():
            self.assertAlmostEqual(shift, 0.004, places=9)
        self.assertEqual(reseat["per_key"][2]["status"], "unchanged")
        check = reseat["check"]
        self.assertEqual((check["checked_keys"], check["failed_keys"]), (1, []))
        self.assertAlmostEqual(check["hip_moved"]["value"], 0.004, places=9)
        self.assertLess(check["fixed_moved_at_frames"]["value"], 1e-12)
        self.assertEqual(result["inputs"]["reference_key"]["sha256"], sha256(keys / "stand.key"))
        self.assertEqual(audit["parameters"]["stand"], {"name": "stand.key", "frame": 0.0})

        # The written files, as the server checked them: only the changed KEY, only in job/reseated.
        self.assertNotIn("outputs", audit)
        output = job / "reseated" / "saber.key"
        self.assertEqual(result["outputs"], [{"name": "saber.key", "path": str(output), "size": output.stat().st_size,
                                              "sha256": sha256(output)}])
        self.assertEqual([path.name for path in (job / "reseated").iterdir()], ["saber.key"])
        self.assertEqual(full["reseat"]["written"], [str(output)])
        # The header names the stand KEY the seats came from, not its snapshot.
        header = output.read_text().splitlines()[0]
        self.assertIn("seats from stand.key frame 0", header)
        self.assertNotIn("reference.key", header)

    def test_reseat_from_rest_seats_without_the_check_and_with_nothing_to_write(self):
        model, keys, before = self.kyle_files()
        result = self.service.reseat_keys(str(model), str(keys), keys=["saber.key"], rest_seats=True, check=False)
        audit, _ = self.assertPassed(result)
        reseat = audit["reseat"]
        self.assertEqual((reseat["status"], reseat["seats"], reseat["check"]), ("reseated", "model rest positions", None))
        self.assertEqual((reseat["per_key"][0]["key"], reseat["per_key"][0]["check"]), ("saber.key", None))
        self.assertNotIn("reference_key", result["inputs"])
        self.assertEqual([output["name"] for output in result["outputs"]], ["saber.key"])
        result = self.service.reseat_keys(str(model), str(keys), keys=["still.key", "stand.key"],
                                          stand_key=str(keys / "stand.key"))
        audit, _ = self.assertPassed(result)
        self.assertEqual((audit["reseat"]["status"], audit["reseat"]["changed_keys"], result["outputs"]),
                         ("unchanged", [], []))
        self.assertEqual(list((Path(result["job_directory"]) / "reseated").iterdir()), [])
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_reseat_needs_kyle_names(self):
        result = self.service.reseat_keys(str(self.model), str(self.keys), keys=["lift.key"], rest_seats=True)
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("'k_hip'", result["diagnostic"])
        self.assertNotIn("outputs", result)

    def test_written_files_are_checked_before_they_are_reported(self):
        from unittest.mock import patch
        model, keys, _ = self.kyle_files()
        worker = self.root / "forged_worker.py"
        worker.write_text(FORGED_WORKER)
        outside = self.root / "outside.key"
        outside.write_text("outside the job")

        def forged(case):
            return patch.object(self.service, "runtime_command", side_effect=lambda _, request: [
                sys.executable, "-B", str(worker), str(request), case, str(outside)])

        with forged("listed"):
            result = self.service.reseat_keys(str(model), str(keys), rest_seats=True)
        self.assertEqual(result["status"], "passed", result)
        self.assertEqual([output["name"] for output in result["outputs"]], ["a.key"])
        for case in ("outside", "other_job_file", "hash", "size", "unlisted", "twice", "not_a_list"):
            with self.subTest(case=case), forged(case):
                result = self.service.reseat_keys(str(model), str(keys), rest_seats=True)
                self.assertEqual(result["status"], "invalid_report")
                self.assertNotIn("outputs", result)
                self.assertNotIn("audit", result)
        # An audit that writes nothing may not report written files.
        with forged("listed"):
            self.assertEqual(self.service.audit_budget(str(self.model))["status"], "invalid_report")

    def test_hierarchy_links_of_a_sound_and_a_broken_node_table(self):
        audit, full = self.assertPassed(self.service.audit_hierarchy_links(str(self.model)))
        links = audit["hierarchy_links"]
        self.assertEqual((links["status"], links["nodes"], links["roots"], links["issue_counts"], links["findings"]),
                         ("consistent", 2, [0], {}, []))
        # The hip claims two children and the torso names itself as its next sibling: the parent column says neither.
        rows = two_boxes().splitlines()
        self.assertTrue(rows[-2].startswith("0: ") and rows[-1].startswith("1: "))
        hip, torso = rows[-2].split(), rows[-1].split()
        hip[7], torso[6] = "2", "1"
        broken = self.read / "broken.3do"
        broken.write_text("\n".join(rows[:-2] + [" ".join(hip), " ".join(torso)]) + "\n")
        audit, full = self.assertPassed(self.service.audit_hierarchy_links(str(broken)))
        links = audit["hierarchy_links"]
        self.assertEqual(links["status"], "inconsistent")
        self.assertEqual(links["issue_counts"], {"child_count": 1, "sibling_cycle": 1})
        self.assertEqual(sorted((row["kind"], row["node"]) for row in links["findings"]),
                         [("child_count", 0), ("sibling_cycle", 0)])
        self.assertEqual(full["hierarchy_links"]["findings"], links["findings"])
        self.assertEqual(links["findings_total"], 2)

    def tube_files(self):
        """Two open tubes that meet in a ring, a KEY folder that bends them and one that never does, and a puppet."""
        folder = self.read / "tubes"
        keys = folder / "key"
        keys.mkdir(parents=True)
        model = folder / "leg.3do"
        model.write_text(two_tubes())
        (keys / "bend.key").write_text(lift_key(0.004))
        (keys / "other.key").write_text(lift_key(0.0))
        (folder / "leg.pup").write_text("Mode=0\nstand other.key 0 0 0\nwalk absent.key 0 0 0\n")
        return model, keys, folder / "leg.pup"

    def test_close_seams_writes_the_closed_model_into_the_job(self):
        model, keys, _ = self.tube_files()
        source = model.read_bytes()
        result = self.service.close_seams(str(model), str(keys), keys=["bend.key"])
        audit, full = self.assertPassed(result)
        self.assertEqual(model.read_bytes(), source)
        job = Path(result["job_directory"])
        closed = audit["seam_closures"]
        self.assertEqual((closed["status"], closed["keys"], closed["closures_made"], closed["closures_left_open"]),
                         ("closed", 1, 2, 0))
        self.assertEqual((closed["seams"], closed["seams_total"]),
                         ([{"nodes": [0, 1], "names": ["thigh", "calf"], "shared_edges": 8}], 1))
        self.assertEqual([(row["name"], row["neighbours"], row["closed_loop"], row["edges"], row["left_open"])
                          for row in closed["closures"]],
                         [("thigh", [1], True, 8, None), ("calf", [0], True, 8, None)])
        self.assertEqual(closed["faces_added"], sum(row["faces_added"] for row in closed["closures"]))
        self.assertEqual((closed["closures_carried"], closed["left_open_counts"], closed["written"]), (0, {}, True))
        self.assertEqual(closed["read_back"]["budget"], "within_limits")
        self.assertEqual(closed["read_back"]["hierarchy_nodes"], 2)
        self.assertEqual(audit["inputs"]["keys"], {"count": 1, "read": 1})
        self.assertNotIn("puppet_keys_not_found", closed)
        # The complete rows (rim, steps tried, measures) are in report.json, not in the summary.
        self.assertIn("steps_tried", full["seam_closures"]["closures"][0])
        self.assertNotIn("steps_tried", closed["closures"][0])

        # The written file, as the server checked it: one 3DO under the input's name, only in job/closed.
        self.assertNotIn("outputs", audit)
        output = job / "closed" / "leg.3do"
        self.assertEqual(result["outputs"], [{"name": "leg.3do", "path": str(output), "size": output.stat().st_size,
                                              "sha256": sha256(output)}])
        self.assertEqual([path.name for path in (job / "closed").iterdir()], ["leg.3do"])
        self.assertEqual(full["seam_closures"]["written"], str(output))
        self.assertIn("Seam closures of leg.3do", output.read_text().splitlines()[0])
        # Closing the closed model again finds nothing to do and writes nothing.
        copy = self.read / "tubes" / "closed.3do"
        copy.write_bytes(output.read_bytes())
        again = self.service.close_seams(str(copy), str(keys), keys=["bend.key"])
        audit, _ = self.assertPassed(again)
        self.assertEqual((audit["seam_closures"]["status"], audit["seam_closures"]["written"]), ("unchanged", False))
        self.assertEqual(again["outputs"], [])
        self.assertEqual(list((Path(again["job_directory"]) / "closed").iterdir()), [])

    def test_close_seams_reads_only_the_puppet_s_keys(self):
        model, keys, puppet = self.tube_files()
        # Every KEY of the folder: bend.key moves the calf against the thigh, so the ring is a joint.
        audit, _ = self.assertPassed(self.service.close_seams(str(model), str(keys)))
        self.assertEqual((audit["seam_closures"]["status"], audit["seam_closures"]["keys"]), ("closed", 2))
        # The puppet plays other.key only, which never moves them: no joint, nothing closed, nothing written.
        result = self.service.close_seams(str(model), str(keys), pup_path=str(puppet))
        audit, full = self.assertPassed(result)
        closed = audit["seam_closures"]
        self.assertEqual((closed["status"], closed["keys"], closed["closures_made"]), ("unchanged", 1, 0))
        self.assertFalse(closed["puppet_keys_complete"])
        self.assertEqual((closed["puppet_keys_not_found"], closed["puppet_keys_not_found_total"]), (["absent.key"], 1))
        self.assertEqual(audit["inputs"]["keys"], {"count": 2, "read": 1})
        self.assertEqual(result["inputs"]["puppet"]["sha256"], sha256(puppet))
        self.assertEqual(result["inputs"]["keys"]["count"], 2)
        self.assertEqual(result["outputs"], [])
        # With no KEYs at all every seam counts as a joint.
        audit, _ = self.assertPassed(self.service.close_seams(str(model)))
        self.assertEqual((audit["seam_closures"]["status"], audit["seam_closures"]["keys"]), ("closed", 0))
        self.assertEqual(audit["inputs"]["keys"], {"count": 0, "read": 0})

    def test_empty_puppet_cannot_fall_back_to_unconditional_closures(self):
        model, keys, pup = self.tube_files()
        pup.write_text("Mode=0\n")
        result = self.service.close_seams(str(model), str(keys), pup_path=str(pup))
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("PUP contains no explicit .key action rows", result["diagnostic"])
        self.assertNotIn("outputs", result)

    def test_close_seams_stops_on_keys_it_cannot_use(self):
        model, keys, _ = self.tube_files()
        # A puppet none of whose KEYs is in the folder: the wrong folder, not a model without joints.
        stray = self.read / "tubes" / "stray.pup"
        stray.write_text("Mode=0\nstand absent.key 0 0 0\n")
        result = self.service.close_seams(str(model), str(keys), pup_path=str(stray))
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("None of the 1 KEYs the puppet lists", result["diagnostic"])
        self.assertNotIn("outputs", result)
        (keys / "bad.key").write_text("not a KEY")
        result = self.service.close_seams(str(model), str(keys))
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("Seam closures", result["diagnostic"])
        self.assertNotIn("outputs", result)

    def test_unreadable_model_fails_with_a_diagnostic(self):
        bad = self.read / "bad.3do"
        bad.write_text("not a model")
        result = self.service.audit_budget(str(bad))
        self.assertEqual(result["status"], "process_failed")
        self.assertIn("3DO", result["diagnostic"])
        self.assertNotIn("audit", result)
        self.assertEqual(result["progress"]["stage"], "loading model")

    def test_timeout_keeps_the_progress_record(self):
        from unittest.mock import patch
        script = ("import json, sys, time; from pathlib import Path; r = json.loads(Path(sys.argv[1]).read_text()); "
                  "Path(r['progress']).write_text(json.dumps({'stage': 'joint gaps', 'keys_done': 1, 'keys_total': 3})); "
                  "time.sleep(60)")
        self.service.timeout = 1
        with patch.object(self.service, "runtime_command",
                          side_effect=lambda worker, request: [sys.executable, "-c", script, str(request)]):
            result = self.service.audit_articulation(str(self.model), str(self.keys))
        self.assertEqual(result["status"], "timeout")
        self.assertIs(result["owned_tree_cleanup_succeeded"], True)
        self.assertEqual(result["progress"]["keys_done"], 1)
        self.assertNotIn("audit", result)

    def test_lint_keys_with_loop_seam_flags_wrap_discontinuity(self):
        # lift.key moves node 1 from z=0 at frame 0 to z=0.004 at frame 2..10 -> wrap snap of 0.004 > 0.001.
        no_seam, _ = self.assertPassed(self.service.lint_keys(str(self.keys), keys=["lift.key"]))
        self.assertNotIn("loop_wrap_seam", no_seam["lint"]["issue_counts"])
        with_seam, _ = self.assertPassed(self.service.lint_keys(str(self.keys), keys=["lift.key"], loop_seam=True))
        self.assertEqual(with_seam["lint"]["issue_counts"].get("loop_wrap_seam"), 1)
        with self.assertRaisesRegex(ValueError, "loop_seam"):
            self.service.lint_keys(str(self.keys), pops=False, loop_seam=True)

    def test_texture_inputs_and_explicit_snapshots(self):
        import numpy as np
        from sith.material.matWriter import MatCel, encodeMat
        model = self.read / "test.3do"
        text = two_boxes().replace("MATERIALS 0", "MATERIALS 1\n0: cloth.mat")
        model.write_text(text.replace(": -1 0 4 3 3 0 ", ": 0 0 4 3 3 0 "))
        material = self.read / "cloth.mat"
        material.write_bytes(encodeMat([MatCel(8, 8, np.ones((8, 8, 4)))], "RGB565"))
        source, folder = str(model), str(self.read)
        with self.assertRaisesRegex(ValueError, "outside"):
            self.service.render_material_preview(source, str(self.root))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            self.service.audit_uv_coverage(source, folder, mip_levels=[2, 2])
        with self.assertRaisesRegex(ValueError, "dither_seed"):
            self.service.bake_rgb565("ignored", dither_seed=False)
        with self.assertRaisesRegex(ValueError, "Projection"):
            self.service.bake_rgb565("ignored", projection={"unexpected": True})
        audit, report = self.assertPassed(self.service.audit_uv_coverage(source, folder))
        self.assertEqual(audit["uv_coverage"]["status"], "review")
        self.assertEqual(report["uv_coverage"]["counts"]["point"], 12)
        audit, _ = self.assertPassed(self.service.audit_uv_coverage(
            source, folder, swatch_materials=["CLOTH.mat"]))
        self.assertEqual(audit["uv_coverage"]["status"], "clear")
        result = self.service.render_material_preview(source, folder, size=64, mip=2,
                                                      key_path=str(self.keys / "still.key"))
        audit, report = self.assertPassed(result)
        self.assertTrue(audit["material_preview"]["posed"])
        self.assertEqual(report["material_preview"]["actual_levels"], {"cloth.mat": 2})
        self.assertEqual({item["name"] for item in result["outputs"]}, {"albedo.png", "joints.png"})
        for item in result["outputs"]:
            self.assertEqual(item["sha256"], sha256(item["path"]))

    def test_audit_mats_and_audit_editions_through_mcp_service(self):
        import numpy as np
        from unittest.mock import patch
        with patch.object(sys, "path", [str(ROOT), *sys.path]):
            from sith.material.cmp import ColorMap
            from sith.material.matWriter import MatCel, encodeMat, encodeSkyMat

        cmp = ColorMap()
        cmp.palette = [(i, i, i) for i in range(256)]
        cmp.lightLevels = np.tile(np.arange(256, dtype=np.uint8), (64, 1))
        # Make index 70 darken properly so only non-70 entries look fullbright.
        cmp.lightLevels[:63, 70] = 50
        mats_dir = self.read / "mats"
        mats_dir.mkdir()
        grey87 = np.full((16, 16, 4), (87 / 255, 87 / 255, 87 / 255, 1.0))
        stone_ok = encodeMat([MatCel(16, 16, grey87)], "RGB565", maxMips=4, neutralGreys=True)
        stone_pink = encodeMat([MatCel(16, 16, grey87)], "RGB565", maxMips=4, neutralGreys=False)
        sky_bad = encodeMat([MatCel(16, 16, grey87)], "RGB565", maxMips=4)
        sky_ok = encodeSkyMat([MatCel(16, 16, grey87)], "RGB565")
        crash_5mip = encodeMat([MatCel(32, 32, np.full((32, 32, 4), 0.5))], "RGB565", maxMips=5)
        (mats_dir / "stone_ok.mat").write_bytes(stone_ok)
        (mats_dir / "stone_pink.mat").write_bytes(stone_pink)
        (mats_dir / "sky_bad.mat").write_bytes(sky_bad)
        (mats_dir / "sky_ok.mat").write_bytes(sky_ok)
        (mats_dir / "crash_5mip.mat").write_bytes(crash_5mip)

        # Loose clean MAT -> clear.
        clean, _ = self.assertPassed(self.service.audit_mats(mat_paths=[str(mats_dir / "stone_ok.mat")]))
        self.assertEqual(clean["materials"]["status"], "clear")

        # Folder with pink grey, multi-mip sky, and 5-mip crash MAT -> incompatible.
        res = self.service.audit_mats(mat_dir=str(mats_dir), sky_mats=["sky_bad.mat", "sky_ok.mat"])
        audit, _ = self.assertPassed(res)
        self.assertEqual(audit["materials"]["status"], "incompatible")
        self.assertEqual(audit["materials"]["issue_counts"]["excess_mips"], 1)
        self.assertEqual(audit["materials"]["issue_counts"]["rgb565_pink_grey"], 1)
        self.assertEqual(audit["materials"]["issue_counts"]["sky_multiple_mips"], 1)

        # Directory enumeration must not revisit a loose MAT copied for the same job.
        loose = self.read / "sky_ok.mat"
        loose.write_bytes(sky_bad)
        mixed, _ = self.assertPassed(self.service.audit_mats(
            mat_dir=str(mats_dir), mat_paths=[str(loose)], sky_mats=["sky_ok.mat"]))
        self.assertEqual(mixed["materials"]["materials_checked"], 6)
        self.assertEqual(mixed["materials"]["issue_counts"]["sky_multiple_mips"], 1)

        # Paired 8-bit and 16-bit GOB editions through audit_editions.
        opaque_px = np.full((16, 16, 4), (70 / 255, 70 / 255, 70 / 255, 1.0))
        colorkey_px = opaque_px.copy()
        colorkey_px[0, 0, 3] = 0.0
        wall8 = encodeMat([MatCel(16, 16, opaque_px)], "INDEXED", cmp)
        wall16 = encodeMat([MatCel(16, 16, opaque_px)], "RGB565")
        grate8 = encodeMat([MatCel(16, 16, colorkey_px)], "INDEXED", cmp)
        gob8 = self.read / "ed8.gob"
        gob16 = self.read / "ed16.gob"
        gob16_bad = self.read / "ed16_bad.gob"
        gob8.write_bytes(gob_bytes([("3do/boxes.3do", two_boxes().encode()), ("mat/wall.mat", wall8), ("mat/grate.mat", grate8)]))
        gob16.write_bytes(gob_bytes([("3do/boxes.3do", two_boxes().encode()), ("mat/wall.mat", wall16), ("mat/grate.mat", grate8)]))
        gob16_bad.write_bytes(gob_bytes([("3do/boxes.3do", (two_boxes() + "# diff\n").encode()), ("mat/wall.mat", wall16), ("mat/grate.mat", wall16)]))

        ed_ok, _ = self.assertPassed(self.service.audit_editions(str(gob8), str(gob16)))
        self.assertEqual(ed_ok["editions"]["status"], "clear")
        self.assertEqual(ed_ok["editions"]["totals"]["opaque_16bit_mats"], 1)
        self.assertEqual(ed_ok["editions"]["totals"]["shared_colorkey_mats"], 1)

        ed_bad, _ = self.assertPassed(self.service.audit_editions(str(gob8), str(gob16_bad)))
        self.assertEqual(ed_bad["editions"]["status"], "incompatible")
        self.assertIn("non_mat_mismatch", ed_bad["editions"]["issue_counts"])
        self.assertIn("color_key_lost_in_16bit", ed_bad["editions"]["issue_counts"])

        # Parameter & allowlist checks refuse invalid inputs before any job exists.
        with self.assertRaisesRegex(ValueError, "Give mat_paths"):
            self.service.audit_mats()
        outside_gob = self.root / "outside.gob"
        outside_gob.write_bytes(gob8.read_bytes())
        with self.assertRaisesRegex(ValueError, "outside configured read roots"):
            self.service.audit_editions(str(outside_gob), str(gob16))

    def test_result_schema_status_and_full_report_are_required(self):
        from unittest.mock import patch
        good = {"schema": server.AUDIT_SCHEMA, "kind": "budget", "budget": {"status": "within_limits"}}
        cases = [({**good, "budget": {"status": "fine"}}, True), ({**good, "kind": "lint"}, True),
                 ({**good, "schema": "other"}, True), (good, False), ({"schema": server.AUDIT_SCHEMA, "kind": "budget"}, True)]
        for payload, write_report in cases:
            script = ("import json, sys; from pathlib import Path; r = json.loads(Path(sys.argv[1]).read_text()); "
                      f"Path(r['result']).write_text(json.dumps({payload!r}))"
                      + ("; Path(r['report']).write_text('{}')" if write_report else ""))
            with self.subTest(payload=payload), patch.object(
                    self.service, "runtime_command",
                    side_effect=lambda worker, request, script=script: [sys.executable, "-c", script, str(request)]):
                self.assertEqual(self.service.audit_budget(str(self.model))["status"], "invalid_report")


class AuditWorkerTests(unittest.TestCase):
    def setUp(self):
        self.worker = server.load_helper("sith_audit_worker", ROOT / "mcp_server" / "audit_worker.py")

    def test_plain_values_are_json_safe(self):
        import numpy as np
        notes = {}
        value = self.worker.plain({"a": (np.int64(3), np.float32(0.5)), "b": [float("inf"), np.nan], "c": {1, 0},
                                   "d": np.arange(3), 4: np.bool_(True)}, notes)
        self.assertEqual(value, {"a": [3, 0.5], "b": [None, None], "c": [0, 1], "d": [0, 1, 2], "4": True})
        self.assertEqual(notes, {"nonfinite": 2})
        json.dumps(value, allow_nan=False)

    def test_cut_keeps_rows_and_totals(self):
        summary = {}
        self.worker.cut(summary, "rows", range(100))
        self.assertEqual((len(summary["rows"]), summary["rows_total"]), (self.worker.ROWS, 100))
        entry = {"faces": list(range(self.worker.FACES + 5))}
        self.worker.faces(entry, "faces")
        self.assertEqual((len(entry["faces"]), entry["faces_total"]), (self.worker.FACES, self.worker.FACES + 5))

    def test_worker_never_imports_blender(self):
        import ast
        tree = ast.parse((ROOT / "mcp_server" / "audit_worker.py").read_text(encoding="utf-8"))
        imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                    for alias in node.names}
        imported |= {node.module.split(".")[0] for node in ast.walk(tree)
                     if isinstance(node, ast.ImportFrom) and node.module}
        self.assertFalse(imported & {"bpy", "bmesh", "mathutils", "bpy_extras"}, imported)
        self.assertEqual(set(self.worker.AUDITS), {"budget", "segmentation", "articulation", "ground", "lint",
                                                   "track_slots", "slot_ownership", "reseat", "materials", "editions", "motion",
                                                   "hierarchy_links", "seam_closures",
                                                   "uv_coverage", "material_preview", "rgb565"})

    def test_to_end_is_passed_only_when_asked_and_refused_by_an_older_addon(self):
        def current(key, step, toEnd=False):
            pass

        def older(key, step):
            pass

        self.assertEqual(self.worker.to_end({"parameters": {}}, older), {})
        self.assertEqual(self.worker.to_end({"parameters": {"to_end": False}}, older), {})
        self.assertEqual(self.worker.to_end({"parameters": {"to_end": True}}, current), {"toEnd": True})
        with self.assertRaisesRegex(ValueError, "cannot sample the last frame"):
            self.worker.to_end({"parameters": {"to_end": True}}, current, older)


if __name__ == "__main__":
    unittest.main()
