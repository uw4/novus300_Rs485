"""TCP connection to a network converter for the XOR bus, made for quick replies.

Home Assistant answers polls to 07 on this connection, and the unit waits only some
milliseconds. pyserial's socket:// reads one byte per call here (its in_waiting is at most 1),
several system calls each. After each one the reader thread has to wait for the interpreter
again, up to 5 ms while Home Assistant is busy. So this port takes everything that has arrived
in one call, with the timeouts in the kernel (one call instead of poll and recv), and sends
at once (TCP_NODELAY).
"""

from __future__ import annotations

import socket
import struct
from urllib.parse import urlsplit

CONNECT_TIMEOUT = 5.0
READ_SIZE = 4096


class NetworkPort:
    """The part of pyserial's interface the read loop uses, for socket://host:port."""

    in_waiting = READ_SIZE  # read() never waits for more than the first bytes

    def __init__(self, url: str, timeout: int = 1) -> None:
        self.port = url
        try:
            parts = urlsplit(url)
            address = (parts.hostname, parts.port)
        except ValueError as err:
            raise OSError(f"invalid address {url}: {err}") from err
        if parts.scheme != "socket" or None in address:
            raise OSError(f"invalid address {url}: expected socket://host:port")
        self._socket = socket.create_connection(address, timeout=CONNECT_TIMEOUT)
        try:
            self._socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._set_timeout(timeout)
        except OSError:
            self._socket.close()
            raise

    def _set_timeout(self, seconds: int) -> None:
        value = struct.pack("ll", seconds, 0)
        try:
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, value)
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, value)
        except OSError:  # another timeval layout: let Python wait (one more call per read)
            self._socket.settimeout(seconds)
        else:
            self._socket.settimeout(None)

    def __enter__(self) -> NetworkPort:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._socket.close()

    def read(self, size: int = READ_SIZE) -> bytes:
        """Return what has arrived, at most `size` bytes; b"" if nothing came in time."""
        try:
            data = self._socket.recv(size)
        except (BlockingIOError, TimeoutError):
            return b""
        if not data:
            raise ConnectionError("connection closed by the converter")
        return data

    def write(self, data: bytes) -> int:
        """Send a short frame in one call; return how many bytes the connection took."""
        return self._socket.send(data)
