"""Web UI and JSON API for controlling an Elna Air Artist from a computer."""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import queue
import re
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .designs import Design, DesignError, design_from_machine, load_design, rotate_design, with_hoop_code
from .guidance import guidance
from .machine import MachineClient, MachineError, discover, probe_host
from .progress import SEWING, RateMeter, colour_timing
from .protocol import PORT, State, Status, crc16_xmodem

log = logging.getLogger("airartist")
STATIC = Path(__file__).parent / "static"
SAMPLES = Path(__file__).parent / "samples"
DEFAULT_DESIGN = SAMPLES / "Design from capture.jef"  # the design in the PCAPdroid capture
MAX_UPLOAD = 20 * 1024 * 1024


def data_dir() -> Path:
    path = Path(os.environ.get("AIRARTIST_HOME", Path.home() / ".airartist"))
    (path / "history").mkdir(parents=True, exist_ok=True)
    return path


class Events:
    """Fan-out of server-sent events to every open browser tab."""

    def __init__(self) -> None:
        self._subs: list[queue.Queue] = []
        self._lock = threading.Lock()

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    def publish(self, event: str, data: dict) -> None:
        msg = f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()
        with self._lock:
            for q in list(self._subs):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    self._subs.remove(q)


class App:
    def __init__(self, machine_port: int = PORT, auto: bool = True,
                 initial_host: str | None = None):
        self.machine_port = machine_port
        self.events = Events()
        self.lock = threading.RLock()
        self.client: MachineClient | None = None
        self.discovered: list[dict] = []
        self.design: Design | None = None
        self.design_source: Design | None = None
        self.design_turns = 0
        self.machine_design: Design | None = None
        self.upload: dict | None = None
        self.rate = RateMeter()
        self.want_connected_to: str | None = None
        self.connecting = False
        self.last_error: str | None = None
        self.home = data_dir()
        self.config = self._load_config()
        self._fetching_crc: int | None = None
        self.design = self._default_design()
        self.design_source = self.design
        if initial_host:
            self.config["last_host"] = initial_host
        if auto:
            threading.Thread(target=self._auto_connect, name="auto-connect", daemon=True).start()
            threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()

    @staticmethod
    def _default_design() -> Design | None:
        try:
            return load_design(DEFAULT_DESIGN.name, DEFAULT_DESIGN.read_bytes())
        except (OSError, DesignError) as exc:
            log.warning("could not open the default design: %s", exc)
            return None

    # ---- config / history

    def _load_config(self) -> dict:
        try:
            return json.loads((self.home / "config.json").read_text())
        except (OSError, ValueError):
            return {}

    def _save_config(self) -> None:
        try:
            (self.home / "config.json").write_text(json.dumps(self.config, indent=2))
        except OSError as exc:
            log.warning("could not save config: %s", exc)

    def history(self) -> list[dict]:
        items = []
        for meta in sorted((self.home / "history").glob("*.json"), reverse=True):
            try:
                info = json.loads(meta.read_text())
            except (OSError, ValueError):
                continue
            info["id"] = meta.stem
            items.append(info)
        return items[:100]

    def _remember(self, design: Design, data: bytes) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(design.name).stem)[:60] or "design"
        ident = f"{stamp}-{safe}"
        hist = self.home / "history"
        try:
            (hist / f"{ident}.jef").write_bytes(data)
            (hist / f"{ident}.json").write_text(json.dumps({
                "name": design.name, "sent_at": time.strftime("%Y-%m-%d %H:%M"),
                "stitches": design.parsed.stitch_count, "colors": len(design.parsed.block_starts),
                "width_mm": design.to_json(points=False)["width_mm"],
                "height_mm": design.to_json(points=False)["height_mm"],
            }))
        except OSError as exc:
            log.warning("could not save history: %s", exc)

    def load_history(self, ident: str) -> Design:
        if not re.fullmatch(r"[A-Za-z0-9._-]+", ident):
            raise DesignError("Unknown design.")
        path = self.home / "history" / f"{ident}.jef"
        try:
            data = path.read_bytes()
            name = json.loads(path.with_suffix(".json").read_text()).get("name", path.name)
        except (OSError, ValueError) as exc:
            raise DesignError("That design is no longer in the history.") from exc
        design = load_design(Path(name).stem + ".jef", data)
        design.name = name
        self.design = design
        self.design_source = design
        self.design_turns = 0
        return design

    # ---- events from the machine client

    def _on_machine_event(self, event: str, data: dict) -> None:
        if event == "status":
            self._on_status()
        elif event == "connection":
            self.publish_state()
        elif event == "busy":
            self.publish_state()
        elif event == "log":
            self.events.publish("log", {"time": time.strftime("%H:%M:%S"), **data})

    def _on_status(self) -> None:
        client = self.client
        if client is None or client.status is None:
            return
        status = client.status
        md = self.machine_design
        if status.has_design and (md is None or md.crc != status.design_crc):
            self._match_machine_design(status)
        elif not status.has_design:
            self.machine_design = None
        self.rate.update(status)
        self.events.publish("status", self.status_json())

    def _match_machine_design(self, status: Status) -> None:
        """Find out which design is on the machine: the one we sent, or download it."""
        client = self.client
        if client and client.last_upload_data and client.last_upload_crc == status.design_crc:
            self.machine_design = design_from_machine(client.last_upload_data)
            if self.design:
                self.machine_design.name = self.design.name
            self.events.publish("machine_design", {"crc": status.design_crc})
            return
        if self._fetching_crc == status.design_crc or (client and client.busy):
            return
        self._fetching_crc = status.design_crc
        threading.Thread(target=self._fetch_machine_design, args=(status.design_crc,),
                         daemon=True).start()

    def _fetch_machine_design(self, crc: int) -> None:
        client = self.client
        try:
            if client is None:
                return
            data = client.download_design()
            self.machine_design = design_from_machine(data)
            self.events.publish("machine_design", {"crc": crc})
            self.events.publish("status", self.status_json())
        except (MachineError, DesignError) as exc:
            self.events.publish("log", {"time": time.strftime("%H:%M:%S"), "level": "warn",
                                        "message": f"Could not read the design on the machine: {exc}"})
        finally:
            self._fetching_crc = None

    # ---- state snapshots

    def status_json(self) -> dict:
        client = self.client
        status = client.status if client and client.connected else None
        md = self.machine_design
        total = md.parsed.stitch_count if md else 0
        colors = md.colors() if md else []
        color_name = ""
        if status and colors and 1 <= status.color <= len(colors):
            color_name = colors[status.color - 1]["name"]
        open_name = self.design.name if self.design and not self.design.errors else ""
        out: dict = {"connected": bool(status), "guidance": guidance(
            status, total, color_name, len(colors), open_name) if status else None}
        if status:
            spm, estimated = self.rate.rate()
            out["status"] = status.to_json()
            progress = {
                "stitch": status.stitch, "total": total,
                "percent": round(100 * min(status.stitch, total) / total, 1) if total else None,
                "stitches_per_minute": round(spm), "rate_estimated": estimated,
                "sewing": status.state in SEWING,
                "color": status.color, "colors": len(colors),
            }
            if md and total:
                timing = colour_timing(md.parsed.block_starts, total, status.stitch, spm)
                progress.update(
                    eta_seconds=timing["finish_seconds"],
                    color_change_seconds=timing["change_seconds"],
                    color_stitches_left=timing["change_stitches_left"],
                    next_color=colors[timing["next"] - 1] if timing["next"] else None,
                    colors_left=timing["colours"],
                )
            out["progress"] = progress
            out["design_on_machine"] = self._local_design_on_machine(status)
        return out

    def _local_design_on_machine(self, status: Status) -> bool:
        """Is the design open in the UI the one loaded on the machine?"""
        if not self.design or not status.has_design:
            return False
        jef = self.design.jef
        if status.hoop:
            jef = with_hoop_code(jef, status.hoop)
        return crc16_xmodem(jef + b"\x00" * (-len(jef) % 4)) == status.design_crc

    def state_json(self) -> dict:
        client = self.client
        return {
            "version": __version__,
            "machine": client.info() if client else None,
            "connecting": self.connecting,
            "last_host": self.config.get("last_host"),
            "last_error": self.last_error,
            "discovered": self.discovered,
            "design": self.design.to_json(points=False) if self.design else None,
            "machine_design": self.machine_design.to_json(points=False) if self.machine_design else None,
            "upload": self.upload,
            **self.status_json(),
        }

    def publish_state(self) -> None:
        self.events.publish("state", self.state_json())

    # ---- connection management

    def do_discover(self) -> list[dict]:
        found = discover(port=self.machine_port)
        if not found and self.config.get("last_host"):
            reply = probe_host(self.config["last_host"], self.machine_port)
            if reply:
                found = [reply]
        self.discovered = [r.to_json() for r in found]
        self.publish_state()
        return self.discovered

    def do_connect(self, host: str, model: int = 0, name: str = "", mac: str = "") -> dict:
        with self.lock:
            if self.client and self.client.connected and self.client.host == host:
                return self.state_json()
            self._disconnect_locked()
            known = next((d for d in self.discovered if d["host"] == host), None)
            if known:
                model, name, mac = known["model"], known["name"], known["mac"]
            self.connecting = True
            self.publish_state()
            client = MachineClient(host, self.machine_port, model, name, mac,
                                   listener=self._on_machine_event)
            try:
                client.connect()
            except (OSError, MachineError) as exc:
                client.close()
                self.last_error = f"Could not connect to {host}: {exc}"
                self.connecting = False
                self.publish_state()
                raise MachineError(self.last_error) from exc
            self.connecting = False
            self.client = client
            self.want_connected_to = host
            self.last_error = None
            self.config["last_host"] = host
            self._save_config()
        self._on_status()
        self.publish_state()
        return self.state_json()

    def _disconnect_locked(self) -> None:
        if self.client:
            self.client.close()
        self.client = None
        self.machine_design = None

    def do_disconnect(self) -> None:
        with self.lock:
            self.want_connected_to = None
            self._disconnect_locked()
        self.publish_state()

    def _auto_connect(self) -> None:
        last = self.config.get("last_host")
        try:
            if last and probe_host(last, self.machine_port):
                self.do_connect(last)
                return
            found = self.do_discover()
            if len(found) == 1:
                self.do_connect(found[0]["host"])
            elif last:
                self.do_connect(last)
        except MachineError as exc:
            log.info("auto-connect: %s", exc)
            self.publish_state()

    def _watchdog(self) -> None:
        """Reconnect after the machine is switched off and on again."""
        while True:
            time.sleep(5)
            host = self.want_connected_to
            client = self.client
            if not host or (client and client.connected) or self.connecting:
                continue
            try:
                self.do_connect(host)
                self.events.publish("log", {"time": time.strftime("%H:%M:%S"), "level": "info",
                                            "message": "Reconnected to the machine."})
            except MachineError:
                self.publish_state()

    def require_client(self) -> MachineClient:
        client = self.client
        if client is None or not client.connected:
            raise MachineError("Not connected to a machine.")
        return client

    # ---- designs

    def open_design(self, name: str, data: bytes) -> Design:
        self.design = load_design(name, data)
        self.design_source = self.design
        self.design_turns = 0
        self.publish_state()
        return self.design

    def rotate_open_design(self, quarter_turns: int) -> Design:
        if self.design_source is None:
            raise DesignError("Open a design first.")
        if quarter_turns not in (-1, 1):
            raise DesignError("Rotation must be one 90-degree step.")
        self.design_turns = (self.design_turns + quarter_turns) % 4
        self.design = rotate_design(self.design_source, self.design_turns)
        self.publish_state()
        return self.design

    def send_design(self, replace: bool) -> dict:
        client = self.require_client()
        design = self.design
        if design is None:
            raise DesignError("Open a design first.")
        if design.errors:
            raise DesignError(design.errors[0])
        if self.upload and self.upload.get("running"):
            raise MachineError("A design is already being sent.")
        self.upload = {"running": True, "sent": 0, "total": len(design.jef), "name": design.name}
        self.publish_state()

        def progress(sent: int, total: int) -> None:
            self.upload.update(sent=sent, total=total)
            self.events.publish("upload", self.upload)

        def run() -> None:
            try:
                client.upload_design(design.jef, replace=replace, progress=progress)
                sent = client.last_upload_data or design.jef
                self.machine_design = design_from_machine(sent)
                self.machine_design.name = design.name
                self._remember(design, sent)
                self.upload = {"running": False, "ok": True, "name": design.name,
                               "message": "The machine accepted the design. Press Start/Stop on "
                                          "the machine to begin."}
            except (MachineError, DesignError) as exc:
                self.upload = {"running": False, "ok": False, "name": design.name,
                               "message": str(exc),
                               "needs_replace": "Confirm that you want to replace it" in str(exc)}
            self.events.publish("upload", self.upload)
            self.events.publish("machine_design", {})
            self.publish_state()

        threading.Thread(target=run, name="upload", daemon=True).start()
        return self.upload

    # ---- actions

    def action(self, name: str, args: dict) -> dict:
        client = self.require_client()
        result: dict = {"ok": True}
        if name == "pause":
            client.pause()
        elif name == "rewind":
            client.rewind_to_start()
        elif name == "clear":
            client.clear_design()
        elif name == "move_stitch":
            stitch = int(args["stitch"])
            total = self.machine_design.parsed.stitch_count if self.machine_design else None
            if total is not None and stitch > total:
                raise MachineError(f"The design only has {total:,} stitches.")
            client.move_to_stitch(stitch)
        elif name == "back":
            status = client.refresh_status()
            client.move_to_stitch(max(0, status.stitch - int(args.get("stitches", 10))))
        elif name == "move":
            client.move_to(int(args["x"]), int(args["y"]))
        elif name == "jog":
            status = client.refresh_status()
            client.move_to(status.x + int(args.get("dx", 0)), status.y + int(args.get("dy", 0)))
        elif name == "retract":
            retract = args.get("retract")
            client.retract_hoop(None if retract is None else bool(retract))
        elif name in ("trace_rect", "trace_outline"):
            design = self.machine_design
            if design is None:
                raise MachineError("The machine has no design to trace.")
            client.trace_outline(design.outline("rect" if name == "trace_rect" else "octagon"))
        elif name == "buzzer":
            client.set_buzzer(bool(args.get("on")))
            self.config["buzzer"] = bool(args.get("on"))
            self._save_config()
        elif name == "stats":
            power_on, drive = client.time_statistics()
            result.update(power_on_minutes=power_on, drive_minutes=drive)
        elif name == "refresh":
            client.refresh_status()
        elif name == "wifi_ap":
            self.want_connected_to = None
            client.switch_to_access_point()
        elif name == "wifi_client":
            self.want_connected_to = None
            client.switch_to_client(str(args.get("ssid", "")), str(args.get("password", "")))
        else:
            raise MachineError(f"Unknown action {name!r}.")
        self.publish_state()
        return result


# --------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = f"AirArtist/{__version__}"

    def log_message(self, fmt: str, *args) -> None:
        log.debug("%s %s", self.address_string(), fmt % args)

    # ---- helpers

    def _json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message: str, status: int = 400, **extra) -> None:
        self._json({"error": message, **extra}, status)

    def _body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_UPLOAD:
            raise DesignError("That file is too large.")
        return self.rfile.read(length) if length else b""

    def _json_body(self) -> dict:
        raw = self._body()
        try:
            return json.loads(raw) if raw else {}
        except ValueError as exc:
            raise MachineError("Bad request body.") from exc

    def _same_origin(self) -> bool:
        """Refuse cross-site requests so other web pages can't drive the machine."""
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return urlparse(origin).netloc == self.headers.get("Host")

    # ---- routing

    def do_GET(self) -> None:
        url = urlparse(self.path)
        path = url.path
        app = self.app
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(unquote(path[len("/static/"):]))
            if path == "/api/state":
                return self._json(app.state_json())
            if path == "/api/events":
                return self._events()
            if path == "/api/design":
                if not app.design:
                    return self._error("No design open.", 404)
                return self._json(app.design.to_json())
            if path == "/api/machine-design":
                if not app.machine_design:
                    return self._error("No design on the machine.", 404)
                return self._json(app.machine_design.to_json())
            if path == "/api/design.jef":
                design = app.machine_design if parse_qs(url.query).get("source") == ["machine"] else app.design
                if not design:
                    return self._error("No design.", 404)
                name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(design.name).stem) or "design"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{name}.jef"')
                self.send_header("Content-Length", str(len(design.jef)))
                self.end_headers()
                self.wfile.write(design.jef)
                return
            if path == "/api/history":
                return self._json(app.history())
            self._error("Not found.", 404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self) -> None:
        if not self._same_origin():
            return self._error("Cross-origin requests are not allowed.", 403)
        url = urlparse(self.path)
        path = url.path
        app = self.app
        try:
            if path == "/api/discover":
                return self._json({"machines": app.do_discover()})
            if path == "/api/connect":
                body = self._json_body()
                host = str(body.get("host", "")).strip()
                if not re.fullmatch(r"[A-Za-z0-9.\-]+", host):
                    return self._error("Enter the machine's IP address.")
                return self._json(app.do_connect(host))
            if path == "/api/disconnect":
                app.do_disconnect()
                return self._json({"ok": True})
            if path == "/api/design":
                name = unquote(self.headers.get("X-Filename") or parse_qs(url.query).get("name", ["design.jef"])[0])
                design = app.open_design(Path(name).name, self._body())
                return self._json(design.to_json())
            if path == "/api/send":
                body = self._json_body()
                return self._json(app.send_design(bool(body.get("replace"))))
            if path == "/api/design/rotate":
                body = self._json_body()
                design = app.rotate_open_design(int(body.get("quarter_turns", 0)))
                return self._json(design.to_json())
            if path == "/api/history/open":
                design = app.load_history(str(self._json_body().get("id", "")))
                app.publish_state()
                return self._json(design.to_json())
            if path.startswith("/api/action/"):
                return self._json(app.action(path.rsplit("/", 1)[1], self._json_body()))
            self._error("Not found.", 404)
        except (MachineError, DesignError) as exc:
            self._error(str(exc))
        except (KeyError, ValueError, TypeError) as exc:
            self._error(f"Bad request: {exc}")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _static(self, rel: str) -> None:
        target = (STATIC / rel).resolve()
        if STATIC.resolve() not in target.parents or not target.is_file():
            return self._error("Not found.", 404)
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(target.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = self.app.events.subscribe()
        try:
            first = json.dumps(self.app.state_json())
            self.wfile.write(f"event: state\ndata: {first}\n\n".encode())
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = b": keep-alive\n\n"
                self.wfile.write(msg)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.app.events.unsubscribe(q)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Control an Elna Air Artist from your browser.")
    parser.add_argument("--host", default="127.0.0.1",
                        help="address to serve the web UI on (use 0.0.0.0 to reach it from other devices)")
    parser.add_argument("--port", type=int, default=8765, help="web UI port (default 8765)")
    parser.add_argument("--machine", help="machine IP address to connect to (default: discover)")
    parser.add_argument("--machine-port", type=int, default=PORT, help=argparse.SUPPRESS)
    parser.add_argument("--no-auto", action="store_true", help="don't search for or connect to a machine at start")
    parser.add_argument("--open", action="store_true", help="open the web UI in a browser")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    app = App(machine_port=args.machine_port, auto=not args.no_auto, initial_host=args.machine)
    Handler.app = app
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    httpd.daemon_threads = True
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.port}/"
    print(f"Air Artist controller running at {url}  (Ctrl+C to stop)", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if app.client:
            app.client.close()


if __name__ == "__main__":
    main()
