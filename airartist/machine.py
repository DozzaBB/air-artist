"""Network client for the Elna Air Artist: discovery, status polling and commands."""

from __future__ import annotations

import ipaddress
import logging
import re
import select
import socket
import struct
import subprocess
import threading
import time
from typing import Callable

from .protocol import (
    AP_ADDRESS, DISCOVERY_REPLY_LEN, HEADER_LEN, MOVE_LIMIT, PORT, STATUS_REPLY_LEN, Cmd,
    DiscoveryReply, Packet, ProtocolError, State, Status, WiFiEncryption, crc16_xmodem,
    pack_coords, request, supports_remote_move, unpack_coords,
)

log = logging.getLogger("airartist.machine")

STATUS_INTERVAL = 0.4  # the app polls every 400 ms
TCP_STATUS_FALLBACK_AFTER = 2.5
LINK_LOST_AFTER = 15.0  # JDotConnection::ShouldBeRemoved


class MachineError(Exception):
    """A command was refused or could not be carried out."""


Listener = Callable[[str, dict], None]


# --------------------------------------------------------------------------- discovery

def _interfaces() -> list[tuple[str, str]]:
    """(local IPv4, broadcast address) for every interface that has one."""
    found: list[tuple[str, str]] = []
    for cmd in (["ifconfig"], ["ip", "-o", "-4", "addr", "show"]):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        for line in out.splitlines():
            m = re.search(r"inet (?:addr:)?(\d+\.\d+\.\d+\.\d+)(?:/(\d+))?", line)
            if not m or m.group(1).startswith("127."):
                continue
            ip, prefix = m.groups()
            b = re.search(r"(?:broadcast|brd|Bcast:) ?(\d+\.\d+\.\d+\.\d+)", line)
            mask = re.search(r"(?:netmask|Mask:) ?(0x[0-9a-fA-F]+|\d+\.\d+\.\d+\.\d+)", line)
            if b:
                bcast = b.group(1)
            else:
                try:
                    if prefix:
                        net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
                    elif mask:
                        m_ = mask.group(1)
                        m_ = str(ipaddress.IPv4Address(int(m_, 16))) if m_.startswith("0x") else m_
                        net = ipaddress.ip_network(f"{ip}/{m_}", strict=False)
                    else:
                        continue
                except ValueError:
                    continue
                bcast = str(net.broadcast_address)
            if (ip, bcast) not in found:
                found.append((ip, bcast))
        if found:
            break
    return found


def discover(timeout: float = 1.5, port: int = PORT,
             extra_hosts: tuple[str, ...] = (AP_ADDRESS,)) -> list[DiscoveryReply]:
    """Broadcast the discovery packet on every interface and collect machine replies."""
    probe = request(Cmd.MUST_REPLY, reply_len=DISCOVERY_REPLY_LEN)
    sockets: list[tuple[socket.socket, str]] = []
    targets = _interfaces() or [("", "255.255.255.255")]
    for local_ip, bcast in targets:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            # The app binds the discovery socket to port 50521 on the adapter's address.
            s.bind((local_ip, port))
        except OSError:
            s.bind((local_ip, 0))
        s.setblocking(False)
        sockets.append((s, local_ip))
        for dest in (bcast, *extra_hosts):
            try:
                s.sendto(probe, (dest, port))
            except OSError as exc:
                log.debug("discovery send to %s via %s failed: %s", dest, local_ip, exc)

    found: dict[str, DiscoveryReply] = {}
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([s for s, _ in sockets], [], [], 0.1)
            for s in ready:
                local_ip = next(ip for sock, ip in sockets if sock is s)
                try:
                    data, (host, _) = s.recvfrom(2048)
                except OSError:
                    continue
                try:
                    reply = DiscoveryReply.decode(data, host)
                except ProtocolError:
                    continue
                reply.local_ip = local_ip
                found[host] = reply
    finally:
        for s, _ in sockets:
            s.close()
    # A machine can answer on several of our interfaces; list it once.
    unique: dict[str, DiscoveryReply] = {}
    for reply in sorted(found.values(), key=lambda r: r.host):
        unique.setdefault(reply.mac or reply.host, reply)
    return list(unique.values())


def probe_host(host: str, port: int = PORT, timeout: float = 1.0) -> DiscoveryReply | None:
    """Send the discovery packet straight to one address."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.settimeout(timeout)
        s.sendto(request(Cmd.MUST_REPLY, reply_len=DISCOVERY_REPLY_LEN), (host, port))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, (src, _) = s.recvfrom(2048)
            except (socket.timeout, OSError):
                return None
            try:
                return DiscoveryReply.decode(data, src)
            except ProtocolError:
                continue
    finally:
        s.close()
    return None


# --------------------------------------------------------------------------- connection

class MachineClient:
    def __init__(self, host: str, port: int = PORT, model: int = 0, name: str = "",
                 mac: str = "", listener: Listener | None = None):
        self.host = host
        self.port = port
        self.model = model
        self.name = name or host
        self.mac = mac
        self._listener = listener or (lambda event, data: None)
        self._tcp: socket.socket | None = None
        self._udp: socket.socket | None = None
        self._tcp_lock = threading.Lock()
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self.status: Status | None = None
        self._last_status = 0.0
        self._last_udp_status = 0.0
        self.connected = False
        self.busy: str | None = None
        self.last_move_was_stitch = False
        self.last_upload_crc: int | None = None
        self.last_upload_data: bytes | None = None

    # ---- events

    def _emit(self, event: str, **data) -> None:
        try:
            self._listener(event, data)
        except Exception:  # never let a UI listener break the network threads
            log.exception("listener failed for %s", event)

    def _log(self, message: str, level: str = "info") -> None:
        getattr(log, "warning" if level == "warn" else level, log.info)(message)
        self._emit("log", message=message, level=level)

    # ---- lifecycle

    def connect(self, timeout: float = 5.0) -> None:
        self._log(f"Connecting to {self.host}:{self.port}")
        tcp = socket.create_connection((self.host, self.port), timeout=timeout)
        tcp.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        tcp.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        local_ip = tcp.getsockname()[0]
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind((local_ip, 0))
        udp.settimeout(0.5)
        self._tcp, self._udp = tcp, udp
        self._stop.clear()
        self.connected = True
        try:
            self.refresh_status()
        except Exception:
            self.close()
            raise
        if not self.model:
            reply = probe_host(self.host, self.port)
            if reply:
                self.model, self.name, self.mac = reply.model, reply.name, reply.mac
        for target in (self._udp_reader, self._poller):
            t = threading.Thread(target=target, name=target.__name__, daemon=True)
            t.start()
            self._threads.append(t)
        self._log(f"Connected to {self.name} (model {self.model or '?'}, firmware "
                  f"{self.status.firmware if self.status else '?'})")
        self._emit("connection", connected=True)

    def close(self, reason: str = "") -> None:
        was_connected = self.connected
        self.connected = False
        self._stop.set()
        for sock in (self._tcp, self._udp):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._tcp = self._udp = None
        if was_connected:
            self._log(f"Disconnected{': ' + reason if reason else ''}",
                      "warn" if reason else "info")
            self._emit("connection", connected=False, reason=reason)

    def info(self) -> dict:
        return {
            "host": self.host, "port": self.port, "model": self.model, "name": self.name,
            "mac": self.mac, "connected": self.connected, "busy": self.busy,
            "access_point": self.host == AP_ADDRESS,
            "remote_move": self.remote_move,
        }

    @property
    def remote_move(self) -> bool:
        return bool(self.status) and supports_remote_move(self.model, self.status.fw_major)

    # ---- status

    def _set_status(self, payload: bytes, via: str) -> None:
        status = Status.decode(payload, self.model)
        now = time.monotonic()
        self._last_status = now
        if via == "udp":
            self._last_udp_status = now
        changed = self.status is None or status.raw != self.status.raw
        self.status = status
        if changed:
            self._emit("status", status=status.to_json())

    def _udp_reader(self) -> None:
        while not self._stop.is_set():
            udp = self._udp
            if udp is None:
                return
            try:
                data, _ = udp.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                return
            try:
                pkt = Packet.decode(data)
            except ProtocolError:
                continue
            if not pkt.request and pkt.cmd == Cmd.MACHINE_STATUS and len(data) == STATUS_REPLY_LEN:
                self._set_status(pkt.payload, "udp")

    def _poller(self) -> None:
        probe = request(Cmd.MACHINE_STATUS, reply_len=STATUS_REPLY_LEN)
        while not self._stop.wait(STATUS_INTERVAL):
            udp = self._udp
            if udp is None:
                return
            try:
                udp.sendto(probe, (self.host, self.port))
            except OSError as exc:
                log.debug("UDP status send failed: %s", exc)
            idle = self.busy is None and not self._tcp_lock.locked()
            if idle and time.monotonic() - self._last_udp_status > TCP_STATUS_FALLBACK_AFTER:
                # No UDP replies (firewall?): poll over TCP instead.
                try:
                    self.refresh_status()
                except (OSError, ProtocolError, MachineError):
                    pass
            if (idle and self.connected
                    and time.monotonic() - self._last_status > LINK_LOST_AFTER):
                self.close("no response from the machine for 15 s")
                return

    def refresh_status(self) -> Status:
        pkt = self._command(Cmd.MACHINE_STATUS, reply_len=STATUS_REPLY_LEN, quiet=True)
        self._set_status(pkt.payload, "tcp")
        assert self.status is not None
        return self.status

    def wait_for(self, predicate: Callable[[Status], bool], timeout: float) -> Status | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.status is not None and predicate(self.status):
                return self.status
            time.sleep(0.1)
        return None

    # ---- TCP transactions

    def _recv_exact(self, n: int) -> bytes:
        assert self._tcp is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._tcp.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("machine closed the connection")
            buf += chunk
        return bytes(buf)

    def _command(self, cmd: Cmd, arg16: int = 0, arg32: int = 0, reply_len: int = HEADER_LEN,
                 payload: bytes = b"", timeout: float | None = None,
                 progress: Callable[[int, int], None] | None = None, quiet: bool = False) -> Packet:
        if not self.connected or self._tcp is None:
            raise MachineError("Not connected to a machine.")
        data = request(cmd, arg16, arg32, reply_len, payload)
        if timeout is None:
            # The machine moves data at roughly 11.5 kB/s (see PROTOCOL.md).
            timeout = 10 + (len(data) + reply_len) / 4000
        with self._tcp_lock:
            if not quiet:
                self._log(Packet.decode(data).describe(), "debug")
            try:
                self._tcp.settimeout(timeout)
                if progress is None:
                    self._tcp.sendall(data)
                else:
                    step = 1024
                    for off in range(0, len(data), step):
                        self._tcp.sendall(data[off:off + step])
                        progress(min(off + step, len(data)), len(data))
                reply = Packet.decode(self._recv_exact(reply_len))
            except (OSError, ConnectionError) as exc:
                self.close(f"connection error: {exc}")
                raise MachineError(f"Connection to the machine failed: {exc}") from exc
            except ProtocolError as exc:
                self.close(f"protocol error: {exc}")
                raise MachineError(f"Unexpected reply from the machine: {exc}") from exc
        if reply.request or reply.cmd != cmd:
            raise MachineError(f"Machine answered {reply.describe()} to {Cmd(cmd).name}")
        if not quiet:
            self._log(reply.describe(), "debug")
        return reply

    def _run(self, label: str, fn):
        """Mark the client busy while a multi-step operation runs."""
        if self.busy:
            raise MachineError(f"Busy: {self.busy}")
        self.busy = label
        self._emit("busy", busy=label)
        try:
            return fn()
        finally:
            self.busy = None
            self._emit("busy", busy=None)

    def _need_status(self) -> Status:
        """Fresh status for a command's safety checks (the polled copy can be 400 ms old)."""
        return self.refresh_status()

    # ---- design transfer

    def upload_design(self, jef: bytes, replace: bool = False,
                      progress: Callable[[int, int], None] | None = None) -> Status:
        return self._run("Sending design", lambda: self._upload(jef, replace, progress))

    def _upload(self, jef: bytes, replace: bool, progress) -> Status:
        status = self.refresh_status()
        if status.state == State.RUNNING:
            raise MachineError("The machine is embroidering. Pause it before sending a new design.")
        if status.has_design:
            if status.stitch and not replace and status.state != State.COMPLETED:
                raise MachineError("The design on the machine is part-way through. Confirm that "
                                   "you want to replace it.")
            if status.stitch:
                self._log("Rewinding the current design before replacing it")
                self._expect_ok(self._command(Cmd.CLEAR_STITCH_POINTER), "Rewind")
            # The app clears the old design first (cmd 16 is only accepted at stitch 0).
            self._expect_ok(self._command(Cmd.CLEAR_DATA_BUFFER), "Clear the old design")
            status = self.refresh_status()

        if status.hoop and len(jef) > 36 and jef[32] != status.hoop:
            # The app writes the hoop code the machine reports for its attached hoop.
            jef = jef[:32] + struct.pack("<I", status.hoop) + jef[36:]
        data = jef + b"\x00" * (-len(jef) % 4)  # the app pads to a multiple of 4
        self._log(f"Sending design ({len(data):,} bytes)")
        reply = self._command(Cmd.NOTIFY_JEF_LENGTH, arg32=len(data))
        if reply.arg16 == 0:
            raise MachineError("The machine refused the design (it may be too large for its memory).")

        def report(sent: int, total: int) -> None:
            if progress:
                progress(max(0, sent - HEADER_LEN), len(data))

        reply = self._command(Cmd.SEND_JEF_DATA, arg32=len(data), payload=data, progress=report)
        if reply.arg16 == 0:
            raise MachineError("The machine rejected the design data.")
        status = self.refresh_status()
        expected = crc16_xmodem(data)
        self.last_upload_crc = expected
        self.last_upload_data = data
        if status.design_crc != expected or status.jef_length != len(data):
            raise MachineError(
                f"The machine did not confirm the design (CRC {status.design_crc:04X}, expected "
                f"{expected:04X}). Try sending it again.")
        self._log("The machine accepted the design.")
        return status

    def download_design(self) -> bytes:
        return self._run("Reading design", self._download)

    def _download(self) -> bytes:
        status = self.refresh_status()
        reply = self._command(Cmd.NOTIFY_RECV_JEF)
        if reply.arg16 == 0 or reply.arg32 == 0:
            raise MachineError("There is no design on the machine.")
        length = min(reply.arg32, 0xFFFF)
        reply = self._command(Cmd.RECV_JEF_DATA, arg32=length, reply_len=length + HEADER_LEN)
        data = reply.payload
        if crc16_xmodem(data) != status.design_crc:
            self._log("Downloaded design does not match the machine's CRC", "warn")
        return data

    def clear_design(self) -> None:
        status = self.refresh_status()
        if status.state == State.RUNNING:
            raise MachineError("Pause the machine first.")
        if status.stitch:
            raise MachineError("Rewind the design to its start before clearing it.")
        self._expect_ok(self._command(Cmd.CLEAR_DATA_BUFFER), "Clear design")
        self.refresh_status()

    def get_start_coordinate(self) -> tuple[int, int]:
        reply = self._command(Cmd.GET_START_COORDINATE)
        self._expect_ok(reply, "Read start coordinate")
        return unpack_coords(reply.arg32)

    # ---- motion

    def pause(self) -> None:
        if self._need_status().state != State.RUNNING:
            raise MachineError("The machine is not embroidering.")
        self._command(Cmd.PAUSE_EMBROIDERING)

    def rewind_to_start(self) -> None:
        status = self._need_status()
        if status.state == State.RUNNING:
            raise MachineError("Pause the machine first.")
        if status.stitch == 0:
            raise MachineError("The design is already at its start.")
        self._expect_ok(self._command(Cmd.CLEAR_STITCH_POINTER), "Rewind")
        if self.remote_move:
            # Like the app: let the hoop travel back to the first stitch straight away.
            self.last_move_was_stitch = True
            try:
                self.execute_move()
            except MachineError:
                self._log("Rewound. Press the trace button if the hoop did not move.", "warn")

    def move_to_stitch(self, stitch: int) -> None:
        if self._need_status().state == State.RUNNING:
            raise MachineError("Pause the machine first.")
        if stitch < 0:
            raise MachineError(f"Stitch {stitch} is outside the design.")
        self._queue_move(1, stitch)

    def move_to(self, x: int, y: int) -> None:
        """Move the hoop to absolute coordinates in 0.1 mm."""
        if self._need_status().state == State.RUNNING:
            raise MachineError("Pause the machine first.")
        if abs(x) > MOVE_LIMIT or abs(y) > MOVE_LIMIT:
            raise MachineError("That position is outside the hoop (±51 mm).")
        self._queue_move(0, pack_coords(x, y))

    def _queue_move(self, to_stitch: int, value: int) -> None:
        cmd = Cmd.SEND_COORDINATES_REMOTE if self.remote_move else Cmd.SEND_COORDINATES
        reply = self._command(cmd, arg16=to_stitch, arg32=value)
        if reply.arg16 != 1:
            raise MachineError("The machine refused the move.")
        self.last_move_was_stitch = bool(to_stitch)
        if self.remote_move:
            self.execute_move()
        else:
            self._log("Move queued. Press the trace button on the machine to move the hoop.")

    def execute_move(self) -> None:
        reply = self._command(Cmd.MOVE_DESTINATION_REMOTE, arg16=int(self.last_move_was_stitch))
        if reply.arg16 != 1:
            raise MachineError("The machine refused to move the hoop.")

    def retract_hoop(self, retract: bool | None = None) -> None:
        status = self._need_status()
        if status.state in (State.RUNNING, State.UPPER_SHAFT_LOCK, State.AREA_CONFIRM,
                            State.BOBBIN_WINDING):
            raise MachineError("The hoop cannot move right now.")
        if retract is None:  # toggle, like the app's button
            retract = status.state != State.HOOP_RETRACTED
        self._expect_ok(self._command(Cmd.RETRACT_EMBROIDERY_HOOP, arg16=int(retract)),
                        "Retract hoop" if retract else "Return hoop")

    def trace_outline(self, points: list[tuple[int, int]]) -> None:
        """Upload a closed outline (design coordinates, 0.1 mm) for the machine's trace button."""
        status = self._need_status()
        if status.state not in (State.PAUSED, State.COMPLETED):
            raise MachineError("Load a design (and pause) before tracing its outline.")
        # Like JTraceArea::UploadArea: keep every corner within the hoop's reach, measured
        # from where the design starts.
        try:
            ox, oy = self.get_start_coordinate()
        except MachineError:
            ox = oy = 0

        def clamp(v: int, o: int) -> int:
            return max(-MOVE_LIMIT, min(MOVE_LIMIT, v + o)) - o

        pts = [(clamp(x, ox), clamp(y, oy)) for x, y in points][:11]
        deltas, px, py = [], 0, 0
        for x, y in pts:
            deltas.append((x - px, y - py))
            px, py = x, y
        deltas.append((-px, -py))  # back to the start
        body = b"".join(struct.pack("<hh", dx, dy) for dx, dy in deltas).ljust(48, b"\x00")
        self._expect_ok(self._command(Cmd.NOTIFY_AREA_CHECK, arg32=len(deltas)), "Trace outline")
        self._expect_ok(self._command(Cmd.SEND_AREA_DATA, arg32=len(deltas), payload=body),
                        "Trace outline data")
        reply = self._command(Cmd.SELECT_CHECK_MODE, arg16=1)
        if reply.arg16 != 1:
            raise MachineError("The machine did not enter trace mode.")
        self._log("Outline uploaded. Press the trace button on the machine.")

    # ---- settings

    def set_buzzer(self, on: bool) -> None:
        self._expect_ok(self._command(Cmd.SET_BUZZER_VOLUME, arg32=3 if on else 0), "Buzzer")

    def time_statistics(self) -> tuple[int, int]:
        reply = self._command(Cmd.GET_POWER_AND_DRIVE_TIME, reply_len=28)
        if reply.arg16 != 1 or len(reply.payload) != 8:
            raise MachineError("The machine did not report its running time.")
        power_on, drive = struct.unpack("<II", reply.payload)
        return power_on, drive

    def switch_to_access_point(self) -> None:
        if self.host == AP_ADDRESS:
            raise MachineError("The machine is already in access-point mode.")
        self._expect_ok(self._command(Cmd.WIRELESS_SETUP, arg16=1), "Switch to access point")
        self.close("machine is switching to access-point mode")

    def switch_to_client(self, ssid: str, password: str,
                         encryption: int = WiFiEncryption.WPAWPA2_AES) -> None:
        ssid_b, pass_b = ssid.encode("utf-8"), password.encode("utf-8")
        if not ssid_b or len(ssid_b) > 63 or len(pass_b) > 63:
            raise MachineError("SSID and password must be 1-63 bytes.")
        reply = self._command(Cmd.WIRELESS_SETUP, arg16=0, arg32=128)
        if reply.arg16 == 0 or reply.length != 148:
            raise MachineError("The machine refused the Wi-Fi change.")
        body = ssid_b.ljust(64, b"\x00") + pass_b.ljust(64, b"\x00")
        reply = self._command(Cmd.SEND_SETUP_DATA, arg32=int(encryption), payload=body)
        self._expect_ok(reply, "Wi-Fi settings")
        self.close("machine is joining the new Wi-Fi network")

    @staticmethod
    def _expect_ok(reply: Packet, what: str) -> None:
        if reply.arg16 == 0:
            raise MachineError(f"{what}: the machine refused the command.")
