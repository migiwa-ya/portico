"""Selectable listener fixture for hosts that restrict Unix socket binding."""

from collections import deque
import socket
from threading import Lock


class BridgeListener:
    def __init__(self):
        self.reader, self.writer = socket.socketpair()
        self.pending = deque()
        self.lock = Lock()

    def fileno(self):
        return self.reader.fileno()

    def setblocking(self, blocking):
        self.reader.setblocking(blocking)

    def accept(self):
        self.reader.recv(1)
        with self.lock:
            channel = self.pending.popleft()
        if channel is None:
            raise InterruptedError("fixture stopped")
        return channel, None

    def enqueue(self, channel):
        with self.lock:
            self.pending.append(channel)
            self.writer.sendall(b"1")

    def close(self):
        self.reader.close()
        self.writer.close()
        for channel in self.pending:
            if channel is not None:
                channel.close()
