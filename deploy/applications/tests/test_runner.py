import gzip
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from runner import Runner, RunnerError


OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
TAG = "publish-runner-test:text-stats"
OTHER_DIGEST = "sha256:" + "a" * 64


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def blob_name(identifier):
    return "blobs/sha256/" + identifier.removeprefix("sha256:")


def descriptor(data, media_type):
    return {"digest": digest(data), "size": len(data), "mediaType": media_type}


def json_bytes(value):
    return json.dumps(value).encode()


class ImageFixture:
    def __init__(self, *, oci=False):
        with io.BytesIO() as data:
            with tarfile.open(fileobj=data, mode="w") as archive:
                content = b"synthetic image layer"
                member = tarfile.TarInfo("fixture")
                member.size = len(content)
                archive.addfile(member, io.BytesIO(content))
            layer = data.getvalue()
        self.diff_ids = [digest(layer)]
        self.config = json_bytes({
            "architecture": "amd64", "os": "linux", "config": {},
            "rootfs": {"type": "layers", "diff_ids": self.diff_ids},
        })
        self.config_id = digest(self.config)
        self.manifest_id = None
        if oci:
            layer = gzip.compress(layer, mtime=0)
            config_name, layer_name = blob_name(self.config_id), blob_name(digest(layer))
            manifest = json_bytes({
                "schemaVersion": 2, "mediaType": OCI_MANIFEST,
                "config": descriptor(self.config, OCI_CONFIG), "layers": [descriptor(layer, OCI_LAYER)],
            })
            self.manifest_id = digest(manifest)
            self.index_entry = descriptor(manifest, OCI_MANIFEST) | {
                "annotations": {
                    "io.containerd.image.name": "docker.io/library/" + TAG,
                    "org.opencontainers.image.ref.name": "text-stats",
                },
            }
            self.members = {"oci-layout": json_bytes({"imageLayoutVersion": "1.0.0"})}
            self.members[blob_name(self.manifest_id)] = manifest
            self.write_index()
        else:
            config_name, layer_name = self.config_id[7:] + ".json", "legacy/layer.tar"
            self.members = {}
        self.layer_name = layer_name
        self.members.update({
            "manifest.json": json_bytes([{"Config": config_name, "RepoTags": [TAG], "Layers": [layer_name]}]),
            config_name: self.config,
            layer_name: layer,
        })

    def write_index(self):
        self.members["index.json"] = json_bytes({
            "schemaVersion": 2, "mediaType": OCI_INDEX, "manifests": [self.index_entry],
        })

    def metadata(self, image_id, **overrides):
        return {
            "Id": image_id, "Os": "linux", "Architecture": "amd64", "Config": {},
            "RootFS": {"Type": "layers", "Layers": self.diff_ids},
        } | overrides

    def save(self, path):
        with tarfile.open(path, "w") as archive:
            for name, data in self.members.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))


class ImageImportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.archive = Path(temporary.name) / "image.tar"
        self.commands = []
        self.present = {}
        self.images = {}
        self.load_result = "Loaded image: unexpected-mutable-tag"
        with patch.dict(os.environ, {"PUBLISH_RUNNER_DOCKER_RUNTIME": "", "PUBLISH_RUNNER_RELAY_BINARY": "",
                                     "PUBLISH_RUNNER_RELAY_TRANSPORT": ""}):
            self.executor = Runner("test-image")
        platform = patch.object(self.executor, "platform", return_value="linux/amd64 (Docker 29.0)")
        docker = patch("runner.docker", side_effect=self.run_docker)
        for mock in (platform, docker):
            mock.start()
            self.addCleanup(mock.stop)

    def run_docker(self, *arguments, **options):
        self.commands.append(arguments)
        command = arguments[:2]
        if command == ("image", "ls"):
            return self.present.get(arguments[-1], "")
        if command == ("image", "load"):
            return self.load_result
        if command == ("image", "inspect"):
            identifier = arguments[-1]
            if identifier not in self.images:
                raise RunnerError(f"Error response from daemon: No such image: {identifier}")
            return json.dumps(self.images[identifier])
        self.fail(f"Unexpected command: {arguments}")

    def import_fixture(self, image):
        image.save(self.archive)
        return self.executor.import_image(self.archive)

    def test_classic_archive_uses_config_id(self):
        image = ImageFixture()
        self.images[image.config_id] = image.metadata(image.config_id)
        self.assertEqual(self.import_fixture(image), image.config_id)
        self.assertEqual(self.commands[-1][-1], image.config_id)

    def test_oci_archive_uses_manifest_id_on_containerd(self):
        image = ImageFixture(oci=True)
        self.images[image.manifest_id] = image.metadata(image.manifest_id)
        self.present[f"reference={TAG}"] = image.manifest_id
        self.assertEqual(self.import_fixture(image), image.manifest_id)
        self.assertEqual(self.commands[-1][-1], image.manifest_id)

    def test_oci_archive_falls_back_to_config_id_on_classic_engine(self):
        image = ImageFixture(oci=True)
        self.images[image.config_id] = image.metadata(image.config_id)
        self.assertEqual(self.import_fixture(image), image.config_id)
        self.assertEqual([call[-1] for call in self.commands[-2:]], [image.manifest_id, image.config_id])

    def test_remove_image_checks_exact_alias_ownership_without_force(self):
        image = ImageFixture()
        second_tag = "publish-runner-test:second"
        image_id = image.config_id
        metadata = image.metadata(image_id, RepoTags=[TAG, second_tag], RepoDigests=[])
        self.images = {image_id: metadata, TAG: metadata, second_tag: metadata}
        users = "container-id"

        def remove(*arguments, **options):
            if arguments[:2] == ("container", "ls"):
                return users
            if arguments[:2] == ("container", "inspect"):
                self.assertEqual(arguments[2:], ("--format", "{{.Image}}", users))
                return image_id
            if arguments[:2] == ("image", "rm"):
                self.assertEqual(arguments[2:4], ("--no-prune", "--"))
                self.commands.append(arguments)
                del self.images[arguments[-1]]
                return ""
            return self.run_docker(*arguments, **options)

        with patch("runner.docker", side_effect=remove):
            with self.assertRaisesRegex(RunnerError, "still references"):
                self.executor.remove_image(image_id)
            users = ""
            self.images[second_tag] = image.metadata(OTHER_DIGEST)
            with self.assertRaisesRegex(RunnerError, "reference changed"):
                self.executor.remove_image(image_id)
            self.assertTrue({image_id, TAG, second_tag} <= self.images.keys())
            self.images[second_tag] = metadata
            self.executor.remove_image(image_id)
            self.executor.remove_image(image_id)
        removed = [command[-1] for command in self.commands if command[:2] == ("image", "rm")]
        self.assertEqual(removed, [second_tag, TAG, image_id])

    def test_remove_image_allows_live_containers_using_only_a_descendant(self):
        image = ImageFixture()
        image_id = image.config_id
        child_id = OTHER_DIGEST
        self.images = {image_id: image.metadata(image_id), child_id: image.metadata(child_id)}

        def remove(*arguments, **options):
            if arguments[:2] == ("container", "ls"):
                self.assertEqual(arguments[-1], f"ancestor={image_id}")
                return "child-container"
            if arguments[:2] == ("container", "inspect"):
                self.assertEqual(arguments[2:], ("--format", "{{.Image}}", "child-container"))
                return child_id
            if arguments[:2] == ("image", "rm"):
                self.assertEqual(arguments, ("image", "rm", "--no-prune", "--", image_id))
                del self.images[image_id]
                return ""
            return self.run_docker(*arguments, **options)

        with patch("runner.docker", side_effect=remove):
            self.executor.remove_image(image_id)
        self.assertEqual(set(self.images), {child_id})

    def test_modified_manifest_and_layer_are_rejected_before_import(self):
        for member in ("manifest", "layer"):
            with self.subTest(member=member):
                image = ImageFixture(oci=True)
                path = blob_name(image.manifest_id) if member == "manifest" else image.layer_name
                image.members[path] = b"!" + image.members[path][1:]
                with self.assertRaisesRegex(RunnerError, f"OCI {member} bytes"):
                    self.import_fixture(image)
                self.assertEqual(self.commands, [])

    def test_valid_oci_config_blob_must_match_docker_config(self):
        image = ImageFixture(oci=True)
        other = json_bytes(json.loads(image.config) | {"config": {"Cmd": ["different"]}})
        image.members[blob_name(digest(other))] = other
        manifest = json.loads(image.members[blob_name(image.manifest_id)])
        manifest["config"] = descriptor(other, OCI_CONFIG)
        encoded = json_bytes(manifest)
        image.members[blob_name(digest(encoded))] = encoded
        image.index_entry.update(descriptor(encoded, OCI_MANIFEST))
        image.write_index()
        with self.assertRaisesRegex(RunnerError, "config does not match"):
            self.import_fixture(image)
        self.assertEqual(self.commands, [])

    def test_oci_platform_must_match_config(self):
        image = ImageFixture(oci=True)
        image.index_entry["platform"] = {"os": "linux", "architecture": "arm64"}
        image.write_index()
        with self.assertRaisesRegex(RunnerError, "manifest platform does not match"):
            self.import_fixture(image)
        self.assertEqual(self.commands, [])

    def test_inspect_mismatch_does_not_fall_back_or_use_loaded_tag(self):
        for overrides in ({"RootFS": {"Type": "layers", "Layers": [OTHER_DIGEST]}},
                          {"Id": OTHER_DIGEST}, {"Architecture": "arm64"}):
            with self.subTest(overrides=overrides):
                image = ImageFixture(oci=True)
                self.images[image.manifest_id] = image.metadata(image.manifest_id, **overrides)
                self.images[image.config_id] = image.metadata(image.config_id)
                previous = len(self.commands)
                with self.assertRaisesRegex(RunnerError, "does not match|do not match"):
                    self.import_fixture(image)
                inspections = [call[-1] for call in self.commands[previous:] if call[:2] == ("image", "inspect")]
                self.assertEqual(inspections, [image.manifest_id])

    def test_unexpected_oci_tag_cannot_replace_existing_image(self):
        image = ImageFixture(oci=True)
        hidden_tag = "registry.example/app:other"
        image.index_entry["annotations"]["io.containerd.image.name"] = hidden_tag
        image.write_index()
        self.present[f"reference={hidden_tag}"] = OTHER_DIGEST
        with self.assertRaisesRegex(RunnerError, "would replace an existing Docker tag"):
            self.import_fixture(image)
        self.assertFalse(any(call[:2] == ("image", "load") for call in self.commands))

    def test_containerd_unpack_error_with_successful_exit_is_rejected(self):
        image = ImageFixture(oci=True)
        self.load_result += "\nError unpacking image unexpected-mutable-tag: wrong diff id"
        self.images[image.manifest_id] = image.metadata(image.manifest_id)
        with self.assertRaisesRegex(RunnerError, "could not unpack"):
            self.import_fixture(image)
        self.assertFalse(any(call[:2] == ("image", "inspect") for call in self.commands))
