"""The web API driving the simulated machine, the way the browser UI does."""

import io
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

SAMPLE = Path(__file__).parent.parent / "airartist" / "samples" / "Design from capture.jef"


def wait_until(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


class EndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.home = tempfile.TemporaryDirectory()
        os.environ["AIRARTIST_HOME"] = cls.home.name
        from airartist import server
        from airartist.simulator import FakeMachine

        cls.machine = FakeMachine(port=0, host="127.0.0.1", spm=30000).start()
        cls.app = server.App(machine_port=cls.machine.port, auto=False)
        server.Handler.app = cls.app
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.httpd.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        if cls.app.client:
            cls.app.client.close()
        cls.machine.stop()
        cls.home.cleanup()

    def call(self, path, body=None, raw=None, headers=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, headers=headers or {},
                                     method="POST" if data is not None else "GET")
        if body is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=15) as res:
                return res.status, json.loads(res.read() or b"null")
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def state(self):
        return self.call("/api/state")[1]

    def test_full_session(self):
        # The capture's design is open by default.
        st = self.state()
        self.assertEqual(st["design"]["stitches"], 1483)
        self.assertFalse(st["connected"])

        code, st = self.call("/api/connect", {"host": "127.0.0.1"})
        self.assertEqual(code, 200, st)
        self.assertTrue(st["connected"])
        self.assertEqual(st["machine"]["model"], 52103)
        self.assertEqual(st["guidance"]["title"], "Ready for a design")

        # Send it and wait for the machine to confirm.
        code, up = self.call("/api/send", {"replace": False})
        self.assertEqual(code, 200, up)
        done = wait_until(lambda: (s := self.state())["upload"] and not s["upload"]["running"] and s)
        self.assertTrue(done["upload"]["ok"], done["upload"])
        self.assertTrue(done["design_on_machine"])
        self.assertEqual(done["guidance"]["title"], "Design loaded: ready to embroider")
        self.assertEqual(self.app.client.status.design_crc, 0x4067)
        self.assertEqual(len(self.app.history()), 1)

        # Sew a bit, pause, back up, rewind.
        self.machine.press_start()
        wait_until(lambda: self.state()["status"]["stitch"] > 50)
        self.assertEqual(self.call("/api/action/pause", {})[0], 200)
        stitch = wait_until(lambda: (s := self.state())["status"]["state"] == 4 and s)["status"]["stitch"]
        self.assertEqual(self.call("/api/action/back", {"stitches": 10})[0], 200)
        wait_until(lambda: self.state()["status"]["stitch"] == stitch - 10)
        self.assertEqual(self.call("/api/action/rewind", {})[0], 200)
        wait_until(lambda: self.state()["status"]["stitch"] == 0)

        # Hoop controls.
        self.assertEqual(self.call("/api/action/jog", {"dx": 50, "dy": -50})[0], 200)
        wait_until(lambda: (s := self.state()["status"])["x"] == 50 and s["y"] == -50)
        self.assertEqual(self.call("/api/action/retract", {})[0], 200)
        g = wait_until(lambda: (s := self.state())["status"]["state"] == 13 and s)["guidance"]
        self.assertEqual(g["title"], "The hoop is retracted")
        self.assertEqual(self.call("/api/action/retract", {})[0], 200)
        self.assertEqual(self.call("/api/action/trace_rect", {})[0], 200)
        code, stats = self.call("/api/action/stats", {})
        self.assertEqual(code, 200)
        self.assertIn("power_on_minutes", stats)

        # Out-of-range moves are refused with a readable message.
        code, err = self.call("/api/action/move", {"x": 900, "y": 0})
        self.assertEqual(code, 400)
        self.assertIn("outside the hoop", err["error"])

        # Run to completion.
        self.machine.press_start()
        g = wait_until(lambda: (s := self.state())["status"]["state"] == 5 and s, 20)["guidance"]
        self.assertEqual(g["title"], "Finished!")

    def test_open_other_formats_and_reject_garbage(self):
        import pyembroidery

        out = io.BytesIO()
        pyembroidery.write_pes(pyembroidery.read(str(SAMPLE)), out)
        code, design = self.call("/api/design", raw=out.getvalue(), headers={"X-Filename": "flower.pes"})
        self.assertEqual(code, 200, design)
        self.assertTrue(design["converted"])
        self.assertEqual(len(design["points"]) // 2, design["stitches"] + 1)
        code, err = self.call("/api/design", raw=b"junk", headers={"X-Filename": "x.jef"})
        self.assertEqual(code, 400)

    def test_cross_origin_posts_are_refused(self):
        code, err = self.call("/api/disconnect", {}, headers={"Origin": "http://evil.example"})
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main()
