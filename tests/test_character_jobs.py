# SPDX-License-Identifier: GPL-3.0-or-later
"""Companion request and receipt checks. No Blender, MCP SDK or external models needed."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server import characters, server


class CharacterJobs(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        game, studio = self.root / "game", self.root / "studio"
        game.mkdir()
        studio.mkdir()
        self.other = game / "sample.fbx"
        self.other.write_bytes(b"outside")
        self.file = studio / "sample.fbx"
        self.file.write_bytes(b"approved")
        self.cfg = {"python": str(Path(sys.executable).resolve()), "read_roots": [str(game)],
                    "job_root": str(self.root / "native-jobs")}
        self.opt = dict(self.cfg, character_roots=[str(studio)], character_job_root=str(self.root / "portraits"))
        self.service = server.Service(self.opt)

    def test_opt_in_roots_are_independent(self):
        ordinary = server.Service(self.cfg)
        native = ordinary.info()["tools"]
        self.assertIn("inspect_motion_routes", native)
        self.assertTrue(set(native).isdisjoint(characters.TOOLS))
        self.assertEqual(self.service.info()["tools"], native + list(characters.TOOLS))
        with self.assertRaises(ValueError):
            characters.run(ordinary, "inspect_rig", str(self.file))
        with self.assertRaises(ValueError):
            characters.run(self.service, "inspect_rig", str(self.other))
        with self.assertRaises(ValueError):
            self.service.source(str(self.file), ".fbx")
        with self.assertRaises(ValueError):
            characters.run(self.service, "render_comparison", str(self.file), {}, str(self.other))
        with self.assertRaises(ValueError):
            characters.run(self.service, "audit_deformation", str(self.file),
                           {"frames": [1], "motion_path": str(self.other)})
        self.assertFalse(list(self.service.character_job_root.iterdir()))

    def test_no_git_jobs(self):
        bad = self.root / "repository"
        (bad / ".git").mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Git"):
            server.Service(dict(self.opt, character_job_root=str(bad / "jobs")))
        with self.assertRaises(ValueError):
            server.Service(dict(self.cfg, character_job_root=str(self.root / "unexpected")))

    def test_reject_invalid_inputs_before_launch(self):
        for invalid in ("empty.fbx", "model.py", "take.gltf"):
            path = self.file.with_name(invalid)
            path.write_bytes(b"" if invalid.startswith("empty") else b"test")
            with self.assertRaises(ValueError):
                characters.run(self.service, "inspect_rig", str(path))
        for kind, options in [
            ("render_motion_test", {"frames": [1]}),
            ("render_motion_test", {"frames": [1, 2], "width": 99}),
            ("render_motion_test", {"frames": [1, 2], "sweep": [{"Smile": .5}]}),
            ("render_motion_test", {"frames": [1, 2], "fps": True}),
            ("render_motion_test", {"frames": [1, 2], "width": 1920, "height": 1920, "samples": 65}),
            ("render_motion_test", {"frames": list(range(240)), "width": 1920, "samples": 64}),
            ("audit_deformation", {"frames": [1, 1]}),
            ("audit_deformation", {"frames": list(range(241))}),
            ("inspect_expression", {"sweep": [{"Eyes": float("nan")}]}),
            ("inspect_expression", {"sweep": [{str(i): 1} for i in range(17)]}),
            ("inspect_expression", {"sweep": [{"Eyes": 1}], "regions": {"left_eye": "A"}}),
            ("audit_intersections", {"pairs": [["A", "B"], ["B", "A"]]}),
            ("audit_intersections", {"pairs": [["A", "A"]]}),
            ("render_comparison", {"output": "../result.png"}),
            ("render_comparison", {"motion_path": str(self.file)}),
            ("audit_fbx_roundtrip", {"tolerance_mm": float("inf")}),
            ("inspect_rig", {"script": "ignored"}),
        ]:
            with self.subTest(kind=kind, options=options), self.assertRaises(ValueError):
                characters.options(kind, options)

    def run_fake(self, change=None):
        def execute(cmd, job):
            req = json.loads((job / "request.json").read_text(encoding="utf-8"))
            self.assertEqual(req["inputs"][0], req["inputs"][1])
            self.assertEqual(len(list(job.glob("input-*"))), 1)
            self.assertEqual(job.parent, self.service.character_job_root)
            names = characters.OUTPUTS[req["kind"]]
            for name in names:
                (job / name).write_bytes(b"artifact")
            report = {"schema": characters.SCHEMA, "kind": req["kind"], "inputs": req["inputs"],
                      "status": "review", "measurements": {"status": "review"},
                      "outputs": [self.service.character_output(job, n) for n in names]}
            if change:
                change(job, report)
            (job / "report.json").write_text(json.dumps(report), encoding="utf-8")
            return {"status": "completed"}
        with patch.object(self.service, "execute", execute):
            return characters.run(self.service, "render_comparison", str(self.file), {}, str(self.file))

    def test_review_preserved_and_same_source_copied_once(self):
        result = self.run_fake()
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["character"]["status"], "review")
        self.assertEqual(self.file.read_bytes(), b"approved")
        self.assertEqual([e["file"] for e in result["outputs"]], ["before.png", "after.png"])
        self.assertTrue((Path(result["job_directory"]) / "receipt.json").exists())
        self.assertFalse(list(self.service.job_root.iterdir()))

    def test_reject_mismatched_reports_and_artifacts(self):
        for change in [lambda j, r: r.update(status="passed"),
                       lambda j, r: r.update(kind="inspect_rig"),
                       lambda j, r: r.update(inputs=[]),
                       lambda j, r: (j / "after.png").write_bytes(b"changed"),
                       lambda j, r: (j / "input-0.fbx").write_bytes(b"changed"),
                       lambda j, r: self.file.write_bytes(b"edited during call")]:
            result = self.run_fake(change)
            self.assertEqual(result["status"], "invalid_report")
            self.assertFalse(result["outputs"])

    def test_timeout_remains_failure(self):
        with patch.object(self.service, "execute", return_value={"status": "timeout"}):
            self.assertEqual(characters.run(self.service, "inspect_rig", str(self.file))["status"], "timeout")
