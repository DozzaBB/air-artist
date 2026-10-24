# Elna Air Artist / Janome "dot" Wi-Fi protocol

Reverse engineered from `dot-Customizer` 1.10.101 (Android, `libCustomizer_arm64-v8a.so`,
classes `JanomeDiscovery`, `CandidateAdapter`, `JDotConnection`, `JanomeDatagram`, enum
names and values from the `Dot` Qt meta-object), then checked against a PCAPdroid capture
of the app talking to a real Air Artist (firmware 200.1, client mode on a home network).
Confirmed by that capture: header layout, magic strings, status over TCP and UDP, design
download (14/15), clear (16), upload (12/13), start coordinate (47), status bytes 2–4 and
6–23, the CRC algorithm, and the app's JEF header. Discovery and the motion, hoop, trace,
buzzer, statistics and Wi-Fi commands come from the decompiled code only.

## Transport

* The machine runs its own access point `JANOME-XX-XX-XX` (password `12345678`) and
  answers at the fixed address **192.168.16.254** in that mode. It can also be switched
  to join another Wi-Fi network ("client mode").
* Everything uses **port 50521** (`0xC559`), both UDP and TCP.
* Discovery and the 400 ms status poll use **UDP**. Every other command, plus the first
  status read after connecting, goes over a **TCP** connection to `machine:50521`.
* The app throttles itself to roughly 11,520 bytes/s (it estimates transfer time as
  `(1000 * bytes + 20000) / 11520 + 2` ms), which suggests a 115200-baud UART
  behind the Wi-Fi module. Large uploads are slow.

## Packet header (20 bytes, little-endian)

| offset | size | field |
|-------:|-----:|-------|
| 0  | 8 | magic: `janome:\0` from the app, `JANOME:\0` from the machine |
| 8  | 2 | command (`Dot::Command`) |
| 10 | 2 | `arg16` — request parameter / reply result code |
| 12 | 4 | `arg32` — request parameter / reply value |
| 16 | 4 | requests: total length of the reply expected; replies: usually 0 |

Payload, if any, follows the header. TCP replies are framed purely by the expected
length the client put in offset 16 of the request — the client reads exactly that many
bytes. Status replies carry `arg32 = 28` (the payload length). UDP replies go back to the
request's source port.

## Commands

| # | name | request | reply (len) | success |
|--:|------|---------|-------------|---------|
| 1  | `WLE_MUST_REPLY` (discovery, UDP broadcast) | len=44 | 44: `arg32`=model, payload 24 B = name(16, NUL-terminated) + MAC(6) + 2 B | — |
| 2  | `WLE_MACHINE_STATUS` (UDP poll or TCP) | len=48 | 48: 28-byte status payload | — |
| 5  | `WLE_WIRELESS_SETUP` | to AP: `arg16=1`; to client: `arg16=0,arg32=128` | 20 | `arg16!=0` (client: also offset16==148) |
| 6  | `WLE_SEND_SETUP_DATA` | `arg32`=encryption, payload 128 B: SSID[64] + password[64] (UTF-8) | 20 | `arg16!=0`, then machine drops the link |
| 8  | `WLE_GET_POWER_AND_DRIVE_TIME` | len=28 | 28: u32 power-on minutes, u32 drive minutes | `arg16==1` |
| 12 | `WLE_NOTIFY_JEF_LENGTH` | `arg32`=JEF length | 20 | `arg16!=0` |
| 13 | `WLE_SEND_JEF_DATA` | `arg32`=JEF length, payload = JEF (padded to 4 bytes with 0) | 20 | `arg16!=0` |
| 14 | `WLE_NOTIFY_RECV_JEF` | — | 20: `arg32`=JEF length on machine | `arg16!=0` |
| 15 | `WLE_RECV_JEF_DATA` | `arg32`=length, len=length+20 | length+20: JEF bytes | CRC matches status |
| 16 | `WLE_CLEAR_DATA_BUFFER` | — | 20 | `arg16!=0` |
| 17 | `WLE_CLEAR_STITCH_POINTER` (rewind) | — | 20 | `arg16!=0` |
| 18 | `WLE_PAUSE_EMBROIDERING` | — | 20 | always |
| 40 | `WLE_NOTIFY_AREA_CHECK` | `arg32`=point count | 20 | `arg16!=0` |
| 41 | `WLE_SEND_AREA_DATA` | `arg32`=count, payload 48 B = 12 × (int16 dx, int16 dy) | 20 | `arg16!=0` |
| 42 | `WLE_SELECT_CHECK_MODE` | `arg16`=bool | 20 | `arg16==1` (2 = no data) |
| 44 | `WLE_SEND_COORDINATES` (old firmware) | `arg16`=1 stitch / 0 coords, `arg32`=stitch or `x&0xFFFF | y<<16` | 20 | `arg16==1` |
| 46 | `WLE_RETRACT_EMBROIDERY_HOOP` | `arg16`=1 retract / 0 return | 20 | `arg16!=0` |
| 47 | `WLE_GET_START_COORDINATE` | — | 20: `arg32` = int16 x, int16 y | `arg16!=0` |
| 51 | `WLE_SET_BUZZER_VOLUME` | `arg32`=volume (app: 0 off, 3 on) | 20 | `arg16!=0` |
| 54 | `WLE_SEND_COORDINATES_REMOTE` | same as 44 | 20 | `arg16==1` |
| 55 | `WLE_MOVE_DESTINATION_REMOTE` (execute queued move) | `arg16`=same stitch/coords flag | 20 | `arg16==1` |

Models 52102 and 52103 (`model >> 1 == 26051`) with firmware byte ≥ 200 use 54+55
(queue, then execute: the hoop moves immediately). Older firmware uses 44 and the user
presses the machine's **trace** button to make the move happen. Coordinates are in 0.1 mm
and clamped by the app to ±510 (±51 mm).

There is no "start sewing" command: after a design is loaded the user presses the
machine's start/stop button.

## Status payload (28 bytes, at offset 20 of the 48-byte reply)

| offset | size | meaning |
|-------:|-----:|---------|
| 0  | 2 | `01 00` on the captured machine, unused by the app |
| 2  | 1 | firmware major (shown as `%d.%d` with byte 3; 200 on the captured machine) |
| 3  | 1 | firmware minor |
| 4  | 1 | hoop code of the attached hoop (44); the app writes it into the JEF header |
| 6  | 2 | CRC-16/XMODEM of the JEF currently on the machine |
| 8  | 4 | length in bytes of the JEF on the machine, 0 when empty |
| 12 | 4 | current stitch pointer |
| 16 | 2 | current colour (1-based) |
| 18 | 2 | int16 x position (0.1 mm) |
| 20 | 2 | int16 y position (0.1 mm) |
| 22 | 1 | state (`Dot::Status`, below) |
| 23 | 1 | sensor flags (`Dot::Sensors`, below) |

Bytes 5 and 24–27 were zero in the capture.

App-side adjustments: state 0 with a non-zero design size is shown as *paused*; firmware
byte ≤ 101 does not report the needle sensor (the app forces `NeedleIsUp`); sensor bit 2
with firmware ≥ 100 means a queued movement (shown as state 97).

States: 0 no data, 1 running, 2 reserved, 3 colour change, 4 paused, 5 completed,
6 thread break, 7 upper shaft lock, 8 area confirm, 9 jogging, 10 frame move,
11 bobbin winding, 12 jump, 13 hoop retracted, 14 fatal error, 15 XY init incomplete,
16 cannot wind bobbin, 97 movement queued, 98 query restore, 99 no connection.

Sensors: 1 free motion, 2 motion data queued, 8 hoop retracted, 16 thread, 32 spool,
64 foot, 128 needle up.

Wi-Fi encryption (`arg32` of command 6): 0 none, 1 WEP open, 2 WEP, 3 WPA-TKIP, 4 WPA-AES,
5 WPA2-TKIP, 6 WPA2-AES, 7 WPA/WPA2-TKIP, 8 WPA/WPA2-AES (the app always sends 8).

## Designs

Designs travel as plain Janome **JEF** files. The app's JEF (from the capture): flags
`0x0a`, hoop code 44, extents measured from the origin, hoop-edge distances (-1 where the
design does not fit strictly inside), thread type `0x11`, an optional `0xFEEDF00D` block
of RGB colours, then stitch records starting with a zero jump `80 02 00 00`. The machine's
stitch pointer indexes stitch records only: `0x80 xx dx dy` command records fold into the
next stitch, and index 0 is the origin. The app refuses designs over 25,000 stitches.

Sending a design, as the app does it: `16` clear (only allowed at stitch 0), status, `12`
with the length, then `13` with the data. Afterwards the status CRC equals the
CRC-16/XMODEM of the bytes sent, which is how acceptance can be confirmed.
