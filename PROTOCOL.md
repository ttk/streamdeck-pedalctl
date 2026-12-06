# Stream Deck Pedal (0fd9:0086) — USB protocol notes

Reverse engineered from the official Windows Stream Deck app. The app ran in a KVM
VM with the pedal passed through, and the USB traffic was captured on the Linux host
with usbmon. Then everything was checked by replaying it from Linux and testing the
pedal by hand. Tested with pedal firmware 2.0.4.2 (model 20GBF9901).

## Transport

Single HID interface, no kernel driver needed — everything goes through hidraw.

| Report | Dir | Size (incl. ID) | Transport | Use |
|---|---|---|---|---|
| `0x01` | IN  | 8    | interrupt EP 0x81 | pedal states |
| `0x02` | OUT | 1024 | interrupt EP 0x02 (`hid_write`) | **settings commands** |
| `0x03`–`0x08`, `0x0c` | feature | 32 | control | `0x05` firmware, `0x06` serial; others unknown |

The app sends settings with an interrupt OUT write of report `0x02`, not a feature
report (SET_REPORT). It writes a 1024-byte buffer, but only the first few bytes
mean anything. The rest is uninitialized memory from the app (heap and stack
pointers that differ from run to run), so we send zeros there.

## Commands (output report 0x02)

### LED color: `02 0b RR GG BB`

| Action | Bytes sent |
|---|---|
| Red    | `02 0b ff 00 00` |
| Green  | `02 0b 00 ff 00` |
| Blue   | `02 0b 00 00 ff` |
| White  | `02 0b ff ff ff` |
| #123456| `02 0b 12 34 56` |
| LED "Off" | `02 0b 00 00 00` |
| LED "Always On" | `02 0b <saved color>` |

There is no separate on/off command: **"Off" is just black**, and "On" resends the
saved color. Bytes 5+ are garbage from the app: sending them as zeros works (tested
from Linux: red, then green, confirmed on the device).

### Sensitivity (actuation point): `02 0a PP VV`

`VV` = 0–100 (one slider notch = 1).
**0 = most sensitive** (a light touch triggers it); **100 = least sensitive** (only
triggers when pressed all the way to the bottom).

`PP` selects the pedal. Note that the order is **reversed**:

| PP | Pedal |
|---|---|
| `00` | **right** |
| `01` | middle |
| `02` | **left** |
| `03` | all (the only value the Windows app sends, since it has one slider) |
| `04`+ | **never send these**: the result depends on firmware state and is not repeatable |

So each pedal can have its own actuation point, which the Windows app does not
offer. Confirmed by physical tests (several rounds of half presses), with
values sent 1 s apart.

| Slider | VV |
|---|---|
| min (far left)  | `0x00` (0) |
| 3 notches from left | `0x03` (3) |
| ~20% (original) | `0x13` (19) |
| max (far right) | `0x64` (100) |
| default after power-up (from readback) | 14 |

### Threshold readback: feature report `0x08`

```
08 04 00 00 00 01  P0 P1 P2 P3  R0 R1 R2 R3   (u16 little-endian each)
```

- Byte 5 = **left-pedal flag**. It is **0 after power-up** and becomes **1 on the
  first press of the left pedal**. Middle and right presses don't change it. It stays 1 until the next
  power loss; a USB re-authorization doesn't reset it.
- `P0` = right, `P1`/`P2` = middle (two sensors), `P3` = left
- Right/middle: `P = 2750 + 12*VV`, release `R = P - 100`
- Left, flag 0: same as the others, `P3 = 2750 + 12*VV`, `R3 = P3 - 100`
- Left, flag 1: inverted, `P3 = 1550 - 12*VV`, `R3 = P3 + 100` (1550 is a constant;
  it was the same across power cycles)
- **When the flag flips, the firmware throws away the left pedal's setting.** It
  resets the left pedal to a fixed `P3 = 1300`, `R3 = 1500` (about 21), whatever was
  configured before. So **the left sensitivity must be sent again after the left
  pedal's first press**. pedalctl's plug-in service waits for that press and re-sends
  it. Writes after the flip are exact.
- So the current sensitivity of each pedal can be read back:
  right `(P0-2750)/12`, middle `(P1-2750)/12`,
  left `(P3-2750)/12` if flag 0, else `(1550-P3)/12`.
  Use this to check that each write took effect.

There is no readback for the LED color.

## Pedal input (report 0x01, 8 bytes)

`01 00 03 00 L M R 00`: byte 2 = key count (3); bytes 4/5/6 = left, middle and
right pedal (1 = down). Input order is left→right, unlike the `PP` index above.
This is the same layout the existing `StreamDeckPedal` class in
python-elgato-streamdeck already reads.

## Feature reports (all safe to read)

| ID | Content |
|---|---|
| `0x03` | all zeros |
| `0x04` | `04 0c <4> "2.0.1.0"` (version string, probably the bootloader) |
| `0x05` | `05 0c <4> "2.0.4.2"`: main firmware (shown by the app), string at offset 6 |
| `0x06` | `06 0c "FLxxxxxxxxxx"`: serial, string at offset 2 (`0x0c` = length 12) |
| `0x07` | `07 0c <4> "2.0.3.0"` (version string, possibly a second firmware image) |
| `0x08` | sensitivity thresholds (see above) |
| `0x0c` | `0c 04 00 00 04 ff 00...`: unknown, did not change with any setting |

## App startup sequence

1. String descriptor reads
2. GET_REPORT feature `0x05` (firmware), `0x06` (serial)
3. Write sensitivity `02 0a 03 13`
4. Write color `02 0b 12 34 56`

The app never reads the current color or sensitivity back. It keeps its own copy
and pushes it to the pedal every time it starts.

## Persistence across power cycles

Tested by changing settings, then unplugging (for 5 s and for 2 min) and replugging
with nothing sent at plug-in:

- **LED color: remembered** (both unplug times).
- **Middle and right sensitivity: remembered** (both unplug times).
- **Left sensitivity: remembered only if the left pedal was not pressed after it was
  set.** If the left pedal was pressed since power-up (its slot is then stored
  inverted), it powers up at a fixed default instead: `P3 = 3000`, `R3 = 2800`
  (about 21; its press/release gap is 200 instead of 100). Tested with 20 and 80:
  set without a later left press → remembered; set (or reset) after the left pedal's
  first press → back to the default.
- **On the left pedal's first press after power-up, the left setting is replaced** by
  the inverted form of that default (`4300 - 3000 = 1300`, `4300 - 2800 = 1500`),
  whatever was written before. Seen with 19, 20 and 80, written to all pedals (`03`)
  or to the left only (`02`).

In normal use the left pedal gets pressed, so in practice the host has to send the
left sensitivity after the left pedal's first press on every plug-in. pedalctl sends everything at plug-in anyway, in case the pedal was
configured elsewhere, for example by the official app on another computer.

## Timing

- **Output reports must be the full 1024 bytes.** Shorter writes (64, 32, 8 bytes)
  are accepted by USB but ignored by the pedal.
- A write **blocks until the pedal has processed it**:
  - LED color: about 0.13 s, which is just moving 1024 bytes over the slow
    interrupt endpoint.
  - Sensitivity: about 0.3 s, probably because the pedal also saves the value
    (middle/right survive power loss).
- Because the pedal processes writes one at a time, back-to-back writes need no
  delay and all take effect. Sending them back to back doesn't speed things up.
- After a sensitivity write returns, the readback (`0x08`) already shows the new
  value. One readback takes about 0.04 s.
- Early confusing results came from the invalid `04` index, not from timing.

So the cheapest way to apply settings is to read `0x08` first and write only the
pedals whose value differs. pedalctl does that, except for the left re-send after
the first press, which is always written.

## Status

- [x] Replay from Linux with zero padding works (color and sensitivity)
- [x] LED color and middle/right sensitivity survive unplugging; left sensitivity doesn't
- [x] 0 = most sensitive, 100 = full press required
- [x] Byte 2 of `0x0a` = pedal index (00 = right, 01 = middle, 02 = left, 03 = all)
- [x] All feature reports can be read safely; `0x08` gives the sensitivity readback
- [x] Left pedal's first press resets its sensitivity; it must be re-sent after that
