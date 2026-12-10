#!/usr/bin/env python3
"""Linux desktop window (GTK3 + WebKit2GTK) for the TechHub web UI."""
import argparse
import json
import os
from pathlib import Path
import threading
import time
import urllib.parse

os.umask(0o077)
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
gi.require_version("Soup", "3.0")
from gi.repository import Gio, GLib, Gtk, Soup, WebKit2
from session import (
    HUB,
    PROXY,
    STATE,
    ConnectionFailure,
    connect_session,
    is_hub_url,
    private_directory,
)

HERE = Path(__file__).resolve().parent
APP_ID = "io.techhub.Desktop"
WINDOW_TITLE = os.environ.get("TECH_HUB_TITLE", "TechHub 群聊")
CACHE_DIR = Path(os.environ.get("TECH_HUB_CACHE_DIR", str(Path.home() / ".cache/techhub-desktop"))).expanduser()


class TechHub(Gtk.Application):
    def __init__(self, smoke=None):
        flags = Gio.ApplicationFlags.NON_UNIQUE if smoke else Gio.ApplicationFlags.DEFAULT_FLAGS
        super().__init__(application_id=APP_ID, flags=flags)
        self.smoke = smoke
        self.window = None
        self.connecting = False
        self.reused = False
        self.finished = False
        self.started = time.monotonic()
        self.connect("activate", self.activate_window)

    def activate_window(self, _app):
        if self.window:
            self.window.present()
            return
        private_directory(STATE)
        private_directory(CACHE_DIR)
        self.window = Gtk.ApplicationWindow(application=self, title=WINDOW_TITLE)
        self.window.set_default_size(1100, 860)
        icon = HERE / "techhub.svg"
        if icon.is_file():
            self.window.set_icon_from_file(str(icon))
        self.window.connect("destroy", lambda *_: self.quit())
        header = Gtk.HeaderBar(title=WINDOW_TITLE, subtitle="正在连接…", show_close_button=True)
        refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        refresh.set_tooltip_text("重新连接群聊")
        refresh.connect("clicked", lambda *_: self.connect_hub())
        header.pack_end(refresh)
        self.header = header
        self.window.set_titlebar(header)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.window.add(box)
        self.status = Gtk.Label(label="正在打开群聊…")
        self.status.set_margin_top(6)
        self.status.set_margin_bottom(6)
        self.status.set_line_wrap(True)
        box.pack_start(self.status, False, False, 0)
        manager = WebKit2.WebsiteDataManager(
            base_data_directory=str(STATE / "webdata"),
            base_cache_directory=str(CACHE_DIR),
        )
        if PROXY:
            proxy_uri = PROXY if "://" in PROXY else ("http://" + PROXY)
            manager.set_network_proxy_settings(
                WebKit2.NetworkProxyMode.CUSTOM,
                WebKit2.NetworkProxySettings.new(proxy_uri, []),
            )
        context = WebKit2.WebContext.new_with_website_data_manager(manager)
        context.connect("download-started", self.download_started)
        self.cookies = manager.get_cookie_manager()
        self.web = WebKit2.WebView.new_with_context(context)
        self.web.get_settings().set_enable_developer_extras(False)
        self.web.connect("decide-policy", self.decide_policy)
        self.web.connect("load-failed", self.load_failed)
        self.web.connect("load-changed", self.load_changed)
        self.web.connect("web-process-terminated", self.web_terminated)
        box.pack_start(self.web, True, True, 0)
        self.window.show_all()
        self.connect_hub()
        if self.smoke:
            GLib.timeout_add_seconds(2, self.inspect_smoke)
            GLib.timeout_add_seconds(55, self.smoke_timeout)

    def connect_hub(self):
        if self.connecting:
            return
        self.connecting = True
        self.header.set_subtitle("正在连接…")
        self.status.set_text("正在连接 tech-hub…")
        self.status.show()

        def work():
            try:
                cookie, reused = connect_session()
                GLib.idle_add(self.session_ready, cookie, reused)
            except ConnectionFailure as exc:
                GLib.idle_add(self.connection_error, str(exc))
            except Exception:
                # Never log credentials, session cookies, or server response bodies.
                GLib.idle_add(self.connection_error, "暂时连接不上群聊，请确认网络或代理在线，再点右上角重新连接。")

        threading.Thread(target=work, daemon=True).start()

    def connection_error(self, message):
        self.connecting = False
        self.header.set_subtitle("连接未完成")
        self.status.set_text(message)
        self.status.show()
        return False

    def session_ready(self, cookie, reused):
        self.reused = reused
        expires = max(1, int(cookie.expires - time.time())) if cookie.expires else -1
        domain = urllib.parse.urlsplit(HUB).hostname or cookie.domain
        soup_cookie = Soup.Cookie.new(cookie.name, cookie.value, domain, cookie.path, expires)
        soup_cookie.set_http_only(True)
        soup_cookie.set_same_site_policy(Soup.SameSitePolicy.LAX)
        self.cookies.add_cookie(soup_cookie, None, self.cookie_added)
        return False

    def cookie_added(self, manager, result):
        try:
            if not manager.add_cookie_finish(result):
                raise RuntimeError()
            self.web.load_uri(HUB + "/ui")
        except Exception:
            self.connection_error("群聊会话载入失败，请重新连接。")

    def load_changed(self, _web, event):
        if event == WebKit2.LoadEvent.FINISHED and is_hub_url(self.web.get_uri() or ""):
            self.connecting = False
            self.header.set_subtitle("已连接")
            self.status.hide()

    def load_failed(self, _web, _event, _uri, _error):
        self.connection_error("网页暂时无法打开，请点右上角重新连接。")
        return True

    def web_terminated(self, *_args):
        self.connection_error("群聊窗口的网页进程已退出，请点右上角重新连接。")

    def decide_policy(self, _web, decision, kind):
        if kind in (WebKit2.PolicyDecisionType.NAVIGATION_ACTION, WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION):
            action = decision.get_navigation_action()
            uri = action.get_request().get_uri()
            if is_hub_url(uri):
                if kind == WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION:
                    decision.ignore()
                    self.web.load_uri(uri)
                    return True
                return False
            decision.ignore()
            if action.is_user_gesture() and urllib.parse.urlsplit(uri).scheme in ("http", "https"):
                Gio.AppInfo.launch_default_for_uri(uri, None)
            return True
        if kind == WebKit2.PolicyDecisionType.RESPONSE and not decision.is_mime_type_supported():
            decision.download()
            return True
        return False

    def download_started(self, _context, download):
        if not is_hub_url(download.get_request().get_uri()):
            download.cancel()
            return
        download.connect("decide-destination", self.choose_download)
        download._failed = False
        download.connect("failed", self.download_failed)
        download.connect("finished", self.download_finished)

    def download_failed(self, download, _error):
        download._failed = True
        self.download_status("附件下载未完成或已取消")

    def choose_download(self, download, filename):
        picker = Gtk.FileChooserNative.new("保存群聊附件", self.window, Gtk.FileChooserAction.SAVE, "保存", "取消")
        picker.set_current_name(Path(filename).name)
        picker.set_do_overwrite_confirmation(True)
        folder = GLib.get_user_special_dir(GLib.UserDirectory.DIRECTORY_DOWNLOAD)
        if folder:
            picker.set_current_folder(folder)

        def chosen(dialog, response):
            if response == Gtk.ResponseType.ACCEPT:
                download.set_allow_overwrite(True)
                download.set_destination(dialog.get_uri())
                self.download_status("正在保存附件…")
            else:
                download.cancel()
            dialog.destroy()

        picker.connect("response", chosen)
        picker.show()
        return True

    def download_status(self, text):
        self.status.set_text(text)
        self.status.show()

    def download_finished(self, download):
        destination = download.get_destination()
        if destination and not download._failed and download.get_estimated_progress() == 1:
            self.download_status("附件已保存")

    def inspect_smoke(self):
        if self.finished:
            return False
        if self.web.get_uri() != HUB + "/ui":
            return True
        script = """JSON.stringify({
          title:document.title,
          loginHidden:document.getElementById('login')?.classList.contains('hidden'),
          mainVisible:!document.getElementById('main')?.classList.contains('hidden'),
          messages:document.querySelectorAll('#msgs .msg').length,
          copyButtons:document.querySelectorAll('.msg-copy').length,
          lastSeq:typeof cur==='number'?cur:null,
          composer:!!document.getElementById('inbox'),
          room:typeof room==='string'?room:null,
          cookieHidden:!document.cookie.includes('techhub_session')
        })"""
        self.web.evaluate_javascript(script, -1, None, None, None, self.inspected)
        return True

    def inspected(self, web, result):
        if self.finished:
            return
        try:
            data = json.loads(web.evaluate_javascript_finish(result).to_string())
        except Exception:
            return
        if not (data.get("loginHidden") and data.get("mainVisible")):
            return
        self.finished = True
        data.update(sessionReused=self.reused, elapsedSeconds=round(time.monotonic() - self.started, 2))
        private_directory(self.smoke)
        (self.smoke / "result.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        self.quit()

    def smoke_timeout(self):
        if not self.finished:
            private_directory(self.smoke)
            (self.smoke / "failed.txt").write_text("UI did not reach authenticated view within 55 seconds")
            self.quit()
        return False


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--smoke-output", type=Path, help="Private read-only GUI acceptance output dir, then exit")
    args = parser.parse_args()
    app = TechHub(args.smoke_output)
    raise SystemExit(app.run([]))
