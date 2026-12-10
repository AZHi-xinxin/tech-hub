#!/usr/bin/env python3
"""Open or focus the TechHub desktop window via systemd user service."""
import os
import subprocess
from gi.repository import Gio, GLib

UNIT = os.environ.get("TECH_HUB_SYSTEMD_UNIT", "techhub-window.service")
APP_ID = "io.techhub.Desktop"
APP_PATH = "/" + APP_ID.replace(".", "/")

active = subprocess.run(["systemctl", "--user", "is-active", "--quiet", UNIT]).returncode == 0
if active:
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync(
            APP_ID,
            APP_PATH,
            "org.freedesktop.Application",
            "Activate",
            GLib.Variant("(a{sv})", ({},)),
            None,
            Gio.DBusCallFlags.NONE,
            5000,
            None,
        )
    except GLib.Error:
        pass
else:
    subprocess.run(["systemctl", "--user", "start", UNIT], check=True, timeout=15)
