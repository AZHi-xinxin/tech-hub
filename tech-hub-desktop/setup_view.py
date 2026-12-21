"""Create either endpoint's local configuration and certificate in a fresh directory."""
import argparse
import ipaddress
import os
from pathlib import Path
import subprocess


def certificate(directory, name, purpose, ip=None):
    command = [
        "openssl", "req", "-x509", "-nodes", "-newkey", "rsa:3072", "-days", "730",
        "-sha256", "-keyout", name + ".key", "-out", name + ".crt",
        "-subj", "/CN=techhub-view-" + name, "-addext", "extendedKeyUsage=" + purpose,
        "-addext", "basicConstraints=critical,CA:FALSE",
    ]
    if ip:
        command.extend(["-addext", "subjectAltName=IP:" + ip])
    subprocess.run(command, cwd=directory, check=True, stdin=subprocess.DEVNULL)


def setup(role, desktop_ip, directory):
    if ipaddress.IPv4Address(desktop_ip) not in ipaddress.IPv4Network("100.64.0.0/10"):
        raise ValueError("Expected the desktop's Tailscale IPv4 address")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    if role == "hub":
        certificate(directory, "client", "clientAuth")
        (directory / "host").write_text(desktop_ip + "\n", encoding="ascii")
        return
    certificate(directory, "server", "serverAuth", desktop_ip)
    certificate(directory, "rdp", "serverAuth", "127.0.0.1")
    # Only the isolated daemon uses this keyfile.
    env = dict(os.environ, GSETTINGS_BACKEND="keyfile", XDG_CONFIG_HOME=str(directory / "settings"))
    for key, value in [
        ("enable", "false"), ("negotiate-port", "false"), ("view-only", "true"),
        ("port", "43891"), ("screen-share-mode", "mirror-primary"),
        ("tls-cert", str(directory / "rdp.crt")), ("tls-key", str(directory / "rdp.key")),
        ("enable", "true"),
    ]:
        subprocess.run(["gsettings", "set", "org.gnome.desktop.remote-desktop.rdp", key, value],
                       env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["desktop", "hub"])
    parser.add_argument("desktop_ip", help="desktop's Tailscale IPv4 on both machines")
    args = parser.parse_args()
    os.umask(0o077)
    setup(args.role, args.desktop_ip, Path.home() / ".config" / "techhub-desktop")
