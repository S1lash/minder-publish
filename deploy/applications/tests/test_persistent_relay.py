import errno
import http.client
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from runner import PORT, RELAY_CONNECTIONS, RelayServer


class App(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path == "/close-delimited":
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"partial")
            self.wfile.flush()
            self.server.finish.wait(timeout=5)
            self.close_connection = True
            return
        if self.path == "/early":
            self.send_response(413)
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            return
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/parallel":
            self.server.parallel.wait(timeout=3)
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


class PersistentRelayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        compiler = shutil.which("cc")
        if not compiler:
            raise unittest.SkipTest("a POSIX C compiler is required for the relay test")
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.binary = Path(temporary.name) / "relay"
        source = Path(__file__).resolve().parents[1] / "runtime/relay.c"
        subprocess.run([compiler, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", str(source),
                        "-o", str(cls.binary)], check=True, capture_output=True, timeout=20)
        try:
            cls.app = ThreadingHTTPServer(("127.0.0.1", PORT), App)
        except OSError as error:
            if error.errno == errno.EADDRINUSE:
                raise unittest.SkipTest(f"app loopback port {PORT} is already in use") from error
            raise
        cls.addClassCleanup(cls.app.server_close)
        cls.app.finish = threading.Event()
        threading.Thread(target=cls.app.serve_forever, daemon=True).start()
        cls.addClassCleanup(cls.app.shutdown)

    def setUp(self):
        self.workers = []
        launch = subprocess.Popen

        def launch_worker(*args, **kwargs):
            worker = launch(*args, **kwargs)
            self.workers.append(worker)
            return worker

        processes = patch("runner.subprocess.Popen", side_effect=launch_worker)
        processes.start()
        self.addCleanup(processes.stop)
        self.relay = RelayServer([str(self.binary), "--stdio"], persistent=True)
        self.addCleanup(self.relay.server_close)
        threading.Thread(target=self.relay.serve_forever, daemon=True).start()
        self.addCleanup(self.relay.shutdown)

    def post(self, path, body):
        connection = http.client.HTTPConnection(*self.relay.server_address, timeout=4)
        try:
            connection.request("POST", path, body=body)
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            return response.read()
        finally:
            connection.close()

    def test_reuses_workers_across_serial_and_concurrent_requests(self):
        body = bytes(range(256)) * 4096
        self.assertEqual(self.post("/relay", body), body)
        self.assertEqual(self.post("/relay", body[::-1]), body[::-1])
        self.assertEqual(len(self.workers), 1)
        self.app.parallel = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as requests:
            first = requests.submit(self.post, "/parallel", b"first")
            second = requests.submit(self.post, "/parallel", b"second")
            self.assertEqual(first.result(), b"first")
            self.assertEqual(second.result(), b"second")
        self.assertEqual(self.post("/relay", b"last"), b"last")
        self.assertEqual(len(self.workers), 2)

    def test_client_can_half_close_request(self):
        with socket.create_connection(self.relay.server_address, timeout=4) as peer:
            peer.sendall(b"POST /relay HTTP/1.1\r\nHost: example.test\r\nContent-Length: 4\r\n\r\nbody")
            peer.shutdown(socket.SHUT_WR)
            response = http.client.HTTPResponse(peer)
            response.begin()
            self.assertEqual(response.read(), b"body")
            response.close()
        self.assertEqual(self.post("/relay", b"after half close"), b"after half close")
        self.assertEqual(len(self.workers), 1)

    def test_partial_response_fails_and_next_request_reconnects(self):
        self.app.finish.clear()
        self.addCleanup(self.app.finish.set)
        with closing(http.client.HTTPConnection(*self.relay.server_address, timeout=4)) as client:
            client.request("POST", "/close-delimited", body=b"")
            response = client.getresponse()
            self.assertEqual(response.read(len(b"partial")), b"partial")
            self.workers[0].kill()
            with self.assertRaises(OSError):
                response.read()
        self.app.finish.set()
        self.assertEqual(len(self.workers), 1)
        self.assertEqual(self.post("/relay", b"new request"), b"new request")
        self.assertEqual(len(self.workers), 2)

    def test_exchange_deadline_recycles_a_stalled_worker(self):
        self.app.finish.clear()
        self.addCleanup(self.app.finish.set)
        with patch("runner.RELAY_TIMEOUT", .5):
            with closing(http.client.HTTPConnection(*self.relay.server_address, timeout=4)) as client:
                client.request("POST", "/close-delimited", body=b"")
                response = client.getresponse()
                self.assertEqual(response.read(len(b"partial")), b"partial")
                with self.assertRaises(ConnectionResetError):
                    response.read()
        self.app.finish.set()
        self.assertEqual(self.post("/relay", b"after deadline"), b"after deadline")
        self.assertEqual(len(self.workers), 2)

    def test_early_response_finishes_request_and_reuses_worker(self):
        with socket.create_connection(self.relay.server_address, timeout=4) as peer:
            peer.sendall(b"POST /early HTTP/1.1\r\nHost: example.test\r\nContent-Length: 8\r\n\r\n")
            response = http.client.HTTPResponse(peer)
            response.begin()
            self.assertEqual(response.status, 413)
            self.assertEqual(peer.recv(1), b"")
            response.close()
        self.assertEqual(self.post("/relay", b"after early close"), b"after early close")
        self.assertEqual(len(self.workers), 1)

    def test_worker_limit_and_shutdown_while_clients_wait(self):
        peers = []
        try:
            for _ in range(RELAY_CONNECTIONS):
                peers.append(socket.create_connection(self.relay.server_address, timeout=4))
            deadline = time.monotonic() + 3
            while len(self.workers) < RELAY_CONNECTIONS and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(len(self.workers), RELAY_CONNECTIONS)
            with socket.create_connection(self.relay.server_address, timeout=4) as excess:
                self.assertEqual(excess.recv(1), b"")
            self.relay.shutdown()
            self.relay.server_close()
            self.assertTrue(all(worker.poll() is not None for worker in self.workers))
            for peer in peers:
                with self.assertRaises(ConnectionResetError):
                    peer.recv(1)
        finally:
            for peer in peers:
                peer.close()


if __name__ == "__main__":
    unittest.main()
