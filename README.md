# Air Artist controller

Control an Elna Air Artist (Janome) embroidery machine from your computer's browser
instead of the dot Customizer phone app.

* Finds the machine on your Wi-Fi and connects automatically (remembers it next time,
  reconnects if it's switched off and on).
* Opens JEF, PES, DST, EXP, VP3, XXX, HUS and more, shows a stitch preview in the hoop,
  and sends it. You get a clear "the machine accepted the design" (checked by CRC).
* Tells you what the machine needs: change thread colour N, thread break, hoop retracted,
  arm not calibrated, finished, and so on. Optional browser notification and chime.
* Live progress: percent, current and next colour, time to the next colour change and
  to the finish (from the measured sewing speed, or 400 stitches/min until it has
  measured enough), time left per colour, and the needle position.
* Pause, back up 10 stitches, go to any stitch, rewind, retract/return hoop, move the hoop,
  trace the design area, buzzer on/off, running-time stats, design history, Wi-Fi mode.

Start sewing with the machine's own Start/Stop button: the protocol has no remote start.

## Run it

```bash
cd air-artist-web
uv run airartist --open
```

The UI is at http://localhost:8765. Close the phone app first (the machine talks to one
app at a time). On macOS, allow Terminal to "find devices on your local network" when asked.
If discovery doesn't find it, enter the IP (yours was 192.168.1.151 in the capture).

Try it without the machine:

```bash
uv run airartist-sim --spm 900
```

```bash
uv run airartist --machine 127.0.0.1
```

Press the simulated Start button with `curl localhost:50599/start`.

Tests: `uv run python -m unittest discover -s tests`

## How sure is this?

Discovery, status, design upload/download/clear and the JEF format were checked against
your PCAPdroid capture; the tool's requests match the app byte for byte. Hoop moves, trace,
retract, buzzer, stats and Wi-Fi switching come from the decompiled app and have only been
tested against the simulator. See `PROTOCOL.md`.
