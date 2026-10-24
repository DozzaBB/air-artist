"""Wire format of the Janome "dot" protocol spoken by the Elna Air Artist.

See PROTOCOL.md for where each value comes from.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from enum import IntEnum, IntFlag

PORT = 50521
AP_ADDRESS = "192.168.16.254"
AP_PASSWORD = "12345678"

MAGIC_REQUEST = b"janome:\x00"
MAGIC_REPLY = b"JANOME:\x00"
HEADER = struct.Struct("<8sHHII")  # magic, command, arg16, arg32, length
HEADER_LEN = HEADER.size  # 20
STATUS_LEN = 28
DISCOVERY_REPLY_LEN = 44
STATUS_REPLY_LEN = HEADER_LEN + STATUS_LEN  # 48

# Machines whose firmware can move the hoop on request (cmd 54 + 55).
REMOTE_MOVE_MODELS = {52102, 52103}
REMOTE_MOVE_MIN_FW = 200
MOVE_LIMIT = 510  # 0.1 mm, the app clamps hoop coordinates to +-51 mm
MAX_STITCHES = 25_000
DEFAULT_HOOP_CODE = 44  # reported by a real Air Artist in status byte 4 and used in its JEFs


class Cmd(IntEnum):
    NOOP = 0
    MUST_REPLY = 1  # discovery
    MACHINE_STATUS = 2
    WIRELESS_SETUP = 5
    SEND_SETUP_DATA = 6
    GET_POWER_AND_DRIVE_TIME = 8
    NOTIFY_JEF_LENGTH = 12
    SEND_JEF_DATA = 13
    NOTIFY_RECV_JEF = 14
    RECV_JEF_DATA = 15
    CLEAR_DATA_BUFFER = 16
    CLEAR_STITCH_POINTER = 17
    PAUSE_EMBROIDERING = 18
    NOTIFY_AREA_CHECK = 40
    SEND_AREA_DATA = 41
    SELECT_CHECK_MODE = 42
    NOTIFY_COORDINATES = 43
    SEND_COORDINATES = 44
    RETRACT_EMBROIDERY_HOOP = 46
    GET_START_COORDINATE = 47
    SET_BUZZER_VOLUME = 51
    SEND_COORDINATES_REMOTE = 54
    MOVE_DESTINATION_REMOTE = 55


class State(IntEnum):
    NO_DATA = 0
    RUNNING = 1
    RESERVED = 2
    COLOR_CHANGE = 3
    PAUSED = 4
    COMPLETED = 5
    THREAD_BREAK = 6
    UPPER_SHAFT_LOCK = 7
    AREA_CONFIRM = 8
    JOGGING = 9
    FRAME_MOVE = 10
    BOBBIN_WINDING = 11
    JUMP = 12
    HOOP_RETRACTED = 13
    FATAL_ERROR = 14
    XY_INIT_INCOMPLETE = 15
    CANNOT_WIND_BOBBIN = 16
    MOVEMENT_QUEUED = 97
    QUERY_RESTORE = 98
    NO_CONNECTION = 99


STATE_LABELS = {
    State.NO_DATA: "No design",
    State.RUNNING: "Embroidering",
    State.RESERVED: "Reserved",
    State.COLOR_CHANGE: "Change thread colour",
    State.PAUSED: "Paused",
    State.COMPLETED: "Completed",
    State.THREAD_BREAK: "Thread break",
    State.UPPER_SHAFT_LOCK: "Upper shaft locked",
    State.AREA_CONFIRM: "Confirming area",
    State.JOGGING: "Jogging",
    State.FRAME_MOVE: "Hoop moving",
    State.BOBBIN_WINDING: "Winding bobbin",
    State.JUMP: "Jumping",
    State.HOOP_RETRACTED: "Hoop retracted",
    State.FATAL_ERROR: "Fatal error - restart machine",
    State.XY_INIT_INCOMPLETE: "Hoop not initialised",
    State.CANNOT_WIND_BOBBIN: "Cannot wind bobbin",
    State.MOVEMENT_QUEUED: "Move queued - press trace",
    State.QUERY_RESTORE: "Restore pending",
    State.NO_CONNECTION: "Not connected",
}


class Sensors(IntFlag):
    FREE_MOTION = 1
    MOTION_DATA_QUEUED = 2
    HOOP_RETRACTED = 8
    THREAD = 16
    SPOOL = 32
    FOOT = 64
    NEEDLE_UP = 128


class WiFiEncryption(IntEnum):
    NONE = 0
    WEP_OPEN = 1
    WEP = 2
    WPA_TKIP = 3
    WPA_AES = 4
    WPA2_TKIP = 5
    WPA2_AES = 6
    WPAWPA2_TKIP = 7
    WPAWPA2_AES = 8


class ProtocolError(Exception):
    pass


@dataclass
class Packet:
    cmd: int
    arg16: int = 0
    arg32: int = 0
    length: int = HEADER_LEN
    payload: bytes = b""
    request: bool = True

    def encode(self) -> bytes:
        magic = MAGIC_REQUEST if self.request else MAGIC_REPLY
        return HEADER.pack(magic, self.cmd, self.arg16 & 0xFFFF, self.arg32 & 0xFFFFFFFF,
                           self.length & 0xFFFFFFFF) + self.payload

    @classmethod
    def decode(cls, data: bytes) -> "Packet":
        if len(data) < HEADER_LEN:
            raise ProtocolError(f"short packet ({len(data)} bytes)")
        magic, cmd, arg16, arg32, length = HEADER.unpack_from(data)
        if magic not in (MAGIC_REQUEST, MAGIC_REPLY):
            raise ProtocolError(f"bad magic {magic!r}")
        return cls(cmd, arg16, arg32, length, bytes(data[HEADER_LEN:]), magic == MAGIC_REQUEST)

    def describe(self) -> str:
        try:
            name = Cmd(self.cmd).name
        except ValueError:
            name = str(self.cmd)
        direction = "->" if self.request else "<-"
        extra = f" +{len(self.payload)}B" if self.payload else ""
        return f"{direction} {name} arg16={self.arg16} arg32={self.arg32} len={self.length}{extra}"


def request(cmd: int, arg16: int = 0, arg32: int = 0, reply_len: int = HEADER_LEN,
            payload: bytes = b"") -> bytes:
    """Encode an app -> machine packet. reply_len is the reply size the machine sends back."""
    return Packet(cmd, arg16, arg32, reply_len, payload, request=True).encode()


def pack_coords(x: int, y: int) -> int:
    return (x & 0xFFFF) | ((y & 0xFFFF) << 16)


def unpack_coords(value: int) -> tuple[int, int]:
    x = value & 0xFFFF
    y = (value >> 16) & 0xFFFF
    return (x - 0x10000 if x & 0x8000 else x), (y - 0x10000 if y & 0x8000 else y)


def crc16_xmodem(data: bytes) -> int:
    """RsCrcCheck() in the app: CRC-16, poly 0x1021, init 0, no reflection."""
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


@dataclass
class Status:
    raw: bytes
    fw_major: int
    fw_minor: int
    hoop: int
    design_crc: int
    jef_length: int
    stitch: int
    color: int
    x: int
    y: int
    raw_state: int
    sensors: int
    state: int = field(default=0)

    @classmethod
    def decode(cls, payload: bytes, model: int = 0) -> "Status":
        if len(payload) < STATUS_LEN:
            raise ProtocolError(f"status payload is {len(payload)} bytes, expected {STATUS_LEN}")
        p = payload[:STATUS_LEN]
        fw_major, fw_minor, hoop = p[2], p[3], p[4]
        (design_crc,) = struct.unpack_from("<H", p, 6)
        jef_length, stitch = struct.unpack_from("<II", p, 8)
        color, x, y = struct.unpack_from("<Hhh", p, 16)
        raw_state, sensors = p[22], p[23]

        # Mirror JDotConnection::ProcessStatusPacket's adjustments.
        state = raw_state
        if state == State.NO_DATA and jef_length != 0:
            state = State.PAUSED
        if fw_major <= 101:
            sensors |= Sensors.NEEDLE_UP
        if (sensors & Sensors.MOTION_DATA_QUEUED and fw_major >= 100
                and (state > 15 or not (1 << state) & 0xDD82)):
            state = State.MOVEMENT_QUEUED
        return cls(bytes(p), fw_major, fw_minor, hoop, design_crc, jef_length, stitch, color, x, y,
                   raw_state, sensors, state)

    @property
    def firmware(self) -> str:
        return f"{self.fw_major}.{self.fw_minor}"

    @property
    def has_design(self) -> bool:
        return self.jef_length != 0

    @property
    def state_label(self) -> str:
        try:
            return STATE_LABELS[State(self.state)]
        except ValueError:
            return f"Unknown state {self.state}"

    def sensor_names(self) -> list[str]:
        return [s.name.lower() for s in Sensors if self.sensors & s]

    def to_json(self) -> dict:
        return {
            "state": self.state,
            "raw_state": self.raw_state,
            "state_label": self.state_label,
            "firmware": self.firmware,
            "fw_major": self.fw_major,
            "hoop": self.hoop,
            "design_crc": self.design_crc,
            "jef_length": self.jef_length,
            "has_design": self.has_design,
            "stitch": self.stitch,
            "color": self.color,
            "x": self.x,
            "y": self.y,
            "sensors": self.sensors,
            "sensor_names": self.sensor_names(),
            "raw_hex": self.raw.hex(" "),
        }


@dataclass
class DiscoveryReply:
    host: str
    model: int
    name: str
    mac: str
    flag: int
    local_ip: str = ""

    @classmethod
    def decode(cls, data: bytes, host: str) -> "DiscoveryReply":
        pkt = Packet.decode(data)
        if pkt.request or pkt.cmd != Cmd.MUST_REPLY or len(data) != DISCOVERY_REPLY_LEN:
            raise ProtocolError("not a discovery reply")
        info = pkt.payload
        name = info[:16].split(b"\x00", 1)[0].decode("latin-1")
        mac = ":".join(f"{b:02X}" for b in info[16:22])
        return cls(host, pkt.arg32, name, mac, info[23])

    def to_json(self) -> dict:
        return {"host": self.host, "model": self.model, "name": self.name, "mac": self.mac,
                "local_ip": self.local_ip, "access_point": self.host == AP_ADDRESS}


def supports_remote_move(model: int, fw_major: int) -> bool:
    return model in REMOTE_MOVE_MODELS and fw_major >= REMOTE_MOVE_MIN_FW
