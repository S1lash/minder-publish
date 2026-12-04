"""Disposable CA, loopback TLS listeners and verified requests for qualification."""

import http.client
import socket
import ssl
import subprocess


LOOPBACK = "127.0.0.1"
CONTROL_HOST = "control.publish-hosting.test"
APP_DOMAIN = "apps-hosting.test"


def local_ca(directory):
    ca = directory / "ca.pem"
    ca_key = directory / "ca-key.pem"
    server = directory / "server.pem"
    server_key = directory / "server-key.pem"
    request = directory / "server.csr"
    config = directory / "openssl.cnf"
    config.write_text(
        "[req]\ndistinguished_name = dn\n"
        "[dn]\n"
        "[root_ca]\n"
        "basicConstraints = critical,CA:TRUE,pathlen:0\n"
        "keyUsage = critical,keyCertSign,cRLSign\n"
        "subjectKeyIdentifier = hash\n"
        "[server]\n"
        "basicConstraints = critical,CA:FALSE\n"
        "keyUsage = critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        "subjectKeyIdentifier = hash\n"
        "authorityKeyIdentifier = keyid:always\n"
        f"subjectAltName = DNS:{CONTROL_HOST},DNS:*.{APP_DOMAIN}\n",
        encoding="ascii",
    )
    commands = (
        ("req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "2",
         "-config", config, "-extensions", "root_ca", "-subj", "/CN=Publish app hosting test CA",
         "-out", ca, "-keyout", ca_key),
        ("req", "-new", "-nodes", "-newkey", "rsa:2048", "-config", config,
         "-subj", f"/CN={CONTROL_HOST}", "-out", request, "-keyout", server_key),
        ("x509", "-req", "-in", request, "-CA", ca, "-CAkey", ca_key,
         "-CAcreateserial", "-days", "1", "-extfile", config, "-extensions", "server",
         "-out", server),
    )
    for command in commands:
        result = subprocess.run(
            ["openssl", *command], capture_output=True, text=True, timeout=15, check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(server, server_key)
    return ca, context


class LoopbackHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port, context):
        super().__init__(host, port, context=context, timeout=90)
        self.context = context

    def connect(self):
        plain = socket.create_connection((LOOPBACK, self.port), self.timeout)
        try:
            self.sock = self.context.wrap_socket(plain, server_hostname=self.host)
        except BaseException:
            plain.close()
            raise
