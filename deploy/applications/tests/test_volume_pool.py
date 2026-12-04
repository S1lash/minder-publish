"""Check the private runner's persistent volume boundary."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from volume_pool import MIB, VolumeCapacityError, VolumeError, VolumePool


FIRST_APP = "a" * 32
SECOND_APP = "b" * 32


class VolumePoolContract(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        with (patch.object(VolumePool, "_verify_pool"),
              patch.object(VolumePool, "_require_private_directory")):
            self.pool = VolumePool(Path(work.name).resolve(), budget_mib=48, reserve_mib=24)

    def test_fences_paths_and_external_mounts(self):
        with self.assertRaisesRegex(ValueError, "stable application ID"):
            self.pool.detach("../outside")
        image, mount = self.pool._paths(FIRST_APP)
        entry = {"fstype": "ext4", "source": "/dev/loop7", "options": "rw,nosuid,nodev,noexec"}
        with patch("volume_pool.checked_command", return_value=json.dumps({
            "loopdevices": [{"name": "/dev/loop7", "back-file": str(image.with_name("different.ext4"))}],
        })):
            with self.assertRaisesRegex(VolumeError, "different image"):
                self.pool._verify_mount(mount, image, entry)
        with self.assertRaisesRegex(VolumeError, "Cannot use volume mount"):
            self.pool._verify_mount(mount, image, entry | {"options": "rw,nosuid,nodev"})

    def test_requires_dedicated_ext4(self):
        entry = {"fstype": "ext4", "source": "/dev/vda1", "options": "rw"}
        with patch("volume_pool.mount_details", return_value=entry):
            with self.assertRaisesRegex(VolumeError, "dedicated writable ext4"):
                self.pool._verify_pool()

    def test_budget_counts_preexisting_backing_files_and_rejects_unknown_files(self):
        first, _ = self.pool._paths(FIRST_APP)
        first.touch()
        with patch.object(VolumePool, "_verify_image", return_value=24 * MIB):
            with self.assertRaises(VolumeCapacityError) as error:
                self.pool._reserve(25 * MIB)
        self.assertEqual((error.exception.actual, error.exception.limit), (49, 48))
        first.with_name("untracked.ext4").touch()
        with patch.object(VolumePool, "_verify_image", return_value=24 * MIB):
            with self.assertRaisesRegex(VolumeError, "untracked allocation"):
                self.pool._reserve(24 * MIB)

    def test_physical_pool_limits_do_not_invent_logical_capacity_values(self):
        for free, inodes in ((47, 40), (48, 7)):
            volume = SimpleNamespace(f_bavail=free, f_frsize=MIB, f_favail=inodes)
            with self.subTest(free=free, inodes=inodes), patch("volume_pool.os.statvfs", return_value=volume):
                with self.assertRaises(VolumeCapacityError) as error:
                    self.pool._reserve(24 * MIB)
                self.assertEqual((error.exception.actual, error.exception.limit), (None, None))

    def test_profile_larger_than_the_whole_pool_is_a_capacity_denial(self):
        with (patch.object(VolumePool, "_verify_pool"),
              patch.object(VolumePool, "_verify_image", side_effect=lambda path: path.stat().st_size)):
            with self.assertRaises(VolumeCapacityError) as error:
                self.pool.attach(FIRST_APP, 49)
        self.assertEqual((error.exception.actual, error.exception.limit), (49, 48))
        self.assertFalse(list(self.pool.images.iterdir()))

    def test_purge_preserves_other_allocations_and_requires_no_attached_loop(self):
        first, mount = self.pool._paths(FIRST_APP)
        second, _ = self.pool._paths(SECOND_APP)
        partial = first.with_suffix(".ext4.partial")
        for item in (first, second, partial):
            item.touch(mode=0o600)
        mount.mkdir(mode=0o700)

        with (patch.object(self.pool, "_verify_pool"),
              patch.object(self.pool, "_require_private_directory", side_effect=lambda path: path.stat()),
              patch.object(self.pool, "_image_stat", side_effect=lambda path: path.lstat()),
              patch("volume_pool.mount_details", return_value=None),
              patch("volume_pool.checked_command", return_value="/dev/loop7: in use") as command):
            with self.assertRaisesRegex(VolumeError, "loop device"):
                self.pool.purge(FIRST_APP)
            self.assertTrue(all(item.exists() for item in (first, partial, second, mount)))
            command.return_value = ""
            self.pool.purge(FIRST_APP)
            self.pool.purge(FIRST_APP)
        self.assertFalse(first.exists() or partial.exists() or mount.exists())
        self.assertTrue(second.exists())
