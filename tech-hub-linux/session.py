"""Private cookie session manager for the TechHub Linux desktop client.

Supports direct connections as well as an optional dedicated HTTP proxy
(e.g. a userspace Tailscale proxy) without falling back to ambient proxy env vars.
"""
import http.cookiejar
import os
from pathlib import Path
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request

HUB = os.environ.get("TECH_HUB_URL", "http://127.0.0.1:8791").rstrip("/")
PROXY = os.environ.get("TECH_HUB_PROXY", "").strip()
STATE = Path(os.environ.get("TECH_HUB_STATE_DIR", str(Path.home() / ".local/share/techhub-desktop"))).expanduser()
TOKEN = Path(os.environ.get("TECH_HUB_TOKEN_FILE", str(Path.home() / ".tech-hub/secrets/human.token"))).expanduser()


class ConnectionFailure(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _effective_port(scheme, port):
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def parse_hub_url(url=None):
    target = (HUB if url is None else url).rstrip("/")
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ConnectionFailure("无效的 TECH_HUB_URL 配置")
    if parsed.query or parsed.fragment:
        raise ConnectionFailure("TECH_HUB_URL 不允许包含查询参数或片段")
    return target, parsed.scheme, parsed.hostname, _effective_port(parsed.scheme, parsed.port)


def is_hub_url(uri, hub_url=None):
    try:
        _, scheme, host, port = parse_hub_url(hub_url)
    except ConnectionFailure:
        return False
    p = urllib.parse.urlsplit(uri or "")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        return False
    return (p.scheme, p.hostname.lower(), _effective_port(p.scheme, p.port)) == (scheme, host.lower(), port)


def private_directory(path):
    path = Path(path)
    if path.is_symlink():
        raise ConnectionFailure("登录目录不能是符号链接")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise ConnectionFailure("登录目录权限需要检查（仅限本人读写 0700）")


def private_file(path):
    path = Path(path)
    try:
        info = path.lstat()
    except OSError:
        raise ConnectionFailure("登录文件不存在") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ConnectionFailure("登录文件权限需要检查（仅限本人读写 0600，不能为符号链接）")


def _cookie_matches_host(cookie_domain, host):
    if not cookie_domain or not host:
        return False
    c_dom = cookie_domain.lower().lstrip(".")
    target = host.lower()
    if c_dom == target:
        return True
    # MozillaCookieJar stores localhost cookies as "localhost.local"
    return target == "localhost" and c_dom == "localhost.local"


def request(opener, path, data=None, *, hub_url=None, proxy=None):
    if path not in ("/ui/tasks", "/ui/login"):
        raise ConnectionFailure("不支持的登录地址")
    base, scheme, _, _ = parse_hub_url(hub_url)
    headers = {"X-Requested-With": "XMLHttpRequest"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(base + path, data=data, headers=headers)
    effective_proxy = PROXY if proxy is None else proxy.strip()
    if effective_proxy:
        req.set_proxy(effective_proxy, scheme)
    return opener.open(req, timeout=25)


def connect_session(state=None, token_path=None, *, hub_url=None, proxy=None):
    """Reuse a server-validated session; authenticate only if it has expired."""
    state = Path(STATE if state is None else state).expanduser()
    token_path = Path(TOKEN if token_path is None else token_path).expanduser()
    base, _, host, _ = parse_hub_url(hub_url)
    private_directory(state)
    cookie_path = state / "session.cookies"
    jar = http.cookiejar.MozillaCookieJar(str(cookie_path))
    if cookie_path.exists() or cookie_path.is_symlink():
        private_file(cookie_path)
        jar.load(ignore_discard=True)
    for c in list(jar):
        if not _cookie_matches_host(c.domain, host) or c.name != "techhub_session" or c.path != "/":
            jar.clear(c.domain, c.path, c.name)
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirect(), urllib.request.HTTPCookieProcessor(jar)
    )
    reused = False
    if len(jar):
        try:
            with request(opener, "/ui/tasks", hub_url=base, proxy=proxy) as response:
                reused = response.status == 200
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code != 401:
                raise ConnectionFailure("群服务暂不可用，请稍后重新连接") from None
    if not reused:
        jar.clear()
        private_file(token_path)
        token = token_path.read_text(encoding="utf-8-sig").strip()
        if not token or len(token) > 8192 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ConnectionFailure("本机登录凭据格式不正确")
        data = urllib.parse.urlencode({"token": token}).encode("ascii")
        try:
            with request(opener, "/ui/login", data, hub_url=base, proxy=proxy) as response:
                raise ConnectionFailure("登录返回异常，已停止")
        except urllib.error.HTTPError as exc:
            try:
                if exc.code != 303 or exc.headers.get("Location") != "/ui":
                    raise ConnectionFailure("群聊登录失败，请检查本机登录凭据") from None
                # urllib may raise the redirect before its cookie processor runs.
                jar.extract_cookies(exc, urllib.request.Request(base + "/ui/login"))
            finally:
                exc.close()
        try:
            with request(opener, "/ui/tasks", hub_url=base, proxy=proxy) as response:
                if response.status != 200:
                    raise ConnectionFailure("登录后校验失败")
        except urllib.error.HTTPError:
            raise ConnectionFailure("登录后校验失败") from None
        fd, temporary = tempfile.mkstemp(prefix="session-", dir=state)
        os.close(fd)
        try:
            os.chmod(temporary, 0o600)
            jar.save(temporary, ignore_discard=True)
            os.replace(temporary, cookie_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    cookies = [c for c in jar if c.name == "techhub_session" and _cookie_matches_host(c.domain, host)]
    if len(cookies) != 1:
        raise ConnectionFailure("未获得群聊登录会话")
    return cookies[0], reused
