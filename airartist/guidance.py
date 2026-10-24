"""Plain-language "what should I do now" messages for each machine state."""

from __future__ import annotations

from .protocol import State, Status


def guidance(status: Status | None, total_stitches: int = 0, color_name: str = "",
             color_count: int = 0, open_design: str = "") -> dict:
    """Return {level, title, detail, actions}. level is ok, info, action or error."""
    if status is None:
        return _g("info", "Waiting for the machine", "Reading the machine's status…")

    s = status.state
    colour = f"colour {status.color}" + (f" of {color_count}" if color_count > 1 else "")
    if color_name:
        colour += f" ({color_name})"
    of_total = f" of {total_stitches:,}" if total_stitches else ""

    if s == State.NO_DATA:
        return _g("info", "Ready for a design",
                  f"There is no design on the machine. Click \u201cSend to machine\u201d to load "
                  f"{open_design}." if open_design else
                  "There is no design on the machine. Open a design file and send it.")
    if s == State.PAUSED and status.stitch == 0:
        return _g("action", "Design loaded: ready to embroider",
                  f"Hoop the fabric and thread {colour}, then press the Start/Stop button on "
                  "the machine.", ["trace_rect", "retract"])
    if s == State.PAUSED:
        return _g("action", f"Paused at stitch {status.stitch:,}{of_total}",
                  "Press the Start/Stop button on the machine to continue.",
                  ["back", "rewind", "retract"])
    if s in (State.RUNNING, State.JUMP):
        return _g("ok", "Embroidering", f"Sewing {colour}, stitch {status.stitch:,}{of_total}.",
                  ["pause"])
    if s == State.COLOR_CHANGE:
        return _g("action", "Change the thread colour",
                  f"Re-thread the machine with {colour}, then press Start/Stop.")
    if s == State.COMPLETED:
        return _g("ok", "Finished!",
                  "Cut the threads and take the hoop off. Send another design whenever you're "
                  "ready.", ["rewind", "retract"])
    if s == State.THREAD_BREAK:
        return _g("action", "Thread break",
                  "Re-thread the upper thread and check the bobbin, then press Start/Stop. If the "
                  "last stitches did not sew, go back a few stitches first.", ["back"])
    if s == State.HOOP_RETRACTED:
        return _g("action", "The hoop is retracted",
                  "Return the hoop before embroidering.", ["retract"])
    if s == State.XY_INIT_INCOMPLETE:
        return _g("action", "The embroidery arm has not calibrated",
                  "The machine has not found the hoop's home position. Check that the hoop is "
                  "attached and nothing blocks the arm, then switch the machine off and on again "
                  "so it can re-initialise.")
    if s == State.UPPER_SHAFT_LOCK:
        return _g("error", "The needle is jammed",
                  "The upper shaft is locked. Switch the machine off, clear any tangled thread "
                  "under the needle plate, then switch it back on.")
    if s == State.FATAL_ERROR:
        return _g("error", "Machine error", "Switch the machine off and on again.")
    if s == State.CANNOT_WIND_BOBBIN:
        return _g("action", "Cannot wind the bobbin",
                  "Check the bobbin winder and the thread path, then try again.")
    if s == State.BOBBIN_WINDING:
        return _g("info", "Winding the bobbin", "Wait for the bobbin to finish.")
    if s == State.MOVEMENT_QUEUED:
        return _g("action", "Hoop move queued",
                  "Press the trace button on the machine to move the hoop.")
    if s in (State.JOGGING, State.FRAME_MOVE):
        return _g("info", "The hoop is moving", "Keep your hands clear of the hoop.")
    if s == State.AREA_CONFIRM:
        return _g("info", "Tracing the design area", "Watch the needle to check the placement.")
    if s == State.QUERY_RESTORE:
        return _g("info", "Restore pending", "The machine is waiting to restore an earlier design.")
    return _g("info", status.state_label, f"Machine state {status.state}.")


def _g(level: str, title: str, detail: str, actions: list[str] | None = None) -> dict:
    return {"level": level, "title": title, "detail": detail, "actions": actions or []}
