"""Prepare or verify the optional Applications runner on an Ubuntu x86-64 host."""

import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import ssl
import stat
import struct
import subprocess
import tempfile
import time
import tomllib
from urllib.parse import urlsplit

OPT = Path("/opt/minder-publish-runner")
ETC = Path("/etc/minder-publish-runner")
ROOT = Path("/var/lib/minder-publish-runner")
RUNTIME_TMP = Path("/run")
POOL_MIB = {"engine": 5120, "intake": 1024, "data": 2048, "control-stage": 1024}
MIB = 1024 * 1024
UNITS = [f"minder-publish-runner{suffix}.service" for suffix in ("", "-docker", "-containerd", "-pools")]
SLICE = "minder-publish-apps.slice"
IDENTITY = ETC / "identity"
CONTROL = IDENTITY / "control"
NETWORK = "minder-publish-runner-link"
NETWORK_LABEL = "io.minder.publish.network"
SYSTEM_DOCKER = "unix:///var/run/docker.sock"
PRIVATE_DOCKER = "unix:///run/minder-publish-runner/docker.sock"
PORT = 9843
LEAF_DAYS = 180
DAY_SECONDS = 86400
ENGINE_VERSION = "29.10.0"
CONTAINERD_VERSION = "2.4.2"
PRIVATE_SUBNETS = tuple(ipaddress.IPv4Network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def run(*args, cwd=None):
    env = {key: value for key, value in os.environ.items() if key not in {"DOCKER_HOST", "DOCKER_CONTEXT"}}
    return subprocess.run(list(map(str, args)), check=True, cwd=cwd, text=True,
                          env=env, stdout=subprocess.PIPE).stdout.strip()


def require(condition, problem):
    if not condition:
        raise SystemExit(problem)


def safe(path):
    require(path.is_absolute() and path.resolve() == path, f"Unsafe path: {path}")
    for ancestor in (path, *path.parents):
        if ancestor.exists():
            info = ancestor.lstat()
            require(info.st_uid == 0 and not info.st_mode & 0o022, f"Unsafe ownership or mode: {ancestor}")


def rootdir(path):
    safe(path)
    path.mkdir(mode=0o700, exist_ok=True)
    require(path.is_dir() and stat.S_IMODE(path.stat().st_mode) == 0o700, f"Expected private directory: {path}")


def owned_write(path, data, mode=0o600):
    safe(path)
    if path.exists():
        require(path.is_file() and path.read_bytes() == data and stat.S_IMODE(path.stat().st_mode) == mode,
                f"Conflicting installed file: {path}")
        return
    with path.open("xb") as output:
        os.fchmod(output.fileno(), mode)
        output.write(data)
        output.flush()
        os.fsync(output.fileno())


def public_domain(environment, proxy=None):
    proxy = proxy or Path(__file__).resolve().parent.parent / "publish"
    renderer = runpy.run_path(str(proxy / "render_config.py"))
    settings = renderer["parse_environment"](environment)
    renderer["render"](settings, (proxy / "nginx.conf.template").read_text(encoding="utf-8"))
    return urlsplit(settings["PUBLISH_BASE_URL"]).hostname


def runner_network(info):
    ipam = info.get("IPAM", {}).get("Config") or []
    require(info.get("Name") == NETWORK and info.get("Driver") == "bridge" and info.get("Internal") is True
            and not info.get("EnableIPv6") and (info.get("Labels") or {}).get(NETWORK_LABEL) == "runner"
            and len(ipam) == 1, "The runner needs its own internal IPv4 bridge")
    try:
        network = ipaddress.IPv4Network(ipam[0]["Subnet"])
        gateway = ipaddress.IPv4Address(ipam[0]["Gateway"])
    except (ValueError, KeyError) as error:
        raise SystemExit("Invalid runner bridge addressing") from error
    require(16 <= network.prefixlen <= 29 and any(network.subnet_of(subnet) for subnet in PRIVATE_SUBNETS)
            and gateway == network.network_address + 1, "The runner bridge needs an available private IPv4 subnet")
    return str(network), str(gateway), str(gateway + 1)


def select_subnet(proxy_network):
    routes = json.loads(run("ip", "-4", "-json", "route", "show", "table", "all"))
    occupied = [proxy_network, *(ipaddress.IPv4Network(row["dst"], strict=False) for row in routes
                                 if row.get("dst") and row["dst"] != "default")]
    subnet = next((candidate for candidate in ipaddress.IPv4Network("172.29.0.0/16").subnets(new_prefix=29)
                   if not any(candidate.overlaps(used) for used in occupied)), None)
    require(subnet is not None, "No unused runner subnet found. Choose one with --runner-subnet.")
    return subnet


def compose_environment(controller, proxy_network):
    return (f"PUBLISH_APPLICATIONS_CONTROLLER_IP={ipaddress.IPv4Address(controller)}\n"
            f"PUBLISH_APPLICATIONS_PROXY_CIDR={ipaddress.IPv4Network(proxy_network)}\n")


def controller_config(domain, gateway, runner_pin):
    return dict(url=f"https://{gateway}:{PORT}", ca_file="/run/publish-runner/ca.crt",
                cert_file="/run/publish-runner/client.crt", key_file="/run/publish-runner/client.key",
                peer_sha256=runner_pin, app_domain=domain, app_origin_mode="wildcard", staging_dir="/app-staging")


def network_info(daemon, name):
    return json.loads(run("docker", "--host", daemon, "network", "inspect", name))[0]


def attached_proxy(checkout):
    command = ("docker", "--host", SYSTEM_DOCKER, "compose")
    proxy = run(*command, "ps", "--quiet", "proxy", cwd=checkout)
    controller = run(*command, "ps", "--quiet", "app", cwd=checkout)
    require(re.fullmatch(r"[0-9a-f]{64}", proxy) and re.fullmatch(r"[0-9a-f]{64}", controller),
            "Start the files and static-sites stack before adding Applications")
    bindings = json.loads(run("docker", "--host", SYSTEM_DOCKER, "inspect", "--format",
                              "{{json .NetworkSettings.Networks}}", proxy))
    require(len(bindings) == 1, "Nginx must use one backend bridge")
    network, = bindings
    info = network_info(SYSTEM_DOCKER, network)
    members = set(info.get("Containers") or {})
    require(info.get("Driver") == "bridge" and members == {proxy, controller}
            and (info.get("Labels") or {}).get("com.docker.compose.network") == "backend",
            "The controller and nginx must be the only members of their existing backend bridge")
    networks = [ipaddress.ip_network(item["Subnet"]) for item in info["IPAM"]["Config"]]
    ipv4 = [network for network in networks if network.version == 4]
    require(len(ipv4) == 1 and any(ipv4[0].subnet_of(subnet) for subnet in PRIVATE_SUBNETS),
            "The existing proxy bridge must have one private IPv4 subnet")
    return ipv4[0], controller


def ensure_runner_bridge(proxy_network, controller, subnet=None):
    docker = ("docker", "--host", SYSTEM_DOCKER, "network")
    present = run(*docker, "ls", "--filter", f"name=^{NETWORK}$", "--format", "{{.Name}}")
    if not present:
        subnet = subnet or select_subnet(proxy_network)
        require(16 <= subnet.prefixlen <= 29 and any(subnet.subnet_of(private) for private in PRIVATE_SUBNETS)
                and not proxy_network.overlaps(subnet), "The runner bridge needs an available private IPv4 subnet")
        run(*docker, "create", "--driver", "bridge", "--internal", "--subnet", subnet, "--gateway",
            subnet.network_address + 1, "--label", f"{NETWORK_LABEL}=runner", NETWORK)
    info = network_info(SYSTEM_DOCKER, NETWORK)
    found, gateway, controller_address = runner_network(info)
    require((subnet is None or found == str(subnet)) and not proxy_network.overlaps(ipaddress.ip_network(found))
            and set(info.get("Containers") or {}).issubset({controller}),
            "The runner bridge overlaps or has another network member")
    return gateway, controller_address


def package_check():
    require(Path(__file__).resolve() == OPT / "deploy/runner_admin.py", "Use the installed runner operator")
    safe(OPT)
    for item in OPT.rglob("*"):
        safe(item)
    run("sha256sum", "-c", "SHA256SUMS", cwd=OPT)
    lock = json.loads((OPT / "deploy/gvisor.json").read_text())
    version = lock["version"]
    require(f"runsc version release-{version}" in run(OPT / "bin/runsc", "--version").splitlines(),
            f"Expected inspected runsc release-{version}")
    with (OPT / "bin/relay").open("rb") as executable:
        header = executable.read(64)
        require(header[:6] == b"\x7fELF\x02\x01" and header[18:20] == b"\x3e\x00", "Expected amd64 relay")
        offset = struct.unpack_from("<Q", header, 32)[0]
        stride, count = struct.unpack_from("<HH", header, 54)
        require(stride == 56 and 0 < count < 256, "Invalid ELF program headers")
        executable.seek(offset)
        for _ in range(count):
            entry = executable.read(stride)
            require(len(entry) == stride and struct.unpack_from("<I", entry)[0] != 3, "Relay must be static")


def host_preflight():
    require(os.geteuid() == 0 and os.uname().sysname == "Linux" and os.uname().machine == "x86_64",
            "Applications require root on Ubuntu 24.04 x86-64")
    for directory in (OPT.parent, ETC.parent, ROOT.parent, Path("/etc/systemd/system")):
        safe(directory)
    settings = dict(line.split("=", 1) for line in Path("/etc/os-release").read_text().splitlines() if "=" in line)
    require(settings.get("ID", "").strip('"') == "ubuntu" and settings.get("VERSION_ID", "").strip('"') == "24.04",
            "Applications require Ubuntu 24.04")
    require(re.search(rf"\bversion {re.escape(ENGINE_VERSION)}(?:,|$)", run("dockerd", "--version"))
            and re.search(rf"\bv{re.escape(CONTAINERD_VERSION)}(?:\s|$)", run("containerd", "--version")),
            "Requalify installed engine versions")
    require(Path("/dev/loop-control").is_char_device(), "A host with Linux loop devices is required")
    require(run("findmnt", "-n", "-o", "FSTYPE", "-T", "/var/lib") == "ext4", "Qualified ext4 host required")
    require(Path("/sys/fs/cgroup/cgroup.controllers").exists(), "Unified cgroup v2 required")
    require(not list(Path("/etc/containerd/conf.d").glob("*.toml")),
            "Shared containerd drop-ins require isolated engine qualification")
    run("systemctl", "show", "--property=Version")


def validate_certificate(checkout, domain):
    path = checkout / "deploy/publish/tls/fullchain.pem"
    run("openssl", "x509", "-in", path, "-noout", "-checkend", "86400")
    sans = run("openssl", "x509", "-in", path, "-noout", "-ext", "subjectAltName")
    entries = {value.strip() for value in sans.splitlines()[-1].split(",")}
    require({f"DNS:{domain}", f"DNS:*.{domain}"}.issubset(entries), "The HTTPS certificate must cover the apex and wildcard")


def engine_config():
    # containerd 2.4 merges its compiled glob even with a dedicated --config.
    require(not list(Path("/etc/containerd/conf.d").glob("*.toml")),
            "Shared containerd drop-ins require isolated engine requalification")
    config = tomllib.loads(run("containerd", "--config", OPT / "deploy/containerd.toml", "config", "dump"))
    plugins = config["plugins"]
    require(config["root"] == str(ROOT / "engine/containerd") and
            config["state"] == "/run/minder-publish-runner/containerd" and
            config["temp"] == str(ROOT / "engine/containerd-tmp") and
            plugins["io.containerd.server.v1.grpc"]["address"] == "/run/minder-publish-runner/containerd.sock" and
            plugins["io.containerd.server.v1.ttrpc"]["address"] == "/run/minder-publish-runner/containerd.sock.ttrpc" and
            plugins["io.containerd.shim.v1.manager"]["socket_dir"] == "/run/minder-publish-runner/s" and
            "io.containerd.nri.v1.nri" in config["disabled_plugins"],
            "Unexpected effective private containerd configuration")


def storage_headroom():
    missing = sum(size for name, size in POOL_MIB.items() if not (ROOT / f"{name}.ext4").exists()) * MIB
    disk = os.statvfs(ROOT)
    # Keep workspace available for files, updates and backups after reserving the pools.
    remaining = disk.f_bavail * disk.f_frsize - missing
    reserve = max(disk.f_blocks * disk.f_frsize // 4, 12 * 1024 * MIB)
    require(remaining >= reserve, f"Pool allocation needs {((missing + reserve) + MIB - 1) // MIB} MiB free")
    require(disk.f_favail >= disk.f_files // 4, "Root inode reserve insufficient")


def pool(name, size, create):
    image = ROOT / f"{name}.ext4"
    mountpoint = ROOT / name
    safe(image)
    rootdir(mountpoint)
    if not image.exists():
        require(create, f"Missing reserved pool {name}")
        with image.open("xb") as stream:
            os.fchmod(stream.fileno(), 0o600)
            os.posix_fallocate(stream.fileno(), 0, size * MIB)
            os.fsync(stream.fileno())
        run("mkfs.ext4", "-q", "-F", "-m", "0", "-i", "16384", "-L", f"mp-{name}", "-E",
            "nodiscard,lazy_itable_init=0,lazy_journal_init=0", image)
    info = image.stat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size == size * MIB and info.st_blocks * 512 >= info.st_size,
            f"Wrong or partial allocation: {image}")
    require(run("blkid", "-s", "LABEL", "-o", "value", image) == f"mp-{name}",
            f"Refusing a pool with the wrong filesystem identity: {image}")
    if not os.path.ismount(mountpoint):
        children = list(mountpoint.iterdir())
        if name == "control-stage":
            # Docker can always start ordinary Publish, even when app storage fails at boot.
            # The fallback root-owned directory is unusable by the controller UID.
            fallback = mountpoint / "uploads"
            require(not children or children == [fallback], "Unexpected uncovered staging files")
            rootdir(fallback)
            require(not list(fallback.iterdir()), "Uncovered control staging contains data")
        else:
            require(not children, f"Uncovered mountpoint contains data: {mountpoint}")
        run("mount", "-t", "ext4", "-o", "loop,nosuid,nodev,nodiscard", image, mountpoint)
        os.chmod(mountpoint, 0o700)
    device = run("findmnt", "-n", "-o", "SOURCE", "-M", mountpoint)
    require(device.startswith("/dev/loop") and Path(run("losetup", "-lnO", "BACK-FILE", device)) == image,
            f"Wrong mounted backing file: {mountpoint}")


def mount_pools(create=False):
    rootdir(ROOT)
    if create:
        storage_headroom()
    for name, size in POOL_MIB.items():
        pool(name, size, create)
    uploads = ROOT / "control-stage/uploads"
    if not uploads.exists():
        uploads.mkdir(mode=0o700)
        os.chown(uploads, 10001, 10001)
    require(uploads.resolve() == uploads and uploads.is_dir() and uploads.stat().st_uid == 10001
            and stat.S_IMODE(uploads.stat().st_mode) == 0o700, "Pipeline staging ownership differs")
    rootdir(ROOT / "state")


def fingerprint(certificate):
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(certificate.read_text())).hexdigest()


def issue_identity(directory, domain, gateway):
    rootdir(directory)
    control = directory / "control"
    with tempfile.TemporaryDirectory(prefix="publish-pair-", dir=RUNTIME_TMP) as tmp:
        work = Path(tmp)
        run("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-nodes", "-subj", "/CN=Publish private runner CA", "-days", "365",
            "-addext", "basicConstraints=critical,CA:TRUE,pathlen:0",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-keyout", "ca.key", "-out", "ca.crt", cwd=work)
        for name, usage in (("runner", "serverAuth"), ("client", "clientAuth")):
            run("openssl", "req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                "-nodes", "-subj", f"/CN=Publish {name}", "-keyout", f"{name}.key", "-out", f"{name}.csr", cwd=work)
            extensions = ("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\n"
                          f"extendedKeyUsage={usage}\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid:always\n")
            if name == "runner":
                extensions += f"subjectAltName=IP:{gateway}\n"
            (work / "extensions").write_text(extensions)
            run("openssl", "x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", LEAF_DAYS, "-extfile", "extensions", "-out", f"{name}.crt", cwd=work)
        control.mkdir(mode=0o750)
        os.chmod(control, 0o750)
        os.chown(control, 0, 10001)
        for name in ("ca.crt", "runner.crt", "runner.key"):
            owned_write(directory / name, (work / name).read_bytes())
        config = controller_config(domain, gateway, fingerprint(work / "runner.crt"))
        for name in ("ca.crt", "client.crt", "client.key", "control.json"):
            data = json.dumps(config, indent=2).encode() if name == "control.json" else (work / name).read_bytes()
            owned_write(control / name, data, 0o440)
            os.chown(control / name, 0, 10001)
        owned_write(directory / "controller.env", pairing_environment(gateway, work / "client.crt").encode())


def pairing_environment(gateway, certificate):
    return f"CLIENT_PIN={fingerprint(certificate)}\nRUNNER_GATEWAY={gateway}\n"


def identity_permissions(directory):
    control = directory / "control"
    paths = {
        directory: (0o700, 0), control: (0o750, 10001),
        **{directory / name: (0o600, 0) for name in ("ca.crt", "runner.crt", "runner.key", "controller.env")},
        **{control / name: (0o440, 10001) for name in ("ca.crt", "client.crt", "client.key", "control.json")},
    }
    for path, (mode, group) in paths.items():
        safe(path)
        require(path.exists() and stat.S_IMODE(path.stat().st_mode) == mode and path.stat().st_gid == group,
                f"Invalid runner identity permissions for {path.name}")


def validate_identity(directory, domain, gateway, remaining):
    identity_permissions(directory)
    control = directory / "control"
    ca = directory / "ca.crt"
    require(ca.read_bytes() == (control / "ca.crt").read_bytes(), "Runner and cabinet trust different certificates")
    runner_cert = directory / "runner.crt"
    client_cert = control / "client.crt"
    expected = controller_config(domain, gateway, fingerprint(runner_cert))
    require(json.loads((control / "control.json").read_text()) == expected
            and (directory / "controller.env").read_text() == pairing_environment(gateway, client_cert),
            "Runner identity pins, host or bridge differ")
    for peer, certificate in (("server", runner_cert), ("client", client_cert)):
        extra = ("-verify_ip", gateway) if peer == "server" else ()
        run("openssl", "verify", "-purpose", f"ssl{peer}", "-CAfile", ca, *extra, certificate)
        run("openssl", "x509", "-in", certificate, "-noout", "-checkend", remaining)
        require(run("openssl", "x509", "-in", certificate, "-pubkey", "-noout")
                == run("openssl", "pkey", "-in", certificate.with_suffix(".key"), "-pubout"),
                f"The {peer} certificate and key differ")


def issue(domain, gateway, controller, proxy_network):
    if IDENTITY.exists():
        validate_identity(IDENTITY, domain, gateway, 0)
    else:
        with tempfile.TemporaryDirectory(prefix=".publish-identity-", dir=ETC) as scratch:
            fresh = Path(scratch) / "identity"
            issue_identity(fresh, domain, gateway)
            validate_identity(fresh, domain, gateway, (LEAF_DAYS - 1) * DAY_SECONDS)
            fresh.rename(IDENTITY)
    owned_write(ETC / "compose.env", compose_environment(controller, proxy_network).encode(), 0o644)


@contextmanager
def identity_lock():
    path = ETC / "identity.lock"
    safe(path)
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise SystemExit("Another runner identity operation is in progress") from error
        yield


def switch_identity(candidate):
    previous = None
    if IDENTITY.exists():
        previous = Path(tempfile.mkdtemp(prefix="runner-identity-previous-", dir=ETC)) / "identity"
        IDENTITY.rename(previous)
    try:
        candidate.rename(IDENTITY)
    except BaseException:
        if previous is not None:
            previous.rename(IDENTITY)
            previous.parent.rmdir()
        raise
    return previous


def change_identity(checkout, previous):
    host_preflight()
    package_check()
    domain = public_domain((checkout / ".env").read_text(encoding="utf-8"), checkout / "deploy/publish")
    with identity_lock():
        inactive()
        proxy_network, _ = attached_proxy(checkout)
        network = network_info(SYSTEM_DOCKER, NETWORK)
        _, gateway, controller = runner_network(network)
        require(not network.get("Containers"),
                "Recreate the cabinet with base Compose before changing the runner identity")
        owned_write(ETC / "compose.env", compose_environment(controller, proxy_network).encode(), 0o644)
        if previous is None:
            with tempfile.TemporaryDirectory(prefix=".publish-identity-", dir=ETC) as scratch:
                replacement = Path(scratch) / "identity"
                issue_identity(replacement, domain, gateway)
                validate_identity(replacement, domain, gateway, (LEAF_DAYS - 1) * DAY_SECONDS)
                preserved = switch_identity(replacement)
        else:
            require(previous.parent.parent == ETC and previous.name == "identity"
                    and previous.parent.name.startswith("runner-identity-previous-"),
                    "Choose an identity backup printed by the runner operator")
            validate_identity(previous, domain, gateway, 60)
            preserved = switch_identity(previous)
        for peer, path in (("Runner", IDENTITY / "runner.crt"), ("Cabinet", CONTROL / "client.crt")):
            print(f"{peer} {run('openssl', 'x509', '-in', path, '-noout', '-enddate')}")
    if preserved is not None:
        print(f"Previous identity preserved at {preserved}")
    print("From the release directory, run these commands in order.")
    print("sudo python3 /opt/minder-publish-runner/deploy/runner_admin.py start")
    print("sudo docker compose --env-file .env --env-file /etc/minder-publish-runner/compose.env "
          "-f compose.yaml -f deploy/applications/compose.applications.yaml up -d --wait")
    print("sudo python3 /opt/minder-publish-runner/deploy/runner_admin.py verify")


def install_source(source, lock, runsc, target):
    runtime = source / "runtime"
    names = ("private_runner.py", "runner.py", "volume_pool.py", "persistent_relay.py", "relay.c")
    payload = {target / "runtime" / name: (runtime / name).read_bytes() for name in names}
    for name in ("runner_admin.py", "docker.json", "containerd.toml", *UNITS, SLICE):
        payload[target / "deploy" / name] = (source / name).read_bytes()
    payload[target / "deploy/gvisor.json"] = (json.dumps(lock, indent=2) + "\n").encode()
    for name, digest in lock["files"].items():
        require(re.fullmatch(r"(?:gvisor-bin/)?[a-zA-Z0-9_-]+", name), "Invalid gVisor lock filename")
        path = runsc if name == "runsc" else runsc.parent / name
        safe(path)
        data = path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == digest, f"Incorrect signed gVisor component: {name}")
        payload[target / "bin" / name] = data
    with tempfile.TemporaryDirectory(prefix="publish-relay-") as scratch:
        relay = Path(scratch) / "relay"
        run("cc", "-static", "-O2", "-Wall", "-Wextra", "-Werror", "-o", relay, runtime / "relay.c")
        payload[target / "bin/relay"] = relay.read_bytes()
    # The gVisor sentry can re-execute installed helpers as an unprivileged user.
    # Runtime state and both private keys are kept under separate restricted roots.
    target.mkdir(mode=0o700)
    target.chmod(0o755)
    (target / "bin").mkdir(mode=0o700)
    (target / "bin").chmod(0o755)
    (target / "bin/gvisor-bin").mkdir(mode=0o700)
    (target / "bin/gvisor-bin").chmod(0o755)
    for path, data in payload.items():
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        owned_write(path, data, 0o755 if path.is_relative_to(target / "bin") else 0o644)
    manifest = "\n".join(f"{hashlib.sha256(data).hexdigest()}  {path.relative_to(target).as_posix()}"
                         for path, data in sorted(payload.items())) + "\n"
    owned_write(target / "SHA256SUMS", manifest.encode("ascii"))


def runsc_package(package, lock, temporary):
    package_copy = temporary / "gvisor.deb"
    owned_write(package_copy, package.read_bytes())
    with package_copy.open("rb") as archive:
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
    require(digest == lock["deb_sha256"], "The gVisor package does not match this release")
    destination = temporary / "gvisor"
    destination.mkdir(mode=0o700)
    run("dpkg-deb", "--extract", package_copy, destination)
    return destination / "usr/bin/runsc"


def existing_installation():
    if not OPT.exists():
        return False
    safe(OPT)
    run("sha256sum", "-c", "SHA256SUMS", cwd=OPT)
    return True


def inactive():
    states = [run("systemctl", "show", "-p", "ActiveState", "--value", name) for name in UNITS]
    require(all(state in {"inactive", "failed"} for state in states),
            "Switch the cabinet to base Compose and disable the runner before changing its installation")


@contextmanager
def activate_installation(target, existing):
    backup = target.with_name("previous")
    if existing:
        inactive()
        OPT.rename(backup)
    try:
        target.rename(OPT)
        yield
    except BaseException:
        if OPT.exists():
            OPT.rename(target)
        if existing:
            backup.rename(OPT)
        raise


def replace_files(updates):
    saved = {}
    try:
        for path, (data, mode) in updates.items():
            safe(path)
            saved[path] = (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) if path.exists() else None
            if saved[path] != (data, mode):
                replace_file(path, data, mode)
        run("systemd-analyze", "verify", *[path for path in updates if path.parent == Path("/etc/systemd/system")])
        run("systemctl", "daemon-reload")
    except BaseException:
        for path, previous in reversed(saved.items()):
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                replace_file(path, *previous)
        run("systemctl", "daemon-reload")
        raise


def replace_file(path, data, mode):
    with tempfile.TemporaryDirectory(prefix=".publish-install-", dir=path.parent) as scratch:
        pending = Path(scratch) / path.name
        owned_write(pending, data, mode)
        pending.replace(path)


def prepare(checkout, package, subnet):
    host_preflight()
    source = Path(__file__).resolve().parent
    require(source == checkout / "deploy/applications", "Use the runner operator from the selected release checkout")
    domain = public_domain((checkout / ".env").read_text(encoding="utf-8"))
    validate_certificate(checkout, domain)
    proxy_network, controller = attached_proxy(checkout)
    with tempfile.TemporaryDirectory(prefix=".minder-publish-runner-", dir=OPT.parent) as scratch:
        temporary = Path(scratch)
        target = temporary / "new"
        lock = json.loads((source / "gvisor.json").read_text())
        install_source(source, lock, runsc_package(package, lock, temporary), target)
        existing = existing_installation()
        rootdir(ROOT)
        storage_headroom()
        device = Path(run("findmnt", "-n", "-o", "SOURCE", "-T", ROOT))
        require(device.is_absolute() and device.resolve().is_block_device(),
                "An ext4 block device is required for runner I/O limits")
        resolved_device = str(device.resolve())
        require(re.fullmatch(r"/dev/[a-zA-Z0-9_.+/-]+", resolved_device), "Unsupported backing device path")
        gateway, controller_address = ensure_runner_bridge(proxy_network, controller, subnet)
        mount_pools(create=True)
        rootdir(ETC)
        with identity_lock():
            issue(domain, gateway, controller_address, proxy_network)
        if existing and (OPT / "SHA256SUMS").read_bytes() == (target / "SHA256SUMS").read_bytes():
            return
        file_updates = {
            ETC / name: ((target / "deploy" / name).read_bytes(), 0o600)
            for name in ("docker.json", "containerd.toml")
        }
        for name in (*UNITS, SLICE):
            unit = (target / "deploy" / name).read_bytes()
            if name == SLICE:
                unit = unit.replace(b"@BACKING_DEVICE@", resolved_device.encode("ascii"))
            file_updates[Path("/etc/systemd/system") / name] = unit, 0o644
        with activate_installation(target, existing):
            run("dockerd", "--validate", "--config-file", OPT / "deploy/docker.json")
            engine_config()
            replace_files(file_updates)


def verify(checkout):
    host_preflight()
    package_check()
    for unit in [*UNITS, SLICE]:
        run("systemctl", "is-active", unit)
    name = run("systemctl", "show", "--property=ControlGroup", "--value", SLICE)
    require(name.startswith("/") and Path(name).name == SLICE and ".." not in Path(name).parts,
            "The runner slice has no verified cgroup")
    cgroup = Path("/sys/fs/cgroup") / name.lstrip("/")
    require((cgroup / "memory.max").read_text().strip() == str(2560 * MIB), "Memory limit differs")
    require((cgroup / "memory.swap.max").read_text().strip() == "0", "Swap limit differs")
    quota, period = (cgroup / "cpu.max").read_text().split()
    require(int(quota) * 4 == int(period) * 5, "CPU quota differs")
    require((cgroup / "pids.max").read_text().strip() == "512", "PID ceiling differs")
    status = json.loads(run("docker", "--host", PRIVATE_DOCKER,
                            "info", "--format", "{{json .}}"))
    require(status["DockerRootDir"] == str(ROOT / "engine/docker") and status["DefaultRuntime"] == "runsc"
            and status["CgroupDriver"] == "systemd", "Private engine configuration differs")
    require(probe(), "Runner is not ready")
    # Bind the acceptance check to the actual control container's network namespace.
    controller = run("docker", "--host", SYSTEM_DOCKER, "compose", "ps", "--quiet", "app", cwd=checkout)
    require(re.fullmatch(r"[0-9a-f]{64}", controller), "The Publish controller is unavailable")
    pid = run("docker", "--host", SYSTEM_DOCKER, "inspect", "--format", "{{.State.Pid}}", controller)
    require(pid.isdigit() and int(pid) > 1, "The Publish controller has no usable network namespace")
    network = network_info(SYSTEM_DOCKER, NETWORK)
    _, _, controller_address = runner_network(network)
    require(set(network.get("Containers") or {}) == {controller}
            and network["Containers"][controller]["IPv4Address"].partition("/")[0] == controller_address,
            "The controller is missing from its runner network")
    run("nsenter", "--target", pid, "--net", "--", "/usr/bin/python3", "-B", OPT / "deploy/runner_admin.py", "peer")


def probe():
    config = json.loads((CONTROL / "control.json").read_text())
    target = urlsplit(config["url"])
    context = ssl.create_default_context(cafile=str(CONTROL / "ca.crt"))
    context.load_cert_chain(CONTROL / "client.crt", CONTROL / "client.key")
    client = http.client.HTTPSConnection(str(ipaddress.IPv4Address(target.hostname)), target.port, context=context, timeout=5)
    try:
        client.connect()
        pin = hashlib.sha256(client.sock.getpeercert(binary_form=True)).hexdigest()
        require(pin == config["peer_sha256"], "Runner pin differs")
        client.request("GET", "/v1/ready")
        response = client.getresponse()
        return response.status == 200 and json.loads(response.read(256)) == {"ready": True}
    finally:
        client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=(
        "preflight", "prepare", "mount", "engine", "peer", "start", "verify", "disable", "renew", "restore-identity",
    ))
    parser.add_argument("--checkout", type=Path, default=Path.cwd())
    parser.add_argument("--runsc-deb", type=Path)
    parser.add_argument("--runner-subnet", type=ipaddress.IPv4Network)
    parser.add_argument("--from-backup", type=Path)
    options = parser.parse_args()
    action = options.action
    os.umask(0o077)
    if action == "preflight":
        host_preflight()
    elif action == "prepare":
        require(options.runsc_deb is not None, "Supply the signed package from gvisor.json with --runsc-deb")
        prepare(options.checkout.resolve(), options.runsc_deb.absolute(), options.runner_subnet)
    elif action == "peer":
        require(probe(), "Runner is not ready")
    elif action == "engine":
        engine_config()
    elif action == "mount":
        package_check()
        mount_pools()
    elif action == "start":
        host_preflight()
        package_check()
        with identity_lock():
            run("systemctl", "enable", "--now", UNITS[-1], UNITS[0])
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                try:
                    if probe():
                        break
                except (ConnectionError, TimeoutError):
                    pass
                time.sleep(0.5)
            else:
                raise SystemExit("Runner startup timed out. Inspect minder-publish-runner.service.")
    elif action == "verify":
        verify(options.checkout.resolve())
    elif action in {"renew", "restore-identity"}:
        require(action != "restore-identity" or options.from_backup is not None, "Supply the saved path with --from-backup")
        require(action != "renew" or options.from_backup is None, "--from-backup is for restore-identity")
        previous = options.from_backup.absolute() if options.from_backup is not None else None
        change_identity(options.checkout.resolve(), previous)
    else:
        package_check()
        with identity_lock():
            run("systemctl", "disable", UNITS[0], UNITS[-1])
            for name in UNITS:
                run("systemctl", "stop", name)
    print(f"Runner {action} complete")


if __name__ == "__main__":
    main()
