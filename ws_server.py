#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Minimal, zero-dependency RFC 6455 WebSocket implementation for Python stdlib http.server.

Allows upgrading a BaseHTTPRequestHandler connection on the same HTTP port to a full-duplex
WebSocket connection for interactive SSH / Local PTY terminal streaming.
"""
import base64
import hashlib
import socket
import struct
import threading

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

OP_CONT = 0x0
OP_TEXT = 0x1
OP_BIN = 0x2
OP_CLOSE = 0x8
OP_PING = 0x9
OP_PONG = 0xA


class WebSocketClosed(Exception):
    pass


class WebSocketConnection:
    """Thread-safe RFC 6455 WebSocket wrapper over a raw TCP socket."""

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.closed = False
        self._send_lock = threading.Lock()
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    @classmethod
    def upgrade(cls, handler) -> "WebSocketConnection":
        """Perform the RFC 6455 handshake on a BaseHTTPRequestHandler."""
        key = handler.headers.get("Sec-WebSocket-Key")
        upgrade = (handler.headers.get("Upgrade") or "").lower()
        if not key or upgrade != "websocket":
            raise ValueError("Invalid WebSocket upgrade headers")

        accept = base64.b64encode(
            hashlib.sha1((key.strip() + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        resp = (
            "HTTP/1.1 101 Switching Protocols\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "\r\n"
        )
        handler.wfile.write(resp.encode("ascii"))
        handler.wfile.flush()
        handler.close_connection = True
        return cls(handler.connection)

    def _recv_exact(self, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise WebSocketClosed("EOF")
            buf.extend(chunk)
        return bytes(buf)

    def recv(self):
        """Receive one complete WebSocket message (str for text, bytes for binary, None on close)."""
        msg_opcode = None
        fragments = bytearray()

        while True:
            hdr = self._recv_exact(2)
            b1, b2 = hdr[0], hdr[1]
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F

            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]

            if length > 16 * 1024 * 1024:
                self.close(1009)
                raise WebSocketClosed("Frame too large")

            mask_key = self._recv_exact(4) if masked else None
            payload = self._recv_exact(length) if length else b""

            if masked and payload:
                payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))

            if opcode == OP_CLOSE:
                self.close(1000)
                return None
            elif opcode == OP_PING:
                self._send_frame(OP_PONG, payload)
                continue
            elif opcode == OP_PONG:
                continue

            if opcode != OP_CONT:
                msg_opcode = opcode
                fragments = bytearray(payload)
            else:
                fragments.extend(payload)

            if fin:
                if msg_opcode == OP_TEXT:
                    return fragments.decode("utf-8", "replace")
                return bytes(fragments)

    def _send_frame(self, opcode: int, payload: bytes):
        if self.closed:
            return
        n = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(127)
            header.extend(struct.pack("!Q", n))

        with self._send_lock:
            if self.closed:
                return
            try:
                self.sock.sendall(bytes(header) + payload)
            except OSError:
                self.closed = True

    def send_text(self, text: str):
        self._send_frame(OP_TEXT, text.encode("utf-8"))

    def send_bytes(self, data: bytes):
        self._send_frame(OP_BIN, data)

    def close(self, code: int = 1000):
        if self.closed:
            return
        try:
            self._send_frame(OP_CLOSE, struct.pack("!H", code))
        except Exception:
            pass
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass
