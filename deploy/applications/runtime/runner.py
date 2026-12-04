"""Local Docker executor for disposable runs with synthetic fixtures."""

import hashlib
import http.client
import json
import os
import posixpath
import re
import socket
import socketserver
import struct
import subprocess
import tarfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from persistent_relay import RelayPool

RUN_LABEL = "io.minder.publish.app-hosting-lab.run"
APP_LABEL = "io.minder.publish.app-hosting-lab.app"
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
NAME_PART = re.compile(r"[a-z0-9][a-z0-9_-]{0,59}")
RUNTIME_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}")
RELAY_IMAGE = "python:3.12-slim"
RELAY_BINARY_PATH = "/.publish-relay"
RELAY_USER = "65534:65534"
RELAY_MEMORY_MIB = 48
RELAY_CPU_MILLIS = 250
PORT = 8080
LOG_LIMIT = 8192
LOG_HISTORY_SIZE = 64
COMMAND_TIMEOUT = 15
HEALTH_TIMEOUT = 12
RELAY_TIMEOUT = 15
RELAY_CONNECTIONS = 8
ARCHIVE_METADATA_LIMIT = 64 * 1024
IMAGE_CONFIG_LIMIT = 4 * 1024 * 1024
ARCHIVE_MEMBER_LIMIT = 4096
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
IMAGE_MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
IMAGE_CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
IMAGE_LAYER_TYPES = {
    "application/vnd.oci.image.layer.v1.tar",
    "application/vnd.oci.image.layer.v1.tar+gzip",
    "application/vnd.oci.image.layer.v1.tar+zstd",
    "application/vnd.docker.image.rootfs.diff.tar",
    "application/vnd.docker.image.rootfs.diff.tar.gzip",
}
IMAGE_NAME_ANNOTATION = "io.containerd.image.name"
REFERENCE_NAME_ANNOTATION = "org.opencontainers.image.ref.name"

# Runs only in the trusted sidecar, with no host mounts or forwarded credentials.
RELAY_PROGRAM = """
import os
import socket
import threading

connection = socket.create_connection(("127.0.0.1", 8080), timeout=10)

def upload():
    try:
        while chunk := os.read(0, 65536):
            connection.sendall(chunk)
        connection.shutdown(socket.SHUT_WR)
    except OSError:
        pass

threading.Thread(target=upload, daemon=True).start()
try:
    while chunk := connection.recv(65536):
        remaining = memoryview(chunk)
        while remaining:
            remaining = remaining[os.write(1, remaining):]
except OSError:
    pass
"""


class RunnerError(RuntimeError):
    pass


class AppNotReady(RunnerError):
    """The workload exited or failed to answer its startup health check."""


def docker(*arguments, timeout=COMMAND_TIMEOUT, merge_stderr=False):
    try:
        return subprocess.check_output(
            ["docker", *arguments], stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE, timeout=timeout,
            text=True, encoding="utf-8", errors="replace",
        ).strip()
    except subprocess.CalledProcessError as error:
        message = (error.stderr or error.output or "Docker command failed").strip()
        raise RunnerError(message[-LOG_LIMIT:]) from None
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RunnerError(f"Docker {arguments[0]} failed: {error}") from None


def _archive_members(archive):
    members = {}
    for member in archive:
        name = posixpath.normpath(member.name)
        if (name in members or name.startswith("/") or ".." in member.name.split("/")
                or len(members) >= ARCHIVE_MEMBER_LIMIT):
            raise RunnerError("Docker archive has duplicate, unsafe, or too many members")
        members[name] = member
    return members


def _archive_metadata(archive, members, name, limit=ARCHIVE_METADATA_LIMIT):
    member = members[name]
    if not member.isfile() or member.size > limit:
        raise RunnerError(f"Docker archive metadata is not a bounded regular file: {name}")
    with archive.extractfile(member) as source:
        return source.read()


def _unique_json(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise RunnerError("Docker archive metadata has a duplicate JSON field")
    return values


def _image_digest(value):
    return "sha256:" + hashlib.sha256(value).hexdigest()


def _oci_blob(members, descriptor):
    digest = descriptor["digest"]
    size = descriptor["size"]
    if not isinstance(digest, str) or not IMAGE_ID.fullmatch(digest) or type(size) is not int or size < 0:
        raise RunnerError("OCI blob descriptor must have a sha256 digest and size")
    name = "blobs/sha256/" + digest[7:]
    member = members.get(name)
    if member is None or not member.isfile() or member.size != size:
        raise RunnerError("OCI blob does not match its descriptor size")
    return digest, name


def _oci_manifest(archive, members, config_id, config_size, layer_names, platform):
    layout = json.loads(_archive_metadata(archive, members, "oci-layout"), object_pairs_hook=_unique_json)
    index = json.loads(_archive_metadata(archive, members, "index.json"), object_pairs_hook=_unique_json)
    descriptors = index["manifests"]
    if (layout["imageLayoutVersion"] != "1.0.0" or index["schemaVersion"] != 2
            or index.get("mediaType", OCI_INDEX) != OCI_INDEX
            or not isinstance(descriptors, list) or not descriptors):
        raise RunnerError("Expected an OCI layout with one image manifest")
    manifest_id, manifest_type, tags = None, None, set()
    for descriptor in descriptors:
        digest, name = _oci_blob(members, descriptor)
        if (descriptor["mediaType"] not in IMAGE_MANIFEST_TYPES
                or manifest_id is not None and (digest, descriptor["mediaType"]) != (manifest_id, manifest_type)):
            raise RunnerError("Expected one OCI image manifest for this Linux platform")
        if "platform" in descriptor:
            member_platform = descriptor["platform"]
            if (member_platform["os"], member_platform["architecture"]) != platform:
                raise RunnerError("OCI manifest platform does not match the image config")
        annotations = descriptor.get("annotations") or {}
        if not isinstance(annotations, dict):
            raise RunnerError("OCI annotations must be an object")
        tag = annotations.get(IMAGE_NAME_ANNOTATION) or annotations.get(REFERENCE_NAME_ANNOTATION)
        if tag:
            if not isinstance(tag, str):
                raise RunnerError("OCI image reference must be a string")
            tags.add(tag)
        manifest_id, manifest_type = digest, descriptor["mediaType"]

    encoded = _archive_metadata(archive, members, name)
    if _image_digest(encoded) != manifest_id:
        raise RunnerError("OCI manifest bytes do not match their sha256 digest")
    manifest = json.loads(encoded, object_pairs_hook=_unique_json)
    if manifest["schemaVersion"] != 2 or manifest.get("mediaType", manifest_type) != manifest_type:
        raise RunnerError("Expected an OCI or Docker image manifest")
    config = manifest["config"]
    digest, config_name = _oci_blob(members, config)
    if (config["mediaType"] not in IMAGE_CONFIG_TYPES or digest != config_id or config["size"] != config_size
            or _image_digest(_archive_metadata(archive, members, config_name, IMAGE_CONFIG_LIMIT)) != config_id):
        raise RunnerError("OCI manifest config does not match the Docker archive config")

    layers = manifest["layers"]
    if not isinstance(layers, list) or len(layers) != len(layer_names):
        raise RunnerError("OCI manifest does not match the Docker archive layers")
    for descriptor, layer_name in zip(layers, layer_names):
        digest, name = _oci_blob(members, descriptor)
        if descriptor["mediaType"] not in IMAGE_LAYER_TYPES or name != layer_name:
            raise RunnerError("OCI manifest does not match the Docker archive layer order")
        calculated = hashlib.sha256()
        with archive.extractfile(members[name]) as source:
            while chunk := source.read(1024 * 1024):
                calculated.update(chunk)
        if digest != "sha256:" + calculated.hexdigest():
            raise RunnerError("OCI layer bytes do not match their sha256 digest")
    return manifest_id, tags


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        if self.server.pool is not None:
            try:
                self.server.pool.transfer(self.request, RELAY_TIMEOUT)
            except OSError:
                # A reset prevents a truncated close-delimited response from looking complete.
                try:
                    self.request.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                finally:
                    self.request.close()
            return
        # The timer also bounds a peer that sends traffic indefinitely.
        self.request.settimeout(RELAY_TIMEOUT)
        process = subprocess.Popen(
            self.server.command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )

        def expire():
            process.kill()
            try:
                self.request.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def upload():
            try:
                while chunk := self.request.recv(65536):
                    process.stdin.write(chunk)
                    process.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass

        timer = threading.Timer(RELAY_TIMEOUT, expire)
        sender = threading.Thread(target=upload, daemon=True)
        timer.start()
        sender.start()
        try:
            while chunk := process.stdout.read1(65536):
                self.request.sendall(chunk)
        except OSError:
            pass
        finally:
            timer.cancel()
            expire()
            process.stdout.close()
            process.wait()
            sender.join()


class RelayServer(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, command, *, persistent=False):
        super().__init__(("127.0.0.1", 0), RelayHandler)
        self.command = tuple(command)
        self.connections = threading.BoundedSemaphore(RELAY_CONNECTIONS)
        self.pool = RelayPool(self.command) if persistent else None
        self.daemon_threads = not persistent

    def server_close(self):
        if self.pool is not None:
            self.pool.close()
        super().server_close()

    def process_request(self, request, client_address):
        # Reject excess connections before allocating handler threads.
        if not self.connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()


class Runner:
    """Each prefix identifies a single hosting process, or its later cleanup."""

    def __init__(self, prefix: str):
        self.prefix = self._name_part(prefix)
        self.runtime = os.getenv("PUBLISH_RUNNER_DOCKER_RUNTIME", "")
        if self.runtime and not RUNTIME_NAME.fullmatch(self.runtime):
            raise ValueError("PUBLISH_RUNNER_DOCKER_RUNTIME must name a configured Docker runtime")
        self.relay_binary = None
        if binary := os.getenv("PUBLISH_RUNNER_RELAY_BINARY"):
            self.relay_binary = self._relay_binary_path(binary)
        transport = os.getenv("PUBLISH_RUNNER_RELAY_TRANSPORT", "")
        if transport not in ("", "persistent") or transport and self.relay_binary is None:
            raise ValueError("PUBLISH_RUNNER_RELAY_TRANSPORT=persistent requires a static relay binary")
        self.persistent_relay = transport == "persistent"
        self._lock = threading.RLock()
        self._relays = {}
        self._history = OrderedDict()

    @staticmethod
    def _name_part(value):
        if not isinstance(value, str) or not NAME_PART.fullmatch(value):
            raise ValueError("Expected a Docker name component of up to 60 lowercase characters")
        return value

    @staticmethod
    def _relay_binary_path(value):
        try:
            binary = Path(value).expanduser().resolve(strict=True)
            if not binary.is_file() or not binary.stat().st_mode & 0o001:
                raise ValueError
        except (OSError, RuntimeError, ValueError) as error:
            raise ValueError("PUBLISH_RUNNER_RELAY_BINARY must point to a world-executable file") from error
        if any(character in str(binary) for character in ',"\r\n'):
            raise ValueError("PUBLISH_RUNNER_RELAY_BINARY contains an unsupported mount character")
        return binary

    def _name(self, app_id, role):
        return f"{self.prefix}-{self._name_part(app_id)}-{role}"

    def _labels(self, app_id):
        return ("--label", f"{RUN_LABEL}={self.prefix}", "--label", f"{APP_LABEL}={app_id}")

    def _app_logs(self, container_id):
        return docker("container", "logs", "--tail", "50", container_id, merge_stderr=True)[-LOG_LIMIT:]

    def _remember(self, app_id, message):
        self._history[app_id] = message[-LOG_LIMIT:]
        self._history.move_to_end(app_id)
        if len(self._history) > LOG_HISTORY_SIZE:
            self._history.popitem(last=False)

    def _owned_names(self, kind):
        columns = "{{.Names}}" if kind == "container" else "{{.Name}}"
        flags = ["--all"] if kind == "container" else []
        names = docker(kind, "ls", *flags, "--filter", f"label={RUN_LABEL}={self.prefix}",
                       "--format", columns).splitlines()
        return {name for name in names if name.startswith(f"{self.prefix}-")}

    def platform(self) -> str:
        name, arch, version = docker(
            "info", "--format", "{{.OSType}} {{.Architecture}} {{.ServerVersion}}",
        ).split()
        arch = {"aarch64": "arm64", "x86_64": "amd64"}.get(arch, arch)
        return f"{name}/{arch} (Docker {version})"

    @staticmethod
    def _inspect_image(reference, *, allow_missing=False):
        try:
            return json.loads(docker("image", "inspect", "--format", "{{json .}}", reference))
        except RunnerError as error:
            if allow_missing and any(message in str(error) for message in ("No such image", "No such object")):
                return None
            raise

    def _verified_image_metadata(self, image, *, platform=None, diff_ids=None, allow_missing=False,
                                 alias_is_missing=False):
        if not isinstance(image, str) or not IMAGE_ID.fullmatch(image):
            raise RunnerError("An immutable sha256 Docker image ID is required")
        metadata = self._inspect_image(image, allow_missing=allow_missing)
        if metadata is None or alias_is_missing and metadata["Id"] != image:
            return None
        expected_platform = platform or tuple(self.platform().split()[0].split("/"))
        if image != metadata["Id"] or (metadata["Os"], metadata["Architecture"]) != expected_platform:
            raise RunnerError("Image ID or platform does not match the local Linux executor")
        if diff_ids is not None and (metadata["RootFS"]["Type"] != "layers"
                                     or (metadata["RootFS"]["Layers"] or []) != diff_ids):
            raise RunnerError("Loaded image layers do not match the archive config diff IDs")
        if (metadata.get("Config") or {}).get("Volumes"):
            raise RunnerError("Images must not declare their own writable Docker volumes")
        return metadata

    def _verify_image(self, image, *, platform=None, diff_ids=None, allow_missing=False):
        metadata = self._verified_image_metadata(image, platform=platform, diff_ids=diff_ids, allow_missing=allow_missing)
        return image if metadata is not None else None

    def remove_image(self, image):
        """Remove an exact unused image from the dedicated engine."""
        with self._lock:
            metadata = self._verified_image_metadata(image, allow_missing=True, alias_is_missing=True)
            if metadata is None:
                return
            candidates = docker("container", "ls", "--all", "--quiet", "--filter", f"ancestor={image}").splitlines()
            # An ancestor match can include a container using a different image that shares layers.
            if any(docker("container", "inspect", "--format", "{{.Image}}", container) == image
                   for container in candidates):
                raise RunnerError("An application container still references the image")
            # Removing an ID referenced by several tags requires force. Unlink
            # only its verified references instead, leaving parent images alone.
            references = set(metadata.get("RepoTags") or []) | set(metadata.get("RepoDigests") or [])
            references.difference_update(("<none>:<none>", "<none>@<none>"))
            for reference in sorted(references):
                if not reference or reference.startswith("-"):
                    raise RunnerError("Invalid Docker image reference")
                current = self._inspect_image(reference, allow_missing=True)
                if current is None:
                    continue
                if current["Id"] != image:
                    raise RunnerError("Docker image reference changed during cleanup")
                docker("image", "rm", "--no-prune", "--", reference)
            current = self._inspect_image(image, allow_missing=True)
            if current is not None and current["Id"] == image:
                docker("image", "rm", "--no-prune", "--", image)

    def import_image(self, path, *, before_load=None) -> str:
        """Verify a single-platform Docker save archive and return the engine's immutable image ID."""
        with self._lock:
            try:
                with tarfile.open(path, "r:*") as archive:
                    members = _archive_members(archive)
                    manifest = json.loads(_archive_metadata(archive, members, "manifest.json"), object_pairs_hook=_unique_json)
                    if not isinstance(manifest, list) or len(manifest) != 1:
                        raise RunnerError("Expected a Docker save archive with a single image")
                    entry = manifest[0]
                    config = _archive_metadata(archive, members, entry["Config"], IMAGE_CONFIG_LIMIT)
                    config_id = _image_digest(config)
                    parsed = json.loads(config, object_pairs_hook=_unique_json)
                    platform = (parsed["os"], parsed["architecture"])
                    if platform != tuple(self.platform().split()[0].split("/")):
                        raise RunnerError("Archive platform does not match the local Linux executor")
                    if (parsed.get("config") or {}).get("Volumes"):
                        raise RunnerError("Images must not declare their own writable Docker volumes")
                    diff_ids = parsed["rootfs"]["diff_ids"]
                    layers = entry["Layers"] if entry["Layers"] is not None else []
                    if (parsed["rootfs"]["type"] != "layers" or not isinstance(diff_ids, list)
                            or not all(isinstance(digest, str) and IMAGE_ID.fullmatch(digest) for digest in diff_ids)
                            or not isinstance(layers, list) or len(layers) != len(diff_ids)
                            or not all(isinstance(name, str) and name in members for name in layers)):
                        raise RunnerError("Docker archive layers do not match its config diff IDs")
                    archive_tags = entry.get("RepoTags")
                    if archive_tags is not None and (not isinstance(archive_tags, list)
                            or not all(isinstance(tag, str) for tag in archive_tags)):
                        raise RunnerError("Docker archive tags must be strings")
                    tags = set(archive_tags or [])
                    manifest_id = None
                    if "index.json" in members or "oci-layout" in members:
                        manifest_id, oci_tags = _oci_manifest(archive, members, config_id, len(config), layers, platform)
                        tags.update(oci_tags)
            except (tarfile.TarError, OSError, AttributeError, KeyError, TypeError, ValueError) as error:
                raise RunnerError(f"Invalid Docker save archive: {error}") from None

            candidates = {config_id, manifest_id} if manifest_id else {config_id}
            for tag in sorted(tags):
                present = docker("image", "ls", "--no-trunc", "--quiet", "--filter", f"reference={tag}")
                if set(present.splitlines()) - candidates:
                    raise RunnerError(f"Import would replace an existing Docker tag: {tag}")
            if before_load is not None:
                existing = {
                    candidate for candidate in candidates
                    if (metadata := self._inspect_image(candidate, allow_missing=True)) is not None
                    and metadata["Id"] == candidate
                }
                before_load(candidates, existing)
            load_result = docker("image", "load", "--input", str(path), timeout=120)
            # Containerd can import metadata and report unpack failure on stdout with exit status zero.
            if any(line.startswith("Error unpacking image ") for line in load_result.splitlines()):
                raise RunnerError("Docker could not unpack the image layers")
            if manifest_id:
                verified = self._verify_image(manifest_id, platform=platform, diff_ids=diff_ids, allow_missing=True)
                if verified is not None:
                    return verified
            return self._verify_image(config_id, platform=platform, diff_ids=diff_ids)

    def _restrictions(self, memory_mib, cpu_millis):
        return [
            "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true",
            "--user", "10001:10001", "--pids-limit", "64", "--no-healthcheck",
            "--memory", f"{memory_mib}m", "--memory-swap", f"{memory_mib}m",
            "--cpus", f"{cpu_millis / 1000:.3f}", "--shm-size", "8m",
            "--log-driver", "local", "--log-opt", "max-size=64k", "--log-opt", "max-file=2",
            "--pull", "never",
        ]

    def _require_health(self, port, container):
        deadline = time.monotonic() + HEALTH_TIMEOUT
        while time.monotonic() < deadline:
            if docker("container", "inspect", "--format", "{{.State.Running}}", container) != "true":
                raise AppNotReady("App process exited before /healthz became ready")
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            try:
                connection.request("GET", "/healthz", headers={"Connection": "close"})
                if connection.getresponse().status == 200:
                    return
            except (OSError, http.client.HTTPException):
                pass
            finally:
                connection.close()
            time.sleep(0.2)
        raise AppNotReady("App did not return HTTP 200 from /healthz before the startup deadline")

    def start(self, app_id: str, image: str, memory_mib: int, cpu_millis: int, persistent: bool,
              *, volume_nocopy: bool = False) -> str:
        if type(memory_mib) is not int or memory_mib < 16:
            raise ValueError("Memory must be at least 16 MiB")
        if type(cpu_millis) is not int or cpu_millis < 10:
            raise ValueError("CPU must be at least 10 millicores")
        if type(persistent) is not bool:
            raise ValueError("Persistence must be a boolean")

        with self._lock:
            container = self._name(app_id, "app")
            relay_name = self._name(app_id, "relay")
            if {container, relay_name} & self._owned_names("container"):
                raise RunnerError("App process already exists. Stop it before starting another")
            image = self._verify_image(image)
            runtime_flags = ["--runtime", self.runtime] if self.runtime else []
            relay_mount = []
            if self.relay_binary is None:
                relay_image = docker("image", "inspect", "--format", "{{.Id}}", RELAY_IMAGE)
                self._verify_image(relay_image)
            else:
                relay_mount = ["--mount", f"type=bind,src={self.relay_binary},dst={RELAY_BINARY_PATH},readonly"]
            volume_flags = []
            if persistent:
                volume = self._name(app_id, "data")
                docker("volume", "create", *self._labels(app_id), volume)
                if volume not in self._owned_names("volume"):
                    raise RunnerError("Existing Docker volume belongs to another run")
                options = ",volume-nocopy" if volume_nocopy else ""
                volume_flags = ["--mount", f"type=volume,src={volume},dst=/data{options}"]

            self._history.pop(app_id, None)
            try:
                container_id = docker("run", "-d", "--name", container, *self._labels(app_id),
                       *runtime_flags,
                       *self._restrictions(memory_mib, cpu_millis), "--network", "none",
                       *volume_flags, *relay_mount, image)
                if self.relay_binary is None:
                    relay_id = docker("run", "-d", "--name", relay_name, *self._labels(app_id),
                           *runtime_flags, *self._restrictions(RELAY_MEMORY_MIB, RELAY_CPU_MILLIS),
                           "--network", f"container:{container_id}",
                           "--entrypoint", "python", relay_image, "-c", "import time; time.sleep(31536000)")
                    relay_command = ["docker", "exec", "-i", relay_id, "python", "-c", RELAY_PROGRAM]
                else:
                    relay_command = ["docker", "exec", "-i", "--user", RELAY_USER, container_id, RELAY_BINARY_PATH]
                    if self.persistent_relay:
                        relay_command.append("--stdio")
                relay = RelayServer(relay_command, persistent=self.persistent_relay)
                self._relays[app_id] = relay
                threading.Thread(target=relay.serve_forever, daemon=True).start()
                port = relay.server_address[1]
                self._require_health(port, container_id)
            except (RunnerError, OSError) as error:
                try:
                    logs = self.logs(app_id)
                except RunnerError as log_error:
                    logs = f"Log capture failed: {log_error}"
                try:
                    self.stop(app_id)
                except RunnerError as stop_error:
                    message = f"Start failed: {error}\nCleanup failed: {stop_error}"
                else:
                    message = f"Start failed: {error}"
                self._remember(app_id, f"{message}\n{logs}".strip())
                if isinstance(error, AppNotReady):
                    raise
                raise RunnerError(message) from error
            return f"http://127.0.0.1:{port}"

    def stop(self, app_id: str):
        with self._lock:
            container = self._name(app_id, "app")
            relay_name = self._name(app_id, "relay")
            relay = self._relays.pop(app_id, None)
            if relay:
                relay.shutdown()
                relay.server_close()

            names = self._owned_names("container")
            if container in names:
                try:
                    self._remember(app_id, self._app_logs(container))
                except RunnerError:
                    pass
            failures = []
            for name in (relay_name, container):
                if name not in names:
                    continue
                try:
                    docker("container", "stop", "--time", "2", name)
                    docker("container", "rm", name)
                except RunnerError as error:
                    failures.append(f"{name}: {error}")
            if failures:
                raise RunnerError("\n".join(failures))

    def logs(self, app_id: str) -> str:
        with self._lock:
            container = self._name(app_id, "app")
            if container in self._owned_names("container"):
                return self._app_logs(container)
            return self._history.get(app_id, "")

    def forget_logs(self, app_id: str):
        with self._lock:
            self._history.pop(app_id, None)

    def cleanup(self):
        with self._lock:
            app_ids = set(self._relays)
            for name in self._owned_names("container"):
                app_ids.add(docker("container", "inspect", "--format", f'{{{{index .Config.Labels "{APP_LABEL}"}}}}', name))
            failures = []
            for app_id in app_ids:
                try:
                    self.stop(app_id)
                except (RunnerError, ValueError) as error:
                    failures.append(str(error))
            for volume in self._owned_names("volume"):
                try:
                    docker("volume", "rm", volume)
                except RunnerError as error:
                    failures.append(str(error))
            if failures:
                raise RunnerError("\n".join(failures))
