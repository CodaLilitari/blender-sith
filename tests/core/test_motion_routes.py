# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
from pathlib import Path
import struct
import tempfile
import unittest

from sith.motion_routes import inspect_routes


SCRIPT = b"""symbols
keyframe pose=pose.key local
keyframe shots0=first.key local
end
code
fire:
    PlayKey(GetLocalPlayerThing(), POSE, 1, 4);
    // jkPlayPOVKey(player, pose, 0, 0);
    jkPlayPOVKey(player,
        shots0[GetParam(0)], 1, 0); # a selected array entry
    PlayMode(player, 14); PlayKey(player, FindKey(x, y), 0, 0);
    /* PlayKey(player, bad); */ Print("PlayMode(p, 99)");
done:
    return;
end
"""


def archive(path, names):
    directory = 12 + len(SCRIPT)
    data = b"GOB " + struct.pack("<II", 20, directory) + SCRIPT + struct.pack("<I", len(names))
    path.write_bytes(data + b"".join(struct.pack("<II128s", 12, len(SCRIPT), n) for n in names))


class MotionRoutesTests(unittest.TestCase):
    def test_named_pov_body_and_puppet_calls_keep_source_locations(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "demo.cog"
            path.write_bytes(SCRIPT)
            report = inspect_routes(path)
        self.assertEqual(report["layer_counts"], {"pov_key": 1, "thing_key": 2, "puppet_mode": 1})
        self.assertEqual(report["declarations"][1], {"symbol": "shots0", "default": "first.key", "line": 3})
        calls = report["calls"]
        self.assertEqual([(c["line"], c["label"], c["resolution"]) for c in calls],
                         [(7, "fire", "declared_default"), (9, "fire", "indexed"),
                          (11, "fire", "literal_mode"), (11, "fire", "runtime_expression")])
        self.assertEqual(calls[0]["default"], "pose.key")
        self.assertNotIn("default", calls[1])
        self.assertEqual(calls[1]["argument"], "shots0[GetParam(0)]")
        self.assertEqual(calls[3]["argument"], "FindKey(x, y)")

    def test_exact_member_and_receipt_across_game_formats(self):
        with tempfile.TemporaryDirectory() as tmp:
            for ext in (".gob", ".goo"):
                path = Path(tmp) / ("demo" + ext)
                archive(path, [b"COG\\Demo.COG"])
                source = inspect_routes(path, "cog/demo.cog")["source"]
                self.assertEqual(source["sha256"], hashlib.sha256(SCRIPT).hexdigest())
                self.assertEqual(source["path"], "COG/Demo.COG")
                for bad in ("demo.cog", "../cog/demo.cog"):
                    with self.assertRaises(ValueError):
                        inspect_routes(path, bad)
                archive(path, [b"cog/demo.cog", b"COG\\Demo.COG"])
                with self.assertRaisesRegex(ValueError, "Ambiguous"):
                    inspect_routes(path, "cog/demo.cog")

    def test_rejects_oversize_loose_input_and_corrupt_archive(self):
        with tempfile.TemporaryDirectory() as tmp:
            loose = Path(tmp) / "large.cog"
            with loose.open("wb") as output:
                output.truncate(1024 * 1024 + 1)
            with self.assertRaisesRegex(ValueError, "1 MiB"):
                inspect_routes(loose)
            packed = Path(tmp) / "bad.gob"
            archive(packed, [b"cog/demo.cog"])
            with packed.open("r+b") as output:
                output.seek(12 + len(SCRIPT) + 4)
                output.write(struct.pack("<I", 0))
            with self.assertRaisesRegex(ValueError, "byte range"):
                inspect_routes(packed, "cog/demo.cog")
