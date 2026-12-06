"""pedalctl - configure the Elgato Stream Deck Pedal (0fd9:0086) on Linux.

Settings are kept in a config file and applied on every plug-in. The pedal
remembers them itself, except that it resets the left pedal's sensitivity on that
pedal's first press after power-up; pedalctl then applies it again. Run `pedalctl setup` once to install the udev
rule and systemd user service that do this.

Examples:
  pedalctl setup                    one-time: auto-apply on plug-in (uses sudo)
  pedalctl                          show connected pedals and saved settings
  pedalctl set --color ff8800       set LED color (saved and applied)
  pedalctl set --led off            LED off (the color is kept for 'on')
  pedalctl set --sensitivity 20     all pedals: 0 = light touch .. 100 = full press
  pedalctl set --left 0 --middle 30 --right 60
                                    per-pedal actuation point
  pedalctl apply                    re-apply the saved settings
  pedalctl watch                    show pedal presses (to test sensitivity)
"""
import argparse
import fcntl
import glob
import os
import shlex
import shutil
import subprocess
import sys
import time
import tomllib

VID, PID = 0x0FD9, 0x0086
OUT_REPORT_LEN = 1024
FEATURE_LEN = 32

PEDALS = ("left", "middle", "right")
# Index byte of the sensitivity command. Note: right-to-left. 0x03 = all.
# Values >= 0x04 behave unpredictably and must never be sent.
PEDAL_INDEX = {"right": 0x00, "middle": 0x01, "left": 0x02}
ALL_PEDALS = 0x03

DEFAULT_CONFIG = {
    "led": {"on": True, "color": "#0000ff"},
    "sensitivity": {"left": 20, "middle": 20, "right": 20},
}


class PedalError(Exception):
    pass


# --------------------------------------------------------------------------
# Device access (raw hidraw, no dependencies)
# --------------------------------------------------------------------------

def _hidiocgfeature(length):
    # _IOC(_IOC_READ | _IOC_WRITE, 'H', 0x07, length)
    return (3 << 30) | (length << 16) | (ord("H") << 8) | 0x07


def _cstr(data):
    return data.split(b"\0", 1)[0].decode("ascii", "replace")


def find_pedals():
    """Return the /dev/hidraw* paths of all connected Stream Deck Pedals."""
    want = f"HID_ID=0003:{VID:08X}:{PID:08X}"
    found = []
    for sysdir in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(sysdir, "device", "uevent")) as f:
                if want in f.read():
                    found.append("/dev/" + os.path.basename(sysdir))
        except OSError:
            pass
    return found


class Pedal:
    def __init__(self, path):
        self.path = path
        try:
            self.fd = os.open(path, os.O_RDWR)
        except PermissionError:
            raise PedalError(
                f"no permission to open {path}; run 'pedalctl setup' "
                "and replug the pedal"
            ) from None

    def close(self):
        os.close(self.fd)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- low level --
    def _write(self, data):
        os.write(self.fd, bytes(data).ljust(OUT_REPORT_LEN, b"\0"))

    def _feature(self, report_id):
        buf = bytearray(FEATURE_LEN)
        buf[0] = report_id
        n = fcntl.ioctl(self.fd, _hidiocgfeature(FEATURE_LEN), buf, True)
        return bytes(buf[:n])

    # -- info --
    def serial(self):
        return _cstr(self._feature(0x06)[2:])

    def firmware(self):
        return _cstr(self._feature(0x05)[6:])

    # -- LED --
    def set_color(self, r, g, b):
        self._write([0x02, 0x0B, r, g, b])

    # -- sensitivity --
    def get_sensitivity(self):
        """Current actuation point per pedal (0..100), from feature report 0x08."""
        b = self._feature(0x08)
        if len(b) < 22 or b[0] != 0x08:
            raise PedalError(f"unexpected threshold report: {b.hex(' ')}")

        def u16(i):
            return int.from_bytes(b[i:i + 2], "little")

        # u16 slots: P0 = right, P1/P2 = middle (two sensors), P3 = left.
        # Byte 5 is 0 right after power-up. The left pedal's first press sets it,
        # and from then on the left slot is stored inverted.
        if b[5]:
            left = (1550 - u16(12)) / 12
        else:
            left = (u16(12) - 2750) / 12
        return {
            "left": round(left),
            "middle": round((u16(8) - 2750) / 12),
            "right": round((u16(6) - 2750) / 12),
        }

    def left_pressed_since_power_up(self):
        """True once the left pedal has been pressed since power-up.

        On the left pedal's first press after power-up, the pedal resets its
        actuation point to a fixed default (~21), discarding what was set before.
        The flag is byte 5 of feature report 0x08."""
        return bool(self._feature(0x08)[5])

    def wait_for_first_left_press(self):
        """Block until left_pressed_since_power_up() becomes true.

        Returns False if the pedal is disconnected first."""
        try:
            fd = os.open(self.path, os.O_RDONLY)
        except OSError:
            return False
        try:
            while not self.left_pressed_since_power_up():
                os.read(fd, 64)  # blocks until a pedal changes state
        except OSError:
            return False
        finally:
            os.close(fd)
        return True

    def set_sensitivities(self, values, force=False, retries=3, timeout=1.0):
        """Set the actuation point (0..100) of the given pedals,
        e.g. {"left": 0, "middle": 50, "right": 100} or {"left": 20}.

        Pedals that already read the wanted value are skipped (unless force), since
        the pedal remembers most settings and each write takes ~0.3 s: the pedal
        only accepts full 1024-byte reports, and it saves the value as it goes.
        The pedal doesn't acknowledge writes, so afterwards the readback (feature
        report 0x08) is checked. Pedals that didn't take their value are written
        again; if that keeps failing, raise an error instead of reporting success."""
        for pedal, value in values.items():
            if pedal not in PEDAL_INDEX:
                raise ValueError(f"unknown pedal {pedal!r}")
            if not 0 <= value <= 100:
                raise ValueError("sensitivity must be 0..100")

        current = self.get_sensitivity()
        pending = {p: v for p, v in values.items() if force or current[p] != v}
        for _ in range(retries):
            if not pending:
                return
            if len(pending) == len(PEDALS) and len(set(pending.values())) == 1:
                writes = [(ALL_PEDALS, next(iter(pending.values())))]
            else:
                writes = [(PEDAL_INDEX[p], v) for p, v in pending.items()]
            # Each write blocks until the pedal has processed it, so they need
            # no delay in between.
            for index, value in writes:
                self._write([0x02, 0x0A, index, value])

            deadline = time.monotonic() + timeout
            while pending and time.monotonic() < deadline:
                current = self.get_sensitivity()
                pending = {p: v for p, v in pending.items() if current[p] != v}
                if pending:
                    time.sleep(0.02)
        if pending:
            raise PedalError(
                "sensitivity did not take effect for "
                + ", ".join(f"{p} (wanted {v}, reads {current[p]})" for p, v in pending.items())
            )

    # -- whole config --
    def apply(self, config):
        # LED first, so it changes right away; sensitivity writes take ~0.3 s each.
        led = config["led"]
        self.set_color(*(parse_color(led["color"]) if led["on"] else (0, 0, 0)))
        self.set_sensitivities(config["sensitivity"])


# --------------------------------------------------------------------------
# Config file
# --------------------------------------------------------------------------

def config_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "pedalctl", "config.toml")


def parse_color(text):
    h = text.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) != 6:
        raise ValueError(f"invalid color {text!r}, expected RRGGBB")
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise ValueError(f"invalid color {text!r}, expected RRGGBB") from None


def load_config(path=None):
    path = path or config_path()
    cfg = {k: dict(v) for k, v in DEFAULT_CONFIG.items()}
    if os.path.exists(path):
        with open(path, "rb") as f:
            data = tomllib.load(f)
        for section in cfg:
            cfg[section].update(data.get(section, {}))
    # validate
    parse_color(cfg["led"]["color"])
    if not isinstance(cfg["led"]["on"], bool):
        raise ValueError("led.on must be true or false")
    for p in PEDALS:
        v = cfg["sensitivity"][p]
        if not isinstance(v, int) or not 0 <= v <= 100:
            raise ValueError(f"sensitivity.{p} must be an integer 0..100")
    return cfg


def save_config(cfg, path=None):
    path = path or config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    r, g, b = parse_color(cfg["led"]["color"])
    s = cfg["sensitivity"]
    text = (
        "# Elgato Stream Deck Pedal settings (pedalctl).\n"
        "# Applied whenever the pedal is plugged in.\n"
        "\n"
        "[led]\n"
        f"on = {'true' if cfg['led']['on'] else 'false'}\n"
        f'color = "#{r:02x}{g:02x}{b:02x}"\n'
        "\n"
        "[sensitivity]\n"
        "# Actuation point: 0 = light touch triggers .. 100 = must press to the bottom\n"
        f"left = {s['left']}\n"
        f"middle = {s['middle']}\n"
        f"right = {s['right']}\n"
    )
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(text)
    os.replace(tmp, path)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def apply_to_all(cfg, if_present=False, quiet=False, wait_left=False):
    paths = find_pedals()
    if not paths:
        if if_present:
            return 0
        raise PedalError("no Stream Deck Pedal found (is it attached to a VM?)")
    for path in paths:
        with Pedal(path) as pedal:
            pedal.apply(cfg)
            if not quiet:
                print(f"{path} ({pedal.serial()}): applied")
    if wait_left:
        for path in paths:
            with Pedal(path) as pedal:
                if pedal.left_pressed_since_power_up():
                    continue
                if not quiet:
                    print(f"{path}: waiting for the first left press to re-apply "
                          "the left sensitivity", flush=True)
                if not pedal.wait_for_first_left_press():
                    continue  # unplugged; the next plug-in starts over
                # Reload, in case the settings changed while we waited.
                left = load_config()["sensitivity"]["left"]
                # force: the post-press default reads as ~21 but isn't a real 21.
                pedal.set_sensitivities({"left": left}, force=True)
                if not quiet:
                    print(f"{path}: left sensitivity re-applied ({left})")
    return 0


def cmd_status(args):
    cfg = load_config()
    led = cfg["led"]
    s = cfg["sensitivity"]
    print(f"Config: {config_path()}"
          + ("" if os.path.exists(config_path()) else " (not created yet, defaults)"))
    print(f"  LED: {'on' if led['on'] else 'off'}, color {led['color']}")
    print(f"  Sensitivity: left {s['left']}, middle {s['middle']}, right {s['right']}")
    paths = find_pedals()
    if not paths:
        print("No Stream Deck Pedal connected.")
        return 1
    for path in paths:
        with Pedal(path) as pedal:
            cur = pedal.get_sensitivity()
            print(f"Pedal {path}: serial {pedal.serial()}, firmware {pedal.firmware()}")
            print(f"  Sensitivity now: left {cur['left']}, middle {cur['middle']}, "
                  f"right {cur['right']}  (LED color cannot be read back)")
            if not pedal.left_pressed_since_power_up():
                print("  Left pedal not pressed yet since plug-in: its first press "
                      "resets its sensitivity (re-applied by the plug-in service)")
    return 0


def cmd_set(args):
    cfg = load_config()
    if args.color is not None:
        r, g, b = parse_color(args.color)
        cfg["led"]["color"] = f"#{r:02x}{g:02x}{b:02x}"
        if args.led is None:
            cfg["led"]["on"] = True
    if args.led is not None:
        cfg["led"]["on"] = args.led == "on"
    if args.sensitivity is not None:
        for p in PEDALS:
            cfg["sensitivity"][p] = args.sensitivity
    for p in PEDALS:
        v = getattr(args, p)
        if v is not None:
            cfg["sensitivity"][p] = v
    if not args.no_save:
        save_config(cfg)
    return apply_to_all(cfg, if_present=not args.no_save)


def cmd_apply(args):
    return apply_to_all(load_config(), if_present=args.if_present, quiet=args.quiet,
                        wait_left=args.wait_left)


def cmd_watch(args):
    paths = find_pedals()
    if not paths:
        raise PedalError("no Stream Deck Pedal found")
    fd = os.open(paths[0], os.O_RDONLY)
    print(f"Watching {paths[0]} - press the pedals, Ctrl-C to stop.")
    prev = None
    try:
        while True:
            report = os.read(fd, 64)
            if len(report) < 7 or report[0] != 0x01:
                continue
            state = report[4:7]
            if state != prev:
                down = [p for p, s in zip(PEDALS, state, strict=True) if s]
                print(time.strftime("%H:%M:%S"), "down:", ", ".join(down) or "-", flush=True)
                prev = state
    except KeyboardInterrupt:
        print()
    finally:
        os.close(fd)
    return 0


UDEV_RULE_PATH = "/etc/udev/rules.d/70-pedalctl.rules"
UDEV_RULE = """\
# Elgato Stream Deck Pedal (0fd9:0086) - installed by `pedalctl setup`
# - uaccess: give the logged-in user access to its hidraw node
# - SYSTEMD_USER_WANTS: run `pedalctl apply` in the user's session on every plug-in,
#   and to re-apply the left sensitivity after the left pedal's first press.
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0fd9", ATTRS{idProduct}=="0086", \\
  TAG+="uaccess", TAG+="systemd", ENV{SYSTEMD_USER_WANTS}+="pedalctl.service"
"""
SERVICE_NAME = "pedalctl.service"
SERVICE = """\
[Unit]
Description=Apply Elgato Stream Deck Pedal settings (pedalctl)

[Service]
# Not oneshot: after applying, it may wait (idle) for the left pedal's first press.
Type=exec
ExecStart={exec_start} apply --if-present --wait-left
SyslogIdentifier=pedalctl

[Install]
WantedBy=default.target
"""


def service_path():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "systemd", "user", SERVICE_NAME)


def run(cmd, check=True):
    print("+", shlex.join(cmd))
    return subprocess.run(cmd, check=check)


def cmd_setup(args):
    if os.geteuid() == 0:
        raise PedalError("run 'pedalctl setup' as your normal user (it calls sudo itself)")
    if not shutil.which("systemctl"):
        raise PedalError("systemd is required for automatic setup on plug-in")
    unit = service_path()
    if args.uninstall:
        run(["systemctl", "--user", "disable", SERVICE_NAME], check=False)
        if os.path.exists(unit):
            os.remove(unit)
            print(f"removed {unit}")
        run(["systemctl", "--user", "daemon-reload"])
        run(["sudo", "rm", "-f", UDEV_RULE_PATH])
        run(["sudo", "udevadm", "control", "--reload"])
        print("Uninstalled. Your config file was kept:", config_path())
        return 0

    # Run this very interpreter + module, so it works for pipx/venv installs
    # regardless of PATH.
    exec_start = f"{shlex.quote(sys.executable)} -m pedalctl"
    os.makedirs(os.path.dirname(unit), exist_ok=True)
    with open(unit, "w") as f:
        f.write(SERVICE.format(exec_start=exec_start))
    print(f"wrote {unit}")
    run(["systemctl", "--user", "daemon-reload"])
    run(["systemctl", "--user", "enable", SERVICE_NAME])  # also apply at login

    print("+ sudo tee", UDEV_RULE_PATH)
    subprocess.run(["sudo", "tee", UDEV_RULE_PATH], input=UDEV_RULE.encode(),
                   stdout=subprocess.DEVNULL, check=True)
    print(f"wrote {UDEV_RULE_PATH}")
    run(["sudo", "udevadm", "control", "--reload"])
    # Re-run the rules so an already-connected pedal is picked up now.
    run(["sudo", "udevadm", "trigger", "--action=add", "--subsystem-match=hidraw"])
    if not os.path.exists(config_path()):
        save_config(load_config())
        print(f"created {config_path()} with defaults")
    print("Done. The saved settings are applied whenever the pedal is plugged in.")
    return 0


def percent(text):
    v = int(text)
    if not 0 <= v <= 100:
        raise argparse.ArgumentTypeError("must be 0..100")
    return v


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="pedalctl", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("status", help="show pedals and settings (default)")

    p_set = sub.add_parser("set", help="change settings, save them and apply")
    p_set.add_argument("--color", metavar="RRGGBB", help="LED color (also turns LED on)")
    p_set.add_argument("--led", choices=["on", "off"], help="turn the LED on or off")
    p_set.add_argument("--sensitivity", type=percent, metavar="0-100",
                       help="actuation point for all pedals (0 = light touch)")
    for p in PEDALS:
        p_set.add_argument(f"--{p}", type=percent, metavar="0-100",
                           help=f"actuation point for the {p} pedal")
    p_set.add_argument("--no-save", action="store_true",
                       help="apply without saving to the config file")

    p_apply = sub.add_parser("apply", help="apply the saved settings")
    p_apply.add_argument("--if-present", action="store_true",
                         help="exit successfully if no pedal is connected")
    p_apply.add_argument("-q", "--quiet", action="store_true")
    p_apply.add_argument("--wait-left", action="store_true",
                         help="if the left pedal hasn't been pressed since plug-in, wait "
                              "for its first press (which resets it) and re-apply it")

    sub.add_parser("watch", help="print pedal presses")

    p_setup = sub.add_parser(
        "setup", help="install udev rule + systemd user service (auto-apply on plug-in)")
    p_setup.add_argument("--uninstall", action="store_true", help="remove them again")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "set":
            if all(getattr(args, a) is None for a in ("color", "led", "sensitivity", *PEDALS)):
                p_set.error("nothing to set")
            return cmd_set(args)
        if args.cmd == "apply":
            return cmd_apply(args)
        if args.cmd == "watch":
            return cmd_watch(args)
        if args.cmd == "setup":
            return cmd_setup(args)
        return cmd_status(args)
    except subprocess.CalledProcessError as e:
        print(f"pedalctl: command failed: {shlex.join(e.cmd)}", file=sys.stderr)
        return 1
    except (PedalError, ValueError, OSError, tomllib.TOMLDecodeError) as e:
        print(f"pedalctl: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
