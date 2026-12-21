"""GNOME's local mirror and a single view-only client inside a private network."""

import contextlib
import os
from pathlib import Path
import secrets
import socket
import struct
import subprocess
import sys
import time

import gi

gi.require_version("Secret", "1")
from gi.repository import Secret, Gio, GLib

CFG = Path.home() / ".config/techhub-desktop"
SCHEMA = "org.gnome.RemoteDesktop.RdpCredentials"


def bus(service, path, interface, method, args=None):
    c = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    return c.call_sync(service, path, interface, method, args, None,
                       Gio.DBusCallFlags.NO_AUTO_START, 2200, None).unpack()


def unlocked():
    return not bus("org.gnome.ScreenSaver", "/org/gnome/ScreenSaver",
                   "org.gnome.ScreenSaver", "GetActive")[0]


def size():
    state = bus("org.gnome.Mutter.DisplayConfig", "/org/gnome/Mutter/DisplayConfig",
                "org.gnome.Mutter.DisplayConfig", "GetCurrentState")
    for x, y, scale, trans, primary, ids, props in state[2]:
        if not primary:
            continue
        for panel, modes, meta in state[1]:
            if panel not in ids:
                continue
            for mode in modes:
                if mode[-1].get("is-current"):
                    w, h = mode[1:3]
                    if trans % 2:
                        w, h = h, w
                    if 240 <= w <= 7680 and 240 <= h <= 7680 and w * h <= 16_600_000:
                        return w, h
    raise RuntimeError("primary display unavailable")


@contextlib.contextmanager
def rdplogin():
    # Temporary login in the in-memory session collection only.
    svc = Secret.Service.get_sync(Secret.ServiceFlags.OPEN_SESSION, None)
    coll = Secret.Collection.for_alias_sync(svc, Secret.COLLECTION_SESSION,
                                            Secret.CollectionFlags.NONE, None)
    if not coll or coll.get_locked():
        raise RuntimeError("session lock")
    matches = bus("org.freedesktop.secrets", "/org/freedesktop/secrets",
                  "org.freedesktop.Secret.Service", "SearchItems",
                  GLib.Variant("(a{ss})", ({"xdg:schema": SCHEMA},)))
    if any(matches):
        raise RuntimeError("existing RDP profile")
    if Gio.Settings.new("org.gnome.desktop.remote-desktop.rdp").get_boolean("enable"):
        raise RuntimeError("other desktop sharing active")
    schema = Secret.Schema.new(SCHEMA, Secret.SchemaFlags.NONE,
                               {"credentials": Secret.SchemaAttributeType.STRING})
    pw = secrets.token_urlsafe(36)
    pair = GLib.Variant("a{sv}", {"username": GLib.Variant("s", "techhub-view"),
                                 "password": GLib.Variant("s", pw)})
    value = Secret.Value.new(pair.print_(True), -1, "text/plain")
    item = Secret.Item.create_sync(coll, schema, {}, "TechHub · 临时只读桌面",
                                   value, Secret.ItemCreateFlags.NONE, None)
    try:
        yield pw
    finally:
        item.delete_sync(None)


def spawn(pw):
    w, h = size()
    args = [
        "/usr/bin/bwrap", "--die-with-parent", "--unshare-pid", "--unshare-net",
        "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--chdir", "/tmp", "/usr/bin/python3", "-IBu", str(Path(__file__).resolve()),
        "--viewer", str(w), str(h),
    ]
    child = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, bufsize=0)
    try:
        child.stdin.write((pw + "\n").encode())
        return child
    except Exception:
        finish(child)
        raise


def finish(p):
    p.stdin.close()
    try:
        p.wait(1.5)
    except subprocess.TimeoutExpired:
        p.terminate()
        try:
            p.wait(1)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
    p.stdout.close()


def listen_port():
    return any(line.split()[1].endswith(":AB73") and line.split()[3] == "0A"
               for fn in ("/proc/net/tcp", "/proc/net/tcp6")
               for line in Path(fn).read_text().splitlines()[1:])


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def viewer(width, height):
    import hashlib
    import io
    import ssl
    from PIL import ImageGrab

    require(socket.if_nameindex() == [(1, "lo")], "isolated network required")
    os.umask(0o077)
    require(Path("/tmp").stat().st_uid == os.getuid(), "private display required")
    pw = sys.stdin.buffer.readline(128)
    require(pw.endswith(b"\n"), "credential input")
    processes = []

    def run(args, env, data=None):
        p = subprocess.Popen(args, env=env, stdin=subprocess.PIPE if data else subprocess.DEVNULL,
                             stdout=sys.stderr, stderr=sys.stderr)
        processes.append(p)
        if data:
            p.stdin.write(data)
            p.stdin.close()
        return p

    def wait_for(p, condition):
        for _ in range(100):
            require(p.poll() is None, "viewer unavailable")
            if condition():
                return
            time.sleep(0.05)
        raise RuntimeError("startup timed out")

    try:
        daemon_env = dict(os.environ, GSETTINGS_BACKEND="keyfile",
                          XDG_CONFIG_HOME=str(CFG / "settings"), XDG_CACHE_HOME="/tmp/cache")
        daemon_env.pop("DISPLAY", None)
        Path("/tmp/runtime").mkdir(mode=0o700)
        daemon_env.update(XDG_RUNTIME_DIR="/tmp/runtime",
                          PIPEWIRE_RUNTIME_DIR=os.environ["XDG_RUNTIME_DIR"],
                          DBUS_SESSION_BUS_ADDRESS=os.environ["DBUS_SESSION_BUS_ADDRESS"])
        settings = "org.gnome.desktop.remote-desktop.rdp"
        for option, expected in [("enable", "true"), ("view-only", "true"),
                                 ("negotiate-port", "false"), ("port", "uint16 43891"),
                                 ("screen-share-mode", "'mirror-primary'")]:
            value = subprocess.check_output(["gsettings", "get", settings, option],
                                            env=daemon_env, text=True)
            require(value.strip() == expected, "RDP profile check")
        server = run(["/usr/libexec/gnome-remote-desktop-daemon", "--max-parallel-connections", "1"],
                     daemon_env)
        wait_for(server, listen_port)
        env = {"HOME": "/tmp", "DISPLAY": ":71", "XAUTHORITY": "/tmp/xauth",
               "LANG": "C.UTF-8", "PATH": "/usr/bin:/bin"}
        os.environ["XAUTHORITY"] = env["XAUTHORITY"]
        Path("/tmp/.X11-unix").mkdir(mode=0o700)
        Path(env["XAUTHORITY"]).touch(mode=0o600)
        subprocess.run(["xauth", "source", "-"],
                       input=("add :71 . " + secrets.token_hex(16) + "\n").encode(),
                       env=env, check=True, stdout=subprocess.DEVNULL)
        xvfb = run(["/usr/bin/Xvfb", ":71", "-screen", "0", f"{width}x{height}x24",
                    "-nolisten", "tcp", "-auth", "/tmp/xauth", "-noreset"], env)
        wait_for(xvfb, lambda: Path("/tmp/.X11-unix/X71").is_socket())
        pin = hashlib.sha256(ssl.PEM_cert_to_DER_cert((CFG / "rdp.crt").read_text())).hexdigest()
        command = "/usr/bin/xfreerdp3" if Path("/usr/bin/xfreerdp3").is_file() else "/usr/bin/xfreerdp"
        args = [command, "/v:127.0.0.1:43891", "/u:techhub-view", "/from-stdin:force",
                "/cert:fingerprint:sha256:" + pin, "/sec:nla", "-clipboard", "/audio-mode:none",
                "-decorations", f"/size:{width}x{height}", "/network:lan", "/log-level:ERROR",
                "-grab-keyboard"]
        run(args, env, pw)
        del pw
        while sys.stdin.buffer.readline(2) == b"F\n":
            require(all(p.poll() is None for p in processes), "RDP disconnected")
            # The private X server only contains the authenticated RDP viewer.
            img = ImageGrab.grab(xdisplay=":71")
            if not img.getbbox():
                sys.stdout.buffer.write(struct.pack("!I", 0))
                continue
            img.thumbnail((3200, 2160))
            jpeg = io.BytesIO()
            img.save(jpeg, "JPEG", quality=85, subsampling=0)
            require(0 < jpeg.tell() < 6 * 1024 * 1024, "image size")
            sys.stdout.buffer.write(struct.pack("!I", jpeg.tell()))
            sys.stdout.buffer.write(jpeg.getbuffer())
    finally:
        for p in reversed(processes):
            if p.poll() is None:
                p.terminate()
        for p in reversed(processes):
            try:
                p.wait(0.45)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


if __name__ == "__main__" and sys.argv[1:2] == ["--viewer"]:
    viewer(int(sys.argv[2]), int(sys.argv[3]))
