import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
import runpy
import shutil
import stat
import subprocess

import pytest


DEPLOY = Path(__file__).resolve().parents[1] / "deploy" / "applications"
INSTALLER = runpy.run_path(str(DEPLOY / "runner_admin.py"))


def runner_network(subnet="192.168.172.0/29", gateway="192.168.172.1", **changes):
    return {
        "Name": "minder-publish-runner-link",
        "Driver": "bridge",
        "Internal": True,
        "EnableIPv6": False,
        "Labels": {"io.minder.publish.network": "runner"},
        "IPAM": {"Config": [{"Subnet": subnet, "Gateway": gateway}]},
    } | changes


def test_preflight_rejects_an_untrusted_installation_parent_before_host_commands(monkeypatch):
    preflight = INSTALLER["host_preflight"]
    monkeypatch.setattr(INSTALLER["os"], "geteuid", lambda: 0)
    linux = SimpleNamespace(sysname="Linux", machine="x86_64")
    monkeypatch.setattr(INSTALLER["os"], "uname", lambda: linux)
    parents = []

    def reject_untrusted_parent(path):
        parents.append(path)
        raise SystemExit("Unsafe ownership or mode")

    monkeypatch.setitem(preflight.__globals__, "safe", reject_untrusted_parent)
    with pytest.raises(SystemExit, match="Unsafe ownership or mode"):
        preflight()
    assert parents == [INSTALLER["OPT"].parent]


def test_gvisor_package_extracts_into_a_private_directory(tmp_path, monkeypatch):
    extract = INSTALLER["runsc_package"]
    package = tmp_path / "download.deb"
    package.write_bytes(b"verified synthetic package")
    lock = {"deb_sha256": hashlib.sha256(package.read_bytes()).hexdigest()}

    def verify_directory(command, flag, archive, destination):
        assert (command, flag) == ("dpkg-deb", "--extract")
        assert archive.read_bytes() == package.read_bytes()
        assert stat.S_IMODE(destination.stat().st_mode) == 0o700

    monkeypatch.setitem(extract.__globals__, "owned_write", Path.write_bytes)
    monkeypatch.setitem(extract.__globals__, "run", verify_directory)
    assert extract(package, lock, tmp_path) == tmp_path / "gvisor/usr/bin/runsc"


def test_runner_bridge_uses_only_its_owned_private_subnet():
    parse = INSTALLER["runner_network"]
    assert parse(runner_network()) == ("192.168.172.0/29", "192.168.172.1", "192.168.172.2")
    for unusable in (
        runner_network(Labels={}),
        runner_network(Internal=False),
        runner_network(EnableIPv6=True),
        runner_network(subnet="8.8.8.0/24", gateway="8.8.8.1"),
        runner_network(gateway="192.168.172.3"),
    ):
        with pytest.raises(SystemExit):
            parse(unusable)


def test_enabled_overlay_pins_peer_and_restricts_proxy_trust():
    env = INSTALLER["compose_environment"]("192.168.172.2", "192.168.173.0/24")
    assert env == (
        "PUBLISH_APPLICATIONS_CONTROLLER_IP=192.168.172.2\n"
        "PUBLISH_APPLICATIONS_PROXY_CIDR=192.168.173.0/24\n"
    )
    config = INSTALLER["controller_config"]("publish.example.com", "192.168.172.1", "ab" * 32)
    assert config["url"] == "https://192.168.172.1:9843"
    assert config["app_domain"] == "publish.example.com"
    assert config["app_origin_mode"] == "wildcard"
    assert config["peer_sha256"] == "ab" * 32
    assert config["staging_dir"] == "/app-staging"


def test_installation_reuses_the_base_hostname_validator():
    expect = INSTALLER["public_domain"]
    assert expect("PUBLISH_BASE_URL=https://publish.example.com\nPUBLISH_CONTENT_DOMAIN=publish.example.com\n") == "publish.example.com"
    with pytest.raises(ValueError, match="must equal"):
        expect("PUBLISH_BASE_URL=https://publish.example.com\nPUBLISH_CONTENT_DOMAIN=other.example.com\n")


def test_compose_keeps_default_stack_and_pins_enabled_network(tmp_path):
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose is required for configuration rendering")
    shutil.copyfile(DEPLOY.parents[1] / "compose.yaml", tmp_path / "compose.yaml")
    shutil.copyfile(DEPLOY.parents[1] / ".env.example", tmp_path / ".env")
    shutil.copyfile(DEPLOY / "compose.applications.yaml", tmp_path / "compose.applications.yaml")
    (tmp_path / "runner.env").write_text(INSTALLER["compose_environment"]("192.168.172.2", "192.168.173.0/24"))
    command = [docker, "compose", "--env-file", ".env", "-f", "compose.yaml"]

    def render(extra):
        result = subprocess.run(command + extra + ["config", "--format", "json"], cwd=tmp_path,
                                capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    base = render([])
    assert base["services"]["app"]["environment"]["PUBLISH_APP_HOSTING"] == "disabled"
    assert "runner" not in base["networks"] and "ports" not in base["services"]["app"]
    assert set(base["services"]["app"]["networks"]) == {"backend"}

    enabled = render(["--env-file", "runner.env", "-f", "compose.applications.yaml"])
    app = enabled["services"]["app"]
    assert app["environment"]["PUBLISH_APP_HOSTING"] == "enabled"
    assert app["environment"]["PUBLISH_TRUSTED_PROXIES"] == "192.168.173.0/24"
    assert app["networks"]["runner"]["ipv4_address"] == "192.168.172.2"
    assert "ports" not in app
    assert enabled["services"]["proxy"] == base["services"]["proxy"]
    assert enabled["volumes"] == base["volumes"]
    assert enabled["networks"]["runner"]["name"] == "minder-publish-runner-link"
    assert enabled["networks"]["runner"]["external"] is True
    mounts = {item["target"]: item for item in app["volumes"]}
    assert mounts["/run/publish-runner"]["read_only"]
    assert not mounts["/run/publish-runner"]["bind"]["create_host_path"]
    assert not mounts["/app-staging"]["bind"]["create_host_path"]


def test_installation_restores_previous_code_if_configuration_fails(tmp_path, monkeypatch):
    activate = INSTALLER["activate_installation"]
    workspace = tmp_path / "stage"
    workspace.mkdir()
    target = workspace / "new"
    target.mkdir()
    (target / "runtime.py").write_text("candidate")
    installed = tmp_path / "runner"
    installed.mkdir()
    (installed / "runtime.py").write_text("installed")
    monkeypatch.setitem(activate.__wrapped__.__globals__, "OPT", installed)
    monkeypatch.setitem(activate.__wrapped__.__globals__, "inactive", lambda: None)
    with pytest.raises(ValueError, match="configuration"):
        with activate(target, existing=True):
            assert (installed / "runtime.py").read_text() == "candidate"
            raise ValueError("configuration failed")
    assert (installed / "runtime.py").read_text() == "installed"
    assert (target / "runtime.py").read_text() == "candidate"


def test_identity_switch_retains_old_generation_and_handles_rollback(tmp_path, monkeypatch):
    switch = INSTALLER["switch_identity"]
    identity = tmp_path / "identity"
    candidate = tmp_path / "candidate"
    for directory, state in ((identity, "previous"), (candidate, "candidate")):
        directory.mkdir(mode=0o700)
        (directory / "controller.env").write_text(state)
    monkeypatch.setitem(switch.__globals__, "IDENTITY", identity)
    monkeypatch.setitem(switch.__globals__, "ETC", tmp_path)
    previous = switch(candidate)
    assert (identity / "controller.env").read_text() == "candidate"
    assert (previous / "controller.env").read_text() == "previous"

    retired = switch(previous)
    assert (identity / "controller.env").read_text() == "previous"
    assert (retired / "controller.env").read_text() == "candidate"

    with pytest.raises(FileNotFoundError):
        switch(tmp_path / "missing")
    assert (identity / "controller.env").read_text() == "previous"


def test_renewed_identity_has_matching_pins_keys_and_peer_certificates(tmp_path, monkeypatch):
    openssl = shutil.which("openssl")
    if not openssl or "-verify_ip" not in subprocess.run(
        [openssl, "verify", "-help"], capture_output=True, text=True
    ).stderr:
        pytest.skip("OpenSSL with IP verification is required")
    issue = INSTALLER["issue_identity"]
    validate = INSTALLER["validate_identity"]
    globals_ = issue.__globals__
    monkeypatch.setitem(globals_, "RUNTIME_TMP", tmp_path)
    # Exercise the cryptographic contract without root-owned test paths.
    monkeypatch.setitem(globals_, "safe", lambda path: None)
    monkeypatch.setitem(globals_, "identity_permissions", lambda path: None)
    monkeypatch.setattr(globals_["os"], "chown", lambda *args: None)
    runner = tmp_path / "generated"
    domain = "publish.example.com"
    gateway = "192.168.172.1"
    issue(runner, domain, gateway)
    validate(runner, domain, gateway, 179 * 86400)
    with pytest.raises(SystemExit, match="pins, host or bridge"):
        validate(runner, domain, "192.168.172.5", 0)
    client_key = runner / "control/client.key"
    client_key.chmod(0o600)
    client_key.write_bytes((runner / "runner.key").read_bytes())
    with pytest.raises(SystemExit, match="client certificate and key"):
        validate(runner, domain, gateway, 0)
