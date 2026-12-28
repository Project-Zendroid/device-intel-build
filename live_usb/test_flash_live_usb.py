# SPDX-License-Identifier: Apache-2.0
"""Regression checks for capacity boundaries, GPTs and pre-write rejection."""

import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

import flash_live_usb as live

LINUX = "0fc63daf-8483-4772-8e79-3d69d8477de4"


def fixture(directory):
    payload = directory / "boot.img"
    payload.write_bytes(b"fixture boot payload")
    parts = [{"name": "boot_a", "size_bytes": 45 * live.MIB, "type_guid": LINUX,
              "image": "boot.img", "sha256": live.sha256(payload)},
             {"name": "userdata", "size_bytes": "remaining", "type_guid": LINUX},
             {"name": "config", "size_bytes": 8 * live.MIB, "type_guid": LINUX}]
    manifest = {"format": "zendroid-live-usb-v1", "partitions": parts}
    (directory / "manifest.json").write_text(json.dumps(manifest))
    return manifest


class LiveUsbTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.directory = Path(self.temp.name)
        self.manifest = fixture(self.directory)

    def tearDown(self):
        self.temp.cleanup()

    def test_capacity_threshold_before_package_or_target_writes(self):
        target = self.directory / "protected.img"
        target.write_bytes(b"must remain unchanged")
        for size in [0, 7 * live.GIB, live.MIN_BYTES - 512, live.MIN_BYTES - 1]:
            with self.subTest(size=size), self.assertRaisesRegex(ValueError, "小于 8 GiB"):
                live.main(["--image", str(target), "--size", str(size),
                           "--package", str(self.directory / "missing")])
            self.assertEqual(target.read_bytes(), b"must remain unchanged")

    def test_userdata_tracks_actual_capacity_and_fixed_sizes_stay_constant(self):
        layouts = [live.make_layout(self.manifest, n * live.GIB) for n in [8, 16, 128]]
        for before, after, growth in [(layouts[0], layouts[1], 8), (layouts[1], layouts[2], 112)]:
            self.assertEqual(after[1]["sectors"] - before[1]["sectors"], growth * live.GIB // 512)
            self.assertEqual(after[0]["start"], before[0]["start"])
            self.assertEqual(after[2]["sectors"], before[2]["sectors"])
        self.assertNotEqual(layouts[0][0]["uuid"], layouts[1][0]["uuid"])

    def test_non_mib_capacity_uses_remaining_space_with_less_than_mib_slack(self):
        size = 128035676160  # The actual attached 128 GB USB device capacity.
        layout = live.make_layout(self.manifest, size)
        last = layout[-1]
        slack = size // 512 - 33 - (last["start"] + last["sectors"])
        self.assertGreaterEqual(slack, 0)
        self.assertLess(slack, live.ALIGN)
        self.assertTrue(all(p["start"] % live.ALIGN == 0 for p in layout))

    @unittest.skipUnless(shutil.which("sgdisk"), "sgdisk provides independent GPT validation")
    def test_primary_and_backup_gpt_at_actual_end(self):
        for size in [8 * live.GIB, 16 * live.GIB, 128035676160]:
            with self.subTest(size=size):
                path = self.directory / "gpt.img"
                layout = live.make_layout(self.manifest, size)
                with path.open("wb") as stream:
                    stream.truncate(size)
                    for offset, data in live.gpt_bytes(layout, size):
                        stream.seek(offset)
                        stream.write(data)
                check = subprocess.run(["sgdisk", "--verify", str(path)], capture_output=True, text=True)
                self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
                self.assertIn("No problems found", check.stdout)
                with path.open("rb") as stream:
                    stream.seek(size - 512)
                    self.assertEqual(stream.read(8), b"EFI PART")

    def test_bad_payload_rejected_before_creating_target(self):
        (self.directory / "boot.img").write_bytes(b"corrupted")
        target = self.directory / "not-created.img"
        with self.assertRaisesRegex(ValueError, "校验失败"):
            live.main(["--image", str(target), "--size", "8GiB", "--package", str(self.directory)])
        self.assertFalse(target.exists())

    def test_existing_image_is_never_overwritten(self):
        target = self.directory / "existing.img"
        target.write_bytes(b"protected")
        with self.assertRaises(FileExistsError):
            live.main(["--image", str(target), "--size", "8GiB", "--package", str(self.directory), "--yes"])
        self.assertEqual(target.read_bytes(), b"protected")

    def test_sparse_raw_fill_and_dont_care_zero_old_data(self):
        block = 4096
        source = self.directory / "sparse.img"
        header = struct.pack("<I4H4I", live.SPARSE_MAGIC, 1, 0, 28, 12, block, 3, 3, 0)
        raw = b"R" * block
        source.write_bytes(header + struct.pack("<2H2I", live.RAW, 0, 1, 12 + block) + raw
                           + struct.pack("<2H2I", live.FILL, 0, 1, 16) + b"ABCD"
                           + struct.pack("<2H2I", live.SKIP, 0, 1, 12))
        self.assertEqual(live.image_size(source), 3 * block)
        target = io.BytesIO(b"X" * (3 * block + 32))
        count, digest = live.flash_image(target, source, 16, False, 3 * block)
        self.assertEqual(count, 3 * block)
        self.assertEqual(target.getvalue()[16:-16], raw + b"ABCD" * (block // 4) + bytes(block))
        self.assertEqual(target.getvalue()[:16] + target.getvalue()[-16:], b"X" * 32)

    def test_invalid_sparse_rejected_during_preflight(self):
        path = self.directory / "invalid.img"
        header = struct.pack("<I4H4I", live.SPARSE_MAGIC, 1, 0, 28, 12, 4096, 1, 1, 0)
        path.write_bytes(header + struct.pack("<2H2I", live.RAW, 0, 1, 4108) + b"truncated")
        with self.assertRaisesRegex(ValueError, "意外结束"):
            live.image_size(path)

    def test_write_bound_prevents_cross_partition_overwrite(self):
        target = io.BytesIO(b"unchanged")
        with self.assertRaisesRegex(ValueError, "分区边界"):
            live.flash_image(target, self.directory / "boot.img", 0, False, 1)
        self.assertEqual(target.getvalue(), b"unchanged")

    def test_dry_run_creates_no_target(self):
        target = self.directory / "preview.img"
        self.assertEqual(live.main(["--image", str(target), "--size", "8GiB", "--package",
                                    str(self.directory), "--dry-run"]), 0)
        self.assertFalse(target.exists())

    def test_full_file_path_writes_payload_and_both_gpt_copies(self):
        target = self.directory / "written.img"
        self.assertEqual(live.main(["--image", str(target), "--size", "8GiB",
                                    "--package", str(self.directory)]), 0)
        self.assertEqual(target.stat().st_size, 8 * live.GIB)
        with target.open("rb") as stream:
            stream.seek(live.MIB)
            self.assertEqual(stream.read(20), b"fixture boot payload")
            stream.seek(-512, 2)
            self.assertEqual(stream.read(8), b"EFI PART")

    def test_device_write_path_resets_userdata_edges_and_empty_partitions(self):
        target = self.directory / "device-simulation.img"
        layout = live.make_layout(self.manifest, live.MIN_BYTES)
        data = layout[1]
        start, length = data["start"] * 512, data["sectors"] * 512
        middle = start + length // 2
        with target.open("w+b") as stream:
            stream.truncate(live.MIN_BYTES)
            for offset in [start, start + length - 4096, middle, layout[2]["start"] * 512]:
                stream.seek(offset)
                stream.write(b"old filesystem signature")
            live.flash(stream, self.directory, layout, live.MIN_BYTES, sparse_file=False)
            for offset in [start, start + length - 4096, layout[2]["start"] * 512]:
                stream.seek(offset)
                self.assertEqual(stream.read(24), bytes(24))
            stream.seek(middle)
            self.assertEqual(stream.read(24), b"old filesystem signature")


if __name__ == "__main__":
    unittest.main()
