# streamdeck-pedalctl

Configure the **Elgato Stream Deck Pedal** on Linux. The official app only runs on
Windows and macOS.

- LED on/off and color
- Sensitivity (actuation point) for **each pedal separately**, which the official app
  can't do. 0 = a light touch triggers it, 100 = it must be pressed to the bottom.
- Settings are reapplied automatically whenever the pedal is plugged in. The pedal
  remembers its LED color and middle/right sensitivity, but resets the left pedal's
  sensitivity on that pedal's first press after power-up. pedalctl handles that.

It's a small Python tool with **no dependencies**. It talks to the pedal through
`/dev/hidraw*`, so no kernel driver is needed. The pedal keeps working as a normal
input device, so you can still bind its pedals to keys with a tool like
[Input Remapper](https://github.com/sezanzeb/input-remapper).

Tested with model 20GBF9901 (USB `0fd9:0086`), firmware 2.0.4.2.

## Install

Requires Python 3.11+ and systemd.

```sh
uv tool install git+https://github.com/ttk/streamdeck-pedalctl
# or: pipx install git+https://github.com/ttk/streamdeck-pedalctl

pedalctl setup
```

`pedalctl setup` is a one-time step. It uses `sudo` to install a udev rule
(`/etc/udev/rules.d/70-pedalctl.rules`) that:

- gives the logged-in user access to the pedal, and
- starts the systemd user service `pedalctl.service` on every plug-in, to apply your
  settings

The service is also enabled at login. `pedalctl setup --uninstall` removes both.

## Usage

```sh
pedalctl                                     # status: pedals, firmware, current sensitivity
pedalctl set --color 0000ff                  # LED color (also turns the LED on)
pedalctl set --led off                       # LED off (the color is kept)
pedalctl set --sensitivity 20                # all pedals
pedalctl set --left 0 --middle 30 --right 60 # per pedal
pedalctl set --right 10 --no-save            # try a value without saving it
pedalctl apply                               # reapply the saved settings
pedalctl watch                               # show pedal presses, to test sensitivity
```

Settings are stored in `~/.config/pedalctl/config.toml`:

```toml
[led]
on = true
color = "#0000ff"

[sensitivity]
# Actuation point: 0 = light touch triggers .. 100 = must press to the bottom
left = 20
middle = 20
right = 20
```

You can edit the file by hand and then run `pedalctl apply`. `pedalctl set` rewrites the file, so
comments you add are lost.

## How it works

The USB protocol was reverse engineered by capturing the official app's traffic and
then testing each command on the pedal by hand. See [PROTOCOL.md](PROTOCOL.md) for
the details, including:

- the per-pedal index (it's ordered right to left)
- the sensitivity readback
- the calibration flag that changes after the first press

## Development

```sh
git clone https://github.com/ttk/streamdeck-pedalctl
cd streamdeck-pedalctl
uv tool install --editable .     # `pedalctl` now runs your working copy
pedalctl setup
```

## License

MIT. Not affiliated with or endorsed by Elgato or Corsair.
