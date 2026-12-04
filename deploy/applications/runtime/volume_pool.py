"""Writable application volumes in a separately mounted Linux data pool."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
import subprocess
from contextlib import contextmanager
from pathlib import Path


MIB = 1024 * 1024
APP_ID = re.compile(r"[a-f0-9]{32}")
VOLUME_NAME = re.compile(r"[a-f0-9]{32}\.ext4(?:\.partial)?")
LOOP_DEVICE = re.compile(r"/dev/loop[0-9]+")
APP_UID = 10001
MIN_VOLUME_MIB = 24
INODES_PER_MIB = 16


class VolumeError(RuntimeError):
    """A runner cannot safely allocate, present or detach the volume."""


class VolumeCapacityError(VolumeError):
    """A verified data pool cannot fit the requested reservation."""

    def __init__(self, *, actual=None, limit=None):
        super().__init__("The executor data pool has no space for this reservation")
        self.actual = actual
        self.limit = limit


def checked_command(*args):
    try:
        return subprocess.run(
            [str(value) for value in args], check=True, capture_output=True,
            text=True, timeout=60, stdin=subprocess.DEVNULL,
        ).stdout
    except subprocess.CalledProcessError as error:
        raise VolumeError(error.stderr.strip() or f"{args[0]} rejected the operation") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise VolumeError(f"{args[0]} could not complete the operation") from error


def mount_details(path):
    """Return an exact mountpoint entry, excluding a containing mount."""
    try:
        result = subprocess.run(
            ["findmnt", "--json", "--mountpoint", str(path), "--output",
             "TARGET,SOURCE,FSTYPE,OPTIONS"], check=False, capture_output=True,
            text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
        if result.returncode == 1 and not result.stdout and not result.stderr:
            return None
        entries = json.loads(result.stdout)["filesystems"]
        if result.returncode or len(entries) != 1 or entries[0]["target"] != str(path):
            raise VolumeError("Cannot verify the exact mountpoint")
        return entries[0]
    except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
        raise VolumeError("Cannot verify the exact mountpoint") from error


class VolumePool:
    """The caller fences the old writer before detach, restore or replacement."""

    def __init__(self, root: Path, *, budget_mib: int, reserve_mib: int):
        if type(budget_mib) is not int or type(reserve_mib) is not int:
            raise ValueError("Volume pool limits must be whole MiB")
        if budget_mib < MIN_VOLUME_MIB or reserve_mib < MIN_VOLUME_MIB:
            raise ValueError("Set positive data and filesystem headroom limits")
        if not root.is_absolute() or root.resolve() != root or root == Path("/"):
            raise ValueError("Choose an absolute dedicated data mount without symlinks")
        self.root = root
        self.budget = budget_mib * MIB
        self.reserve = reserve_mib * MIB
        self.images = root / "images"
        self.mounts = root / "mounted"
        self._verify_pool()
        for child in (self.images, self.mounts):
            child.mkdir(mode=0o700, exist_ok=True)
            self._require_private_directory(child)

    @staticmethod
    def _require_private_directory(path):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise VolumeError("Volume directories must belong to root with mode 0700")

    def _verify_pool(self):
        if not (mount := mount_details(self.root)):
            raise VolumeError("The dedicated data pool is not mounted")
        source, filesystem = mount["source"], mount["fstype"]
        system_mount = mount_details(Path("/"))
        if (filesystem != "ext4" or not source.startswith("/dev/") or "[" in source
                or not system_mount or source == system_mount["source"]
                or "rw" not in mount["options"].split(",")):
            raise VolumeError("The data pool must be a dedicated writable ext4 device")
        self._require_private_directory(self.root)

    @contextmanager
    def _locked(self, mode=fcntl.LOCK_EX):
        self._verify_pool()
        descriptor = os.open(self.root / "pool.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "rb+") as lock:
            fcntl.flock(lock, mode)
            self._verify_pool()
            yield

    @staticmethod
    def _image_stat(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise VolumeError("The app volume has an unsafe owner or file type")
        return info

    @classmethod
    def _verify_image(cls, path):
        info = cls._image_stat(path)
        if info.st_blocks * 512 < info.st_size:
            raise VolumeError("The app volume is not fully allocated")
        return info.st_size

    def _allocated_bytes(self):
        allocated = {}
        for entry in self.images.iterdir():
            if not VOLUME_NAME.fullmatch(entry.name):
                raise VolumeError("The data pool contains an untracked allocation")
            app_id = entry.name.partition(".")[0]
            allocated[app_id] = allocated.get(app_id, 0) + self._verify_image(entry)
        return allocated

    @contextmanager
    def reservations(self):
        """Hold a stable allocation view while the caller reads workload intents."""
        with self._locked(fcntl.LOCK_SH | fcntl.LOCK_NB):
            yield self._allocated_bytes()

    def _require_budget(self, total):
        if total > self.budget:
            raise VolumeCapacityError(actual=(total + MIB - 1) // MIB, limit=self.budget // MIB)

    def _reserve(self, size):
        self._require_budget(sum(self._allocated_bytes().values()) + size)
        available = os.statvfs(self.root)
        if available.f_bavail * available.f_frsize < size + self.reserve or available.f_favail < 8:
            raise VolumeCapacityError()

    def _paths(self, app_id):
        if not isinstance(app_id, str) or not APP_ID.fullmatch(app_id):
            raise ValueError("Expected a stable application ID")
        return self.images / f"{app_id}.ext4", self.mounts / app_id

    def _ensure_image(self, image, size_mib):
        size = size_mib * MIB
        try:
            if self._verify_image(image) != size:
                raise VolumeError("The existing volume does not match the approved reservation")
            if size > self.budget:
                self._require_budget(sum(self._allocated_bytes().values()))
            return
        except FileNotFoundError:
            pass
        partial = image.with_suffix(".ext4.partial")
        try:
            fd = os.open(partial, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as error:
            raise VolumeError("Incomplete allocation needs operator reconciliation") from error
        try:
            os.close(fd)
            self._reserve(size)
            checked_command("fallocate", "-l", size, partial)
            checked_command(
                "mkfs.ext4", "-q", "-F", "-m", "0", "-N", size_mib * INODES_PER_MIB,
                "-E", "nodiscard,lazy_itable_init=0,lazy_journal_init=0", partial,
            )
            if self._verify_image(partial) != size:
                raise VolumeError("The formatted image size differs from its reservation")
            with partial.open("rb") as formatted:
                os.fsync(formatted.fileno())
        except BaseException:
            partial.unlink()
            raise
        os.rename(partial, image)
        self._sync_directory(self.images)

    @staticmethod
    def _sync_directory(path):
        directory_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    @staticmethod
    def _verify_mount(path, image, entry):
        source = entry["source"]
        if (entry["fstype"] != "ext4" or not LOOP_DEVICE.fullmatch(source)
                or not {"rw", "nodev", "nosuid", "noexec"}.issubset(entry["options"].split(","))):
            raise VolumeError(f"Cannot use volume mount at {path.name}")
        match = json.loads(checked_command(
            "losetup", "--json", "--list", "--output", "NAME,BACK-FILE", source,
        ))["loopdevices"]
        if len(match) != 1 or match[0] != {"name": source, "back-file": str(image)}:
            raise VolumeError("The volume mount is backed by a different image")

    def attach(self, app_id: str, size_mib: int) -> Path:
        """Return the app-owned data directory for a single explicit bind mount."""
        if type(size_mib) is not int or size_mib < MIN_VOLUME_MIB:
            raise ValueError("Volume size is out of the executor policy")
        image, path = self._paths(app_id)
        with self._locked():
            self._ensure_image(image, size_mib)
            if not (entry := mount_details(path)):
                path.mkdir(mode=0o700, exist_ok=True)
                self._require_private_directory(path)
                checked_command("mount", "-t", "ext4", "-o", "loop,nosuid,nodev,noexec,nodiscard", image, path)
                entry = mount_details(path)
                if not entry:
                    raise VolumeError("The data mount did not become available")
            self._verify_mount(path, image, entry)
            path.chmod(0o700)
            self._require_private_directory(path)
            data = path / "data"
            try:
                data.mkdir(mode=0o700)
                os.chown(data, APP_UID, APP_UID)
            except FileExistsError:
                pass
            info = data.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != APP_UID or info.st_gid != APP_UID
                    or stat.S_IMODE(info.st_mode) != 0o700):
                raise VolumeError("The application's data directory is unavailable or unsafe")
            return data

    def detach(self, app_id: str):
        """Remove only the verified mount. The storage reservation remains held."""
        image, path = self._paths(app_id)
        with self._locked():
            if entry := mount_details(path):
                self._verify_image(image)
                self._verify_mount(path, image, entry)
                checked_command("umount", path)
                if mount_details(path):
                    raise VolumeError("The application volume remains mounted")

    def purge(self, app_id: str):
        """Unlink this stopped app's detached volume and interrupted allocation."""
        image, mount = self._paths(app_id)
        with self._locked():
            for directory in (self.images, self.mounts):
                self._require_private_directory(directory)
            if mount_details(mount):
                raise VolumeError("The application volume remains mounted")
            try:
                self._require_private_directory(mount)
                mount_exists = True
            except FileNotFoundError:
                mount_exists = False
            allocated = []
            for path in (image, image.with_suffix(".ext4.partial")):
                try:
                    self._image_stat(path)
                except FileNotFoundError:
                    continue
                if checked_command("losetup", "--associated", path).strip():
                    raise VolumeError("The application volume still has a loop device")
                allocated.append(path)
            if mount_exists:
                mount.rmdir()
            for path in allocated:
                path.unlink()
            self._sync_directory(self.images)
            self._sync_directory(self.mounts)
