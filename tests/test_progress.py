import unittest
from pathlib import Path

from airartist.progress import NOMINAL_SPM, RateMeter, colour_timing
from airartist.protocol import State, Status

SAMPLE_STATUS = bytes.fromhex("0100c8012c006740c00c000000000000010000000000" "00c000000000")


def status(stitch: int, state: State) -> Status:
    raw = bytearray(SAMPLE_STATUS)
    raw[12:16] = stitch.to_bytes(4, "little")
    raw[22] = int(state)
    return Status.decode(bytes(raw))


class RateMeterTests(unittest.TestCase):
    def test_falls_back_to_nominal_speed(self):
        meter = RateMeter()
        self.assertEqual(meter.rate(), (NOMINAL_SPM, True))
        meter.update(status(0, State.RUNNING), now=0)
        meter.update(status(5, State.RUNNING), now=1)
        self.assertEqual(meter.rate(), (NOMINAL_SPM, True))  # one second is too little data

    def test_measures_only_while_sewing(self):
        meter = RateMeter()
        t, stitch = 0.0, 0
        for _ in range(30):  # 12 s at 10 stitches / 0.4 s = 1500 spm
            meter.update(status(stitch, State.RUNNING), now=t)
            t += 0.4
            stitch += 10
        spm, estimated = meter.rate()
        self.assertFalse(estimated)
        self.assertAlmostEqual(spm, 1500, delta=1)
        # A long pause and a colour change don't change the measured rate...
        meter.update(status(stitch, State.PAUSED), now=t + 1)
        meter.update(status(stitch, State.COLOR_CHANGE), now=t + 300)
        self.assertAlmostEqual(meter.rate()[0], 1500, delta=1)
        # ...and neither does the gap before sewing resumes.
        meter.update(status(stitch, State.RUNNING), now=t + 600)
        meter.update(status(stitch + 10, State.RUNNING), now=t + 600.4)
        self.assertAlmostEqual(meter.rate()[0], 1500, delta=1)


class ColourTimingTests(unittest.TestCase):
    # Three colours: entries 1-100, 101-250, 251-400.
    BLOCKS = [1, 101, 251]

    def test_start(self):
        t = colour_timing(self.BLOCKS, 400, 0, 600)  # 10 stitches/s
        self.assertEqual([c["stitches_left"] for c in t["colours"]], [100, 150, 150])
        self.assertEqual(t["current"], 1)
        self.assertEqual(t["change_seconds"], 10)
        self.assertEqual(t["next"], 2)
        self.assertEqual(t["finish_seconds"], 40)

    def test_mid_second_colour(self):
        t = colour_timing(self.BLOCKS, 400, 180, 600)
        self.assertEqual([c["stitches_left"] for c in t["colours"]], [0, 70, 150])
        self.assertEqual((t["current"], t["change_stitches_left"], t["next"]), (2, 70, 3))

    def test_last_colour_and_finished(self):
        t = colour_timing(self.BLOCKS, 400, 300, 600)
        self.assertEqual(t["current"], 3)
        self.assertIsNone(t["change_seconds"])
        self.assertEqual(t["finish_seconds"], 10)
        done = colour_timing(self.BLOCKS, 400, 400, 600)
        self.assertIsNone(done["current"])
        self.assertEqual(done["finish_seconds"], 0)

    def test_at_a_colour_boundary(self):
        # The pointer sits on the last stitch of colour 1: colour 2 is up next.
        t = colour_timing(self.BLOCKS, 400, 100, 600)
        self.assertEqual(t["colours"][0]["stitches_left"], 0)
        self.assertEqual(t["current"], 2)


if __name__ == "__main__":
    unittest.main()
