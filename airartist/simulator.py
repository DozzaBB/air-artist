"""A fake Elna Air Artist for testing without the real machine.

Reply formats copy a capture of a real machine (firmware 200.1, hoop 44). It also
simulates sewing so the UI's progress, colour-change and completion handling can be
exercised. The physical buttons are on a small HTTP control port:

    curl localhost:50599/start          # press Start/Stop
    curl localhost:50599/thread-break   # simulate a thread break
    curl localhost:50599/power-cycle    # forget the hoop position (needs calibration)
"""

from __future__ import annotations

import argparse
import socket
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .designs import parse_jef
from .protocol import (
    DEFAULT_HOOP_CODE, HEADER, HEADER_LEN, MAGIC_REPLY, PORT, Cmd, Packet, ProtocolError, Sensors,
    State, crc16_xmodem, pack_coords, unpack_coords,
)

REQUEST_PAYLOAD = {Cmd.SEND_SETUP_DATA: lambda a32: 128, Cmd.SEND_AREA_DATA: lambda a32: 48,
                   Cmd.SEND_JEF_DATA: lambda a32: a32}


def reply(cmd: int, arg16: int = 0, arg32: int = 0, length: int = 0, payload: bytes = b"") -> bytes:
    return HEADER.pack(MAGIC_REPLY, cmd, arg16, arg32 & 0xFFFFFFFF, length) + payload


class FakeMachine:
    def __init__(self, port: int = PORT, host: str = "0.0.0.0", spm: float = 400,
                 name: str = "JANOME-SIM", model: int = 52103, fw: tuple[int, int] = (200, 1),
                 autostart: float | None = None):
        self.port, self.host = port, host
        self.spm = spm
        self.name, self.model, self.fw = name, model, fw
        self.autostart = autostart
        self.lock = threading.RLock()
        self.jef = b""
        self.xs: list[int] = [0]
        self.ys: list[int] = [0]
        self.blocks: list[int] = [1]
        self.stitch = 0
        self.state = State.NO_DATA
        self.retracted = False
        self.calibrated = True
        self.x = self.y = 0
        self.origin = (0, 0)
        self.queued: tuple[int, int] | None = None
        self.buzzer = 3
        self.started = time.monotonic()
        self.drive_seconds = 0.0
        self.pending_jef_len = 0
        self.wifi_client: tuple[str, str, int] | None = None
        self.log: list[str] = []
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._sockets: list[socket.socket] = []
        self._waiting_since: float | None = None

    # ---- state

    def status_payload(self) -> bytes:
        with self.lock:
            p = bytearray(28)
            p[0] = 1
            p[2], p[3] = self.fw
            p[4] = DEFAULT_HOOP_CODE
            struct.pack_into("<H", p, 6, crc16_xmodem(self.jef) if self.jef else 0)
            struct.pack_into("<II", p, 8, len(self.jef), self.stitch)
            color = 1 + sum(1 for b in self.blocks[1:] if self.stitch >= b)
            struct.pack_into("<Hhh", p, 16, color, self.x, self.y)
            state = self.state
            if not self.calibrated:
                state = State.XY_INIT_INCOMPLETE
            elif self.retracted:
                state = State.HOOP_RETRACTED
            p[22] = int(state)
            sensors = Sensors.NEEDLE_UP | Sensors.FOOT
            if self.retracted:
                sensors |= Sensors.HOOP_RETRACTED
            if state in (State.RUNNING, State.JUMP):
                sensors &= ~(Sensors.NEEDLE_UP | Sensors.FOOT)
            p[23] = int(sensors)
            return bytes(p)

    def status_reply(self) -> bytes:
        return reply(Cmd.MACHINE_STATUS, 0, 28, 0, self.status_payload())

    def press_start(self) -> str:
        with self.lock:
            if not self.calibrated or self.retracted:
                return "refused: machine not ready"
            if self.state == State.RUNNING:
                self.state = State.PAUSED
                return "paused"
            if not self.jef:
                return "refused: no design"
            if self.state == State.COMPLETED:
                return "refused: completed (rewind first)"
            self.state = State.RUNNING
            self._waiting_since = None
            return "running"

    # ---- sewing loop

    def _sew(self) -> None:
        last = time.monotonic()
        carry = 0.0
        while not self._stop.wait(0.05):
            now = time.monotonic()
            dt, last = now - last, now
            with self.lock:
                if self.autostart is not None and self.state in (State.PAUSED, State.COLOR_CHANGE) \
                        and self.jef and not self.retracted and self.calibrated:
                    self._waiting_since = self._waiting_since or now
                    if now - self._waiting_since >= self.autostart:
                        self.press_start()
                if self.state != State.RUNNING:
                    carry = 0.0
                    continue
                self.drive_seconds += dt
                carry += dt * self.spm / 60
                steps, carry = int(carry), carry - int(carry)
                for _ in range(steps):
                    if self.stitch >= len(self.xs) - 1:
                        self.state = State.COMPLETED
                        break
                    self.stitch += 1
                    self._follow()
                    if self.stitch in self.blocks[1:] and self.stitch < len(self.xs) - 1:
                        self.state = State.COLOR_CHANGE
                        self._waiting_since = None
                        break

    def _follow(self) -> None:
        ox, oy = self.origin
        self.x, self.y = ox + self.xs[self.stitch], oy + self.ys[self.stitch]

    # ---- network

    def start(self) -> "FakeMachine":
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        tcp.bind((self.host, self.port))
        tcp.listen(4)
        tcp.settimeout(0.3)
        self.port = tcp.getsockname()[1]  # port 0 picks a free one; UDP shares it
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.bind((self.host, self.port))
        udp.settimeout(0.3)
        self._sockets += [udp, tcp]
        for target, arg in ((self._udp_loop, udp), (self._accept_loop, tcp), (self._sew, None)):
            t = threading.Thread(target=target, args=(arg,) if arg else (), daemon=True)
            t.start()
            self._threads.append(t)
        return self

    def stop(self) -> None:
        self._stop.set()
        for s in self._sockets:
            try:
                s.close()
            except OSError:
                pass

    def _udp_loop(self, udp: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                data, addr = udp.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                pkt = Packet.decode(data)
            except ProtocolError:
                continue
            if not pkt.request:
                continue
            if pkt.cmd == Cmd.MUST_REPLY:
                info = self.name.encode()[:15].ljust(16, b"\x00") + bytes.fromhex("0090c2a1b2c3") + b"\x00\x01"
                out = reply(Cmd.MUST_REPLY, 0, self.model, 0, info)
            elif pkt.cmd == Cmd.MACHINE_STATUS:
                out = self.status_reply()
            else:
                continue
            try:
                udp.sendto(out, addr)
            except OSError:
                pass

    def _accept_loop(self, tcp: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _recv(self, conn: socket.socket, n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = conn.recv(n - len(buf))
            if not chunk:
                raise ConnectionError
            buf += chunk
        return bytes(buf)

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(1.0)
        with conn:
            while not self._stop.is_set():
                try:
                    head = self._recv(conn, HEADER_LEN)
                except socket.timeout:
                    continue
                except (ConnectionError, OSError):
                    return
                try:
                    pkt = Packet.decode(head)
                except ProtocolError:
                    return
                need = REQUEST_PAYLOAD.get(pkt.cmd, lambda a32: 0)(pkt.arg32)
                conn.settimeout(30)
                try:
                    payload = self._recv(conn, need) if need else b""
                except (ConnectionError, OSError):
                    return
                conn.settimeout(1.0)
                pkt.payload = payload
                self.log.append(pkt.describe())
                out, close = self.handle(pkt)
                try:
                    conn.sendall(out)
                except OSError:
                    return
                if close:
                    return

    def handle(self, pkt: Packet) -> tuple[bytes, bool]:
        c = pkt.cmd
        with self.lock:
            running = self.state == State.RUNNING
            if c == Cmd.MACHINE_STATUS:
                return self.status_reply(), False
            if c == Cmd.NOTIFY_JEF_LENGTH:
                ok = 0 < pkt.arg32 <= 120_000 and not running
                self.pending_jef_len = pkt.arg32 if ok else 0
                return reply(c, int(ok), pkt.arg32, pkt.arg32 + HEADER_LEN), False
            if c == Cmd.SEND_JEF_DATA:
                ok = self.pending_jef_len == len(pkt.payload) and self._load(pkt.payload)
                return reply(c, int(ok)), False
            if c == Cmd.NOTIFY_RECV_JEF:
                return reply(c, int(bool(self.jef)), len(self.jef), HEADER_LEN), False
            if c == Cmd.RECV_JEF_DATA:
                return reply(c, 0, len(self.jef), 0, self.jef[: pkt.arg32]), False
            if c == Cmd.CLEAR_DATA_BUFFER:
                ok = not running and self.stitch == 0
                if ok:
                    self.jef, self.xs, self.ys, self.blocks = b"", [0], [0], [1]
                    self.state = State.NO_DATA
                return reply(c, int(ok)), False
            if c == Cmd.CLEAR_STITCH_POINTER:
                ok = not running
                if ok:
                    self.stitch = 0
                    self.state = State.PAUSED if self.jef else State.NO_DATA
                    self.queued = (1, 0)  # the hoop follows once the move is executed
                return reply(c, int(ok)), False
            if c == Cmd.PAUSE_EMBROIDERING:
                if running:
                    self.state = State.PAUSED
                return reply(c, 1), False
            if c in (Cmd.SEND_COORDINATES, Cmd.SEND_COORDINATES_REMOTE):
                ok = not running and self.calibrated and not self.retracted
                if ok and pkt.arg16 and pkt.arg32 > len(self.xs) - 1:
                    ok = False
                if ok and not pkt.arg16:
                    x, y = unpack_coords(pkt.arg32)
                    ok = abs(x) <= 510 and abs(y) <= 510
                self.queued = (pkt.arg16, pkt.arg32) if ok else None
                return reply(c, 1 if ok else 0), False
            if c == Cmd.MOVE_DESTINATION_REMOTE:
                if self.queued is None:
                    return reply(c, 0), False
                to_stitch, value = self.queued
                self.queued = None
                if to_stitch:
                    self.stitch = value
                    self._follow()
                    if self.jef and self.state in (State.NO_DATA, State.COMPLETED):
                        self.state = State.PAUSED
                else:
                    x, y = unpack_coords(value)
                    sx, sy = self.xs[self.stitch], self.ys[self.stitch]
                    self.origin = (x - sx, y - sy)
                    self.x, self.y = x, y
                return reply(c, 1), False
            if c == Cmd.RETRACT_EMBROIDERY_HOOP:
                ok = not running
                if ok:
                    self.retracted = bool(pkt.arg16)
                return reply(c, int(ok)), False
            if c == Cmd.GET_START_COORDINATE:
                return reply(c, 1, pack_coords(*self.origin)), False
            if c == Cmd.SET_BUZZER_VOLUME:
                self.buzzer = pkt.arg32
                return reply(c, 1), False
            if c == Cmd.GET_POWER_AND_DRIVE_TIME:
                minutes = int((time.monotonic() - self.started) / 60) + 1234
                return reply(c, 1, 8, 0, struct.pack("<II", minutes, int(self.drive_seconds / 60) + 567)), False
            if c in (Cmd.NOTIFY_AREA_CHECK, Cmd.SEND_AREA_DATA):
                return reply(c, int(bool(self.jef))), False
            if c == Cmd.SELECT_CHECK_MODE:
                return reply(c, 1 if self.jef else 2), False
            if c == Cmd.WIRELESS_SETUP:
                if pkt.arg16:
                    return reply(c, 1), True
                return reply(c, 1, 0, 148), False
            if c == Cmd.SEND_SETUP_DATA:
                ssid = pkt.payload[:64].split(b"\x00")[0].decode()
                pw = pkt.payload[64:].split(b"\x00")[0].decode()
                self.wifi_client = (ssid, pw, pkt.arg32)
                return reply(c, 1), True
            return reply(c, 0), False

    def _load(self, data: bytes) -> bool:
        try:
            parsed = parse_jef(data)
        except Exception:
            return False
        self.jef = data
        self.xs, self.ys, self.blocks = parsed.xs, parsed.ys, parsed.block_starts
        self.stitch = 0
        self.origin = (0, 0)
        self.x = self.y = 0
        self.state = State.NO_DATA  # a real machine reports 0 with a non-zero JEF length
        return True


def control_server(machine: FakeMachine, port: int) -> ThreadingHTTPServer:
    actions = {
        "/start": machine.press_start,
        "/thread-break": lambda: _set(machine, State.THREAD_BREAK),
        "/power-cycle": lambda: _power_cycle(machine),
        "/calibrate": lambda: setattr(machine, "calibrated", True) or "calibrated",
    }

    class Control(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:
            pass

        def do_GET(self) -> None:
            fn = actions.get(self.path.rstrip("/"))
            body = (fn() if fn else "unknown; try " + ", ".join(actions)).encode()
            self.send_response(200 if fn else 404)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(body + b"\n")

    httpd = ThreadingHTTPServer(("127.0.0.1", port), Control)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _set(machine: FakeMachine, state: State) -> str:
    with machine.lock:
        machine.state = state
    return state.name.lower()


def _power_cycle(machine: FakeMachine) -> str:
    with machine.lock:
        machine.calibrated = False
        machine.state = State.PAUSED if machine.jef else State.NO_DATA
    return "needs calibration (curl /calibrate)"


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Simulated Elna Air Artist for testing.")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--control-port", type=int, default=50599)
    ap.add_argument("--spm", type=float, default=400, help="stitches per minute")
    ap.add_argument("--autostart", type=float, default=None,
                    help="press Start automatically this many seconds after it is needed")
    args = ap.parse_args(argv)
    machine = FakeMachine(args.port, args.host, args.spm, autostart=args.autostart).start()
    control_server(machine, args.control_port)
    print(f"Simulated Air Artist on port {machine.port}; buttons at "
          f"http://127.0.0.1:{args.control_port}/start", flush=True)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        machine.stop()


if __name__ == "__main__":
    main()
