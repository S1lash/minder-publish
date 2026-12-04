"""Bounded raw HTTP transport over long-lived Docker exec stdio pipes."""

import os
import select
import struct
import subprocess
import threading
import time

# Wire format shared with qualification/relay.c. Zero marks each direction's EOF.
FRAME_SIZE = struct.Struct("!I")
FRAME_LIMIT = 16 * 1024
EXCHANGE_LIMIT = 2 * 1024 * 1024
END = FRAME_SIZE.pack(0)
READABLE = select.POLLIN | select.POLLERR | select.POLLHUP | select.POLLNVAL
WRITABLE = select.POLLOUT | select.POLLERR | select.POLLHUP | select.POLLNVAL
# Recycle before the in-sandbox relay's five-minute idle deadline.
IDLE_REUSE_SECONDS = 240


class ResponseFrames:
    def __init__(self):
        self.header = bytearray()
        self.remaining = self.total = 0
        self.ended = False

    def receive(self, descriptor):
        count = self.remaining or FRAME_SIZE.size - len(self.header)
        chunk = os.read(descriptor, count)
        if not chunk:
            raise ConnectionError("Relay exited during response")
        if self.remaining:
            self.remaining -= len(chunk)
            return chunk
        self.header.extend(chunk)
        if len(self.header) == FRAME_SIZE.size:
            self.remaining, = FRAME_SIZE.unpack(self.header)
            self.header.clear()
            self.ended = self.remaining == 0
            self.total += self.remaining
            if self.remaining > FRAME_LIMIT or self.total > EXCHANGE_LIMIT:
                raise ConnectionError("Relay response exceeded the wire limit")
        return b""


class RelayWorker:
    def __init__(self, command):
        self.process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        self.writer = self.process.stdin.fileno()
        self.reader = self.process.stdout.fileno()
        try:
            os.set_blocking(self.writer, False)
            os.set_blocking(self.reader, False)
        except OSError:
            self.close()
            raise

    def close(self):
        self.process.kill()
        self.process.stdin.close()
        self.process.stdout.close()
        self.process.wait()

    def transfer(self, client, deadline):
        client.setblocking(False)
        outgoing, incoming = memoryview(b""), memoryview(b"")
        request_size = 0
        request_ended = False
        response = ResponseFrames()

        while not (request_ended and response.ended and not outgoing and not incoming):
            if response.ended and not request_ended and not outgoing:
                # An app may close before the client sends its complete request.
                outgoing, request_ended = memoryview(END), True
            client_events = 0
            if not outgoing and not request_ended:
                client_events |= select.POLLIN
            if incoming:
                client_events |= select.POLLOUT
            pending = select.poll()
            if client_events:
                pending.register(client, client_events)
            if outgoing:
                pending.register(self.writer, select.POLLOUT)
            if not incoming and not response.ended:
                pending.register(self.reader, select.POLLIN)
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not (ready := dict(pending.poll(max(1, int(remaining * 1000))))):
                raise TimeoutError("Relay connection exceeded its deadline")

            events = ready.get(client.fileno(), 0)
            try:
                if incoming and events & WRITABLE:
                    incoming = incoming[client.send(incoming):]
                if outgoing and ready.get(self.writer, 0) & WRITABLE:
                    outgoing = outgoing[os.write(self.writer, outgoing):]
                if not incoming and ready.get(self.reader, 0) & READABLE:
                    incoming = memoryview(response.receive(self.reader))
                if not outgoing and not request_ended and not response.ended and events & READABLE:
                    chunk = client.recv(FRAME_LIMIT)
                    request_size += len(chunk)
                    if request_size > EXCHANGE_LIMIT:
                        raise ConnectionError("Relay request exceeded the wire limit")
                    outgoing = memoryview(FRAME_SIZE.pack(len(chunk)) + chunk)
                    request_ended = not chunk
            except BlockingIOError:
                continue


class RelayPool:
    """Allocates one worker per accepted connection and reuses completed ones."""

    def __init__(self, command):
        self.command = command
        self.lock = threading.Lock()
        self.workers = set()
        self.idle = []
        self.closed = False

    def _acquire(self):
        with self.lock:
            if self.closed:
                raise ConnectionError("Relay pool is closed")
            while self.idle:
                worker, last_used = self.idle.pop()
                if time.monotonic() - last_used < IDLE_REUSE_SECONDS and worker.process.poll() is None:
                    return worker
                worker.close()
                self.workers.remove(worker)
            worker = RelayWorker(self.command)
            self.workers.add(worker)
            return worker

    def transfer(self, client, timeout):
        deadline = time.monotonic() + timeout
        worker = self._acquire()
        succeeded = False
        try:
            worker.transfer(client, deadline)
            succeeded = True
        finally:
            with self.lock:
                if succeeded and not self.closed:
                    self.idle.append((worker, time.monotonic()))
                else:
                    worker.close()
                    self.workers.remove(worker)

    def close(self):
        with self.lock:
            self.closed = True
            for worker, _ in self.idle:
                worker.close()
                self.workers.remove(worker)
            self.idle.clear()
            for worker in self.workers:
                # Active handlers reap their own workers after their pipes close.
                worker.process.kill()
