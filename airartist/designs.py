"""Embroidery design loading: JEF parsing, format conversion and validation.

The machine only understands JEF. Every design goes through pyembroidery and is then
rewritten with the same header conventions as the official app (seen in a capture of
it talking to a real Air Artist). Coordinates are JEF-native 0.1 mm units with y up,
which is the frame the machine reports hoop positions in.
"""

from __future__ import annotations

import io
import os
import struct
import tempfile
from dataclasses import dataclass, field

from .protocol import DEFAULT_HOOP_CODE, MAX_STITCHES, MOVE_LIMIT, crc16_xmodem

JEF_HEADER_LEN = 116
JEF_HOOP_OFFSET = 32
APP_JEF_FLAGS = 0x0A
APP_THREAD_TYPE = 0x11
ZERO_JUMP = b"\x80\x02\x00\x00"
# (half width, half height) of the hoops whose edge distances a JEF header records.
JEF_HOOPS = ((550, 550), (250, 250), (700, 1000), (700, 1000))

SUPPORTED_EXTENSIONS = (
    "jef", "pes", "pec", "dst", "exp", "vp3", "xxx", "hus", "vip", "sew", "jpx", "u01",
    "shv", "10o", "100", "bro", "dat", "dsb", "dsz", "emd", "exy", "fxy", "gt", "inb",
    "inf", "ksm", "max", "mit", "new", "pcd", "pcm", "pcq", "pcs", "phb", "phc", "pmv",
    "stc", "stx", "tap", "tbf", "zhs", "zxy",
)

FLAG_JUMP = 1
FLAG_COLOR_CHANGE = 2


class DesignError(Exception):
    pass


def _jef_palette() -> list[tuple[str, str]]:
    """(hex, name) per JEF thread index; index 0 is "no colour"."""
    from pyembroidery.EmbThreadJef import get_thread_set

    out = []
    for thread in get_thread_set():
        if thread is None:
            out.append(("#808080", "Unknown"))
        else:
            out.append((thread.hex_color(), thread.description or ""))
    return out


JEF_PALETTE = _jef_palette()


@dataclass
class ParsedJef:
    stitch_offset: int
    color_indices: list[int]
    hoop_code: int
    point_count: int
    # One entry per stitch record (commands fold into the next stitch) and entry 0 is
    # the origin, which is what the machine's stitch pointer counts.
    xs: list[int]
    ys: list[int]
    flags: bytearray
    block_starts: list[int]

    @property
    def stitch_count(self) -> int:
        return len(self.xs) - 1

    def bounds(self) -> tuple[int, int, int, int]:
        xs, ys = self.xs[1:] or [0], self.ys[1:] or [0]
        return min(xs), min(ys), max(xs), max(ys)


def _s8(b: int) -> int:
    return b - 256 if b > 127 else b


def parse_jef(data: bytes) -> ParsedJef:
    if len(data) < JEF_HEADER_LEN:
        raise DesignError("File is too short to be a JEF design.")
    (stitch_offset,) = struct.unpack_from("<I", data, 0)
    color_count, point_count, hoop_code = struct.unpack_from("<III", data, 24)
    if not (JEF_HEADER_LEN <= stitch_offset < len(data)) or color_count > 1000:
        raise DesignError("This does not look like a valid JEF file.")
    colors = []
    for i in range(color_count):
        off = JEF_HEADER_LEN + 4 * i
        if off + 4 > stitch_offset:
            break
        colors.append(abs(struct.unpack_from("<i", data, off)[0]))

    xs, ys = [0], [0]
    flags = bytearray([0])
    block_starts = [1]
    x = y = 0
    pending = 0
    i, end = stitch_offset, len(data) - 1
    while i < end:
        b0, b1 = data[i], data[i + 1]
        if b0 == 0x80:
            if b1 == 0x10 or i + 3 >= len(data):
                break
            x += _s8(data[i + 2])
            y += _s8(data[i + 3])
            if b1 == 0x01:
                pending |= FLAG_COLOR_CHANGE | FLAG_JUMP
                block_starts.append(len(xs))
            elif b1 == 0x02:
                pending |= FLAG_JUMP
            i += 4
            continue
        x += _s8(b0)
        y += _s8(b1)
        xs.append(x)
        ys.append(y)
        flags.append(pending)
        pending = 0
        i += 2
    block_starts = [b for b in block_starts if b < len(xs)] or [1]
    return ParsedJef(stitch_offset, colors, hoop_code, point_count, xs, ys, flags, block_starts)


def with_hoop_code(jef: bytes, code: int) -> bytes:
    buf = bytearray(jef)
    struct.pack_into("<I", buf, JEF_HOOP_OFFSET, code)
    return bytes(buf)


def pad4(data: bytes) -> bytes:
    return data + b"\x00" * (-len(data) % 4)


def app_style_header(jef: bytes, hoop_code: int = DEFAULT_HOOP_CODE) -> bytes:
    """Rewrite a standard JEF header the way the dot Customizer app writes it."""
    if len(jef) < JEF_HEADER_LEN:
        raise DesignError("File is too short to be a JEF design.")
    parsed = parse_jef(jef)
    buf = bytearray(jef)
    n = len(parsed.color_indices)
    minx, miny, maxx, maxy = parsed.bounds()
    left, top, right, bottom = max(0, -minx), max(0, maxy), max(0, maxx), max(0, -miny)
    struct.pack_into("<I", buf, 4, APP_JEF_FLAGS)
    struct.pack_into("<I", buf, JEF_HOOP_OFFSET, hoop_code)
    struct.pack_into("<4i", buf, 36, left, top, right, bottom)
    for k, (hx, hy) in enumerate(JEF_HOOPS):
        edges = (hx - left, hy - top, hx - right, hy - bottom)
        if min(edges) <= 0:
            edges = (-1, -1, -1, -1)
        struct.pack_into("<4i", buf, 52 + 16 * k, *edges)
    types_off = JEF_HEADER_LEN + 4 * n
    if types_off + 4 * n <= parsed.stitch_offset:
        for k in range(n):
            struct.pack_into("<I", buf, types_off + 4 * k, APP_THREAD_TYPE)
    off = parsed.stitch_offset
    if bytes(buf[off:off + 4]) != ZERO_JUMP:
        buf[off:off] = ZERO_JUMP
        struct.pack_into("<I", buf, 28, parsed.point_count + 2)
    return bytes(buf)


@dataclass
class Design:
    name: str
    source_format: str
    jef: bytes
    parsed: ParsedJef
    converted: bool = False
    recentred: bool = False
    rotation: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def crc(self) -> int:
        return crc16_xmodem(pad4(self.jef))

    def colors(self) -> list[dict]:
        out = []
        for n in range(len(self.parsed.block_starts)):
            idx = self.parsed.color_indices[n] if n < len(self.parsed.color_indices) else 0
            hex_color, label = JEF_PALETTE[idx % len(JEF_PALETTE)]
            out.append({"number": n + 1, "index": idx, "hex": hex_color, "name": label})
        return out

    def to_json(self, points: bool = True) -> dict:
        p = self.parsed
        minx, miny, maxx, maxy = p.bounds()
        info = {
            "name": self.name,
            "source_format": self.source_format,
            "converted": self.converted,
            "recentred": self.recentred,
            "rotation": self.rotation,
            "stitches": p.stitch_count,
            "width_mm": round((maxx - minx) / 10, 1),
            "height_mm": round((maxy - miny) / 10, 1),
            "bounds": [minx, miny, maxx, maxy],
            "colors": self.colors(),
            "block_starts": p.block_starts,
            "hoop_code": p.hoop_code,
            "jef_bytes": len(self.jef),
            "crc": self.crc,
            "warnings": self.warnings,
            "errors": self.errors,
            "sendable": not self.errors,
        }
        if points:
            flat = [0] * (2 * len(p.xs))
            flat[0::2] = p.xs
            flat[1::2] = p.ys
            info["points"] = flat
            info["flags"] = list(p.flags)
        return info

    def outline(self, kind: str = "rect") -> list[tuple[int, int]]:
        """Corner points for the machine's trace function."""
        minx, miny, maxx, maxy = self.parsed.bounds()
        if kind == "rect":
            return [(minx, maxy), (maxx, maxy), (maxx, miny), (minx, miny)]
        # A bounding octagon: always contains the design and fits the 11-point limit.
        xs, ys = self.parsed.xs[1:], self.parsed.ys[1:]
        s_max = max(x + y for x, y in zip(xs, ys))
        s_min = min(x + y for x, y in zip(xs, ys))
        d_max = max(x - y for x, y in zip(xs, ys))
        d_min = min(x - y for x, y in zip(xs, ys))
        pts = [
            (s_max - maxy, maxy), (maxx, s_max - maxx), (maxx, maxx - d_max), (d_max + miny, miny),
            (s_min - miny, miny), (minx, s_min - minx), (minx, minx - d_min), (d_min + maxy, maxy),
        ]
        out: list[tuple[int, int]] = []
        for pt in pts:
            if not out or out[-1] != pt:
                out.append(pt)
        return out


def _read_pattern(name: str, data: bytes, ext: str):
    import pyembroidery

    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, f"design.{ext}")
        with open(path, "wb") as f:
            f.write(data)
        try:
            pattern = pyembroidery.read(path)
        except Exception as exc:  # pyembroidery raises many kinds of errors on bad input
            raise DesignError(f"Could not read {name}: {exc}") from exc
    if pattern is None or not pattern.stitches:
        raise DesignError(f"Could not read any stitches from {name}.")
    return pattern


# The app marks a thread trim with three tiny jumps before the travel jump.
TRIM_SIGNATURE = ((0, 1), (0, -1), (0, 1))
MAX_DELTA = 127


def _moves(dx: int, dy: int):
    """Split a relative move into steps that fit a signed byte."""
    steps = max(1, -(-max(abs(dx), abs(dy)) // MAX_DELTA))
    px = py = 0
    for k in range(1, steps + 1):
        nx, ny = round(dx * k / steps), round(dy * k / steps)
        yield nx - px, ny - py
        px, py = nx, ny


def _build_jef(body: bytes, palette: list[int], hoop_code: int) -> bytes:
    import datetime

    n = len(palette)
    head = bytearray(JEF_HEADER_LEN + 8 * n)
    struct.pack_into("<II", head, 0, len(head), APP_JEF_FLAGS)
    head[8:22] = datetime.datetime.now().strftime("%Y%m%d%H%M%S").encode()
    struct.pack_into("<III", head, 24, n, len(body) // 2, hoop_code)
    for k, idx in enumerate(palette):
        struct.pack_into("<I", head, JEF_HEADER_LEN + 4 * k, idx)
    return app_style_header(bytes(head) + body, hoop_code)


def _encode(pattern, hoop_code: int = DEFAULT_HOOP_CODE) -> bytes:
    """Encode a pyembroidery pattern the way the dot Customizer app writes JEF files."""
    from pyembroidery.EmbConstant import (
        COLOR_CHANGE, COMMAND_MASK, END, JUMP, STITCH, STOP, TRIM,
    )
    from pyembroidery.EmbThreadJef import get_thread_set

    pattern = pattern.get_normalized_pattern(
        {"max_stitch": MAX_DELTA, "max_jump": MAX_DELTA, "full_jump": True, "round": True})
    jef_threads = get_thread_set()
    blocks = 1 + sum(1 for st in pattern.stitches if st[2] & COMMAND_MASK in (COLOR_CHANGE, STOP))
    palette = [max(1, pattern.get_thread_or_filler(k).find_nearest_color_index(jef_threads))
               for k in range(blocks)]

    body = bytearray(ZERO_JUMP)
    cx = cy = 0  # current position in JEF-native units (y up)

    def emit(prefix: bytes, dx: int, dy: int) -> None:
        nonlocal cx, cy
        for sx, sy in _moves(dx, dy):
            body.extend(prefix + struct.pack("bb", sx, sy))
            cx += sx
            cy += sy

    for x, y, cmd in pattern.stitches:
        c = cmd & COMMAND_MASK
        tx, ty = int(round(x)), -int(round(y))
        if c == STITCH:
            emit(b"", tx - cx, ty - cy)
        elif c == JUMP:
            emit(b"\x80\x02", tx - cx, ty - cy)
        elif c == TRIM:
            for dx, dy in TRIM_SIGNATURE:
                emit(b"\x80\x02", dx, dy)
        elif c in (COLOR_CHANGE, STOP):
            emit(b"\x80\x01", tx - cx, ty - cy)
        elif c == END:
            break
    body.extend(b"\x80\x10")
    return _build_jef(bytes(body), palette, hoop_code)


def _shift_jef(jef: bytes, dx: int, dy: int) -> bytes:
    """Move a whole JEF design by inserting a jump at the start of its stitch data."""
    parsed = parse_jef(jef)
    jumps = b"".join(b"\x80\x02" + struct.pack("bb", sx, sy) for sx, sy in _moves(dx, dy))
    off = parsed.stitch_offset + (len(ZERO_JUMP) if jef[parsed.stitch_offset:][:4] == ZERO_JUMP else 0)
    buf = bytearray(jef[:off] + jumps + jef[off:])
    struct.pack_into("<I", buf, 28, parsed.point_count + len(jumps) // 2)
    return bytes(buf)


def load_design(name: str, data: bytes) -> Design:
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if ext not in SUPPORTED_EXTENSIONS:
        raise DesignError(f"Unsupported file type .{ext or '?'}")

    converted = recentred = False
    if ext == "jef":
        # Keep the stitch data exactly as it is; only normalise the header.
        jef = data
        minx, miny, maxx, maxy = parse_jef(jef).bounds()
        reach = max(abs(minx), abs(maxx), abs(miny), abs(maxy))
        if reach > MOVE_LIMIT and maxx - minx <= 2 * MOVE_LIMIT and maxy - miny <= 2 * MOVE_LIMIT:
            jef = _shift_jef(jef, -round((minx + maxx) / 2), -round((miny + maxy) / 2))
            recentred = True
        jef = app_style_header(jef)
    else:
        pattern = _read_pattern(name, data, ext)
        pattern.move_center_to_origin()
        jef = _encode(pattern)
        converted = True
    design = Design(name, ext, jef, parse_jef(jef), converted=converted, recentred=recentred)
    validate(design)
    return design


def rotate_design(design: Design, quarter_turns: int) -> Design:
    """Return a design rotated clockwise in 90-degree increments."""
    turns = quarter_turns % 4
    if not turns:
        return design
    pattern = _read_pattern(design.name, design.jef, "jef")
    rotated = []
    for x, y, command in pattern.stitches:
        for _ in range(turns):
            x, y = -y, x
        rotated.append((x, y, command))
    pattern.stitches = rotated
    jef = _encode(pattern, design.parsed.hoop_code)
    result = Design(design.name, design.source_format, jef, parse_jef(jef),
                    converted=design.converted, recentred=design.recentred,
                    rotation=(design.rotation + turns * 90) % 360)
    validate(result)
    return result


def design_from_machine(jef: bytes) -> Design:
    design = Design("Design on the machine", "jef", jef, parse_jef(jef))
    validate(design)
    return design


def validate(design: Design) -> None:
    p = design.parsed
    if p.stitch_count == 0:
        design.errors.append("The design has no stitches.")
        return
    if p.stitch_count > MAX_STITCHES:
        design.errors.append(
            f"The design has {p.stitch_count:,} stitches; the machine takes at most {MAX_STITCHES:,}.")
    minx, miny, maxx, maxy = p.bounds()
    if max(abs(minx), abs(maxx), abs(miny), abs(maxy)) > MOVE_LIMIT:
        design.errors.append(
            f"The design is {(maxx - minx) / 10:.1f} × {(maxy - miny) / 10:.1f} mm and does not fit "
            "the 102 × 102 mm embroidery area.")
    if design.converted:
        design.warnings.append(
            f"Converted from .{design.source_format.upper()} and centred in the hoop. Thread colours "
            "were matched to the nearest Janome colours.")
    if design.recentred:
        design.warnings.append("The design was off-centre, so it was moved to the middle of the hoop.")
