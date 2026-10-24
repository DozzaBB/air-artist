"""Protocol and design checks against bytes captured from a real Air Artist."""

import struct
import unittest
from pathlib import Path

from airartist.designs import DesignError, app_style_header, load_design, parse_jef
from airartist.guidance import guidance
from airartist.protocol import (
    Cmd, Packet, State, Status, crc16_xmodem, pack_coords, request, unpack_coords,
)

SAMPLE = Path(__file__).parent.parent / "airartist" / "samples" / "Design from capture.jef"

# Requests the official app sent, copied from the PCAPdroid capture.
CAPTURED_REQUESTS = {
    "status": "6a616e6f6d653a000200000000000000" "30000000",
    "notify_jef_length": "6a616e6f6d653a000c000000c00c0000" "14000000",
    "notify_recv_jef": "6a616e6f6d653a000e00000000000000" "14000000",
    "recv_jef_data": "6a616e6f6d653a000f000000c00c0000" "d40c0000",
    "clear": "6a616e6f6d653a001000000000000000" "14000000",
    "start_coord": "6a616e6f6d653a002f00000000000000" "14000000",
}
# The machine's status payload after the app uploaded the sample design.
CAPTURED_STATUS = bytes.fromhex(
    "0100c8012c006740c00c000000000000010000000000" "00c000000000")


class ProtocolTests(unittest.TestCase):
    def test_requests_match_the_app_byte_for_byte(self):
        ours = {
            "status": request(Cmd.MACHINE_STATUS, reply_len=48),
            "notify_jef_length": request(Cmd.NOTIFY_JEF_LENGTH, arg32=3264),
            "notify_recv_jef": request(Cmd.NOTIFY_RECV_JEF),
            "recv_jef_data": request(Cmd.RECV_JEF_DATA, arg32=3264, reply_len=3284),
            "clear": request(Cmd.CLEAR_DATA_BUFFER),
            "start_coord": request(Cmd.GET_START_COORDINATE),
        }
        for name, hexdata in CAPTURED_REQUESTS.items():
            with self.subTest(name):
                self.assertEqual(ours[name].hex(), hexdata)

    def test_status_decode(self):
        st = Status.decode(CAPTURED_STATUS)
        self.assertEqual(st.firmware, "200.1")
        self.assertEqual(st.hoop, 44)
        self.assertEqual(st.design_crc, 0x4067)
        self.assertEqual(st.jef_length, 3264)
        self.assertEqual(st.raw_state, State.NO_DATA)
        self.assertEqual(st.state, State.PAUSED)  # a loaded design shows as paused, like the app
        self.assertIn("needle_up", st.sensor_names())

    def test_crc_matches_what_the_machine_reported(self):
        self.assertEqual(crc16_xmodem(SAMPLE.read_bytes()), 0x4067)
        self.assertEqual(crc16_xmodem(b"123456789"), 0x31C3)  # CRC-16/XMODEM check value

    def test_reply_round_trip(self):
        raw = Packet(Cmd.SEND_JEF_DATA, 1, 0, 0, request=False).encode()
        self.assertTrue(raw.startswith(b"JANOME:\x00"))
        pkt = Packet.decode(raw)
        self.assertFalse(pkt.request)
        self.assertEqual((pkt.cmd, pkt.arg16), (Cmd.SEND_JEF_DATA, 1))

    def test_coords(self):
        self.assertEqual(unpack_coords(pack_coords(-123, 456)), (-123, 456))
        self.assertEqual(unpack_coords(pack_coords(510, -510)), (510, -510))


class DesignTests(unittest.TestCase):
    def test_app_written_jef_passes_through_unchanged(self):
        data = SAMPLE.read_bytes()
        self.assertEqual(app_style_header(data), data)
        design = load_design("x.jef", data)
        self.assertEqual(design.jef, data)
        self.assertEqual(design.parsed.stitch_count, 1483)
        self.assertEqual(design.parsed.bounds(), (-240, -250, 240, 250))
        self.assertFalse(design.errors)

    def test_conversion_keeps_every_stitch(self):
        import io
        import pyembroidery

        pattern = pyembroidery.read(str(SAMPLE))
        original = parse_jef(SAMPLE.read_bytes())
        for fmt in ("dst", "pes", "exp", "vp3"):
            with self.subTest(fmt):
                out = io.BytesIO()
                getattr(pyembroidery, f"write_{fmt}")(pattern, out)
                design = load_design(f"x.{fmt}", out.getvalue())
                self.assertTrue(design.converted)
                self.assertEqual(design.parsed.stitch_count, original.stitch_count)
                pairs = zip(original.xs, original.ys, design.parsed.xs, design.parsed.ys)
                self.assertTrue(all(abs(a - c) <= 1 and abs(b - d) <= 1 for a, b, c, d in pairs))
                header = design.jef
                self.assertEqual(struct.unpack_from("<I", header, 32)[0], 44)
                self.assertEqual(struct.unpack_from("<I", header, 4)[0], 0x0A)

    def test_off_centre_jef_is_recentred(self):
        from airartist.designs import _shift_jef

        shifted = _shift_jef(SAMPLE.read_bytes(), 400, 0)
        self.assertEqual(parse_jef(shifted).bounds(), (160, -250, 640, 250))
        design = load_design("off.jef", shifted)
        self.assertTrue(design.recentred)
        self.assertEqual(design.parsed.bounds(), (-240, -250, 240, 250))

    def test_rejects_bad_files(self):
        with self.assertRaises(DesignError):
            load_design("x.jef", b"not a design")
        with self.assertRaises(DesignError):
            load_design("x.docx", b"whatever")

    def test_outline_contains_design(self):
        design = load_design("x.jef", SAMPLE.read_bytes())
        for kind in ("rect", "octagon"):
            pts = design.outline(kind)
            self.assertLessEqual(len(pts), 11)
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            self.assertEqual((min(xs), min(ys), max(xs), max(ys)), (-240, -250, 240, 250))


class GuidanceTests(unittest.TestCase):
    def test_every_state_has_guidance(self):
        base = bytearray(CAPTURED_STATUS)
        for state in State:
            base[22] = int(state)
            g = guidance(Status.decode(bytes(base)), 1483, "Red", 1)
            self.assertIn(g["level"], ("ok", "info", "action", "error"))
            self.assertTrue(g["title"])

    def test_calibration_and_ready(self):
        base = bytearray(CAPTURED_STATUS)
        self.assertEqual(guidance(Status.decode(bytes(base)))["title"], "Design loaded: ready to embroider")
        base[22] = State.XY_INIT_INCOMPLETE
        self.assertIn("calibrat", guidance(Status.decode(bytes(base)))["title"])


if __name__ == "__main__":
    unittest.main()
