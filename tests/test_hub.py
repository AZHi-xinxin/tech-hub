"""Isolated regression tests for tech-hub v0.2.0.

Runs completely offline with a temporary SQLite database and attachment
directory — never touches live credentials, databases, or network sockets.
"""
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
MIB = 1024 * 1024


def _load_hub(sandbox_dir: Path, extra_env: dict | None = None, module_name: str = "hub_candidate"):
    old_env = {}
    keys_to_clear = [
        "TECH_HUB_DB",
        "TECH_HUB_ATTACH_DIR",
        "TECH_HUB_IDENTITIES",
        "TECH_HUB_WORKER_IDENTITIES",
        "TECH_HUB_LABELS",
        "TECH_HUB_SENTINEL_SOURCES",
        "TECH_HUB_MAX_FILE_BYTES",
        "TECH_HUB_MAX_IMAGE_BYTES",
        "TECH_HUB_STOP_PHRASE",
    ]
    for who in ("human", "claude", "codex", "dsh", "rikka", "agy", "orbis", "gemini", "grok", "bot1", "bot2", "bot3"):
        keys_to_clear.append(who.upper() + "_TOKEN")

    for k in keys_to_clear:
        old_env[k] = os.environ.pop(k, None)

    overrides = {
        "TECH_HUB_DB": str(sandbox_dir / "test.db"),
        "TECH_HUB_ATTACH_DIR": str(sandbox_dir / "attachments"),
        "TECH_HUB_IDENTITIES": "human,claude,codex,dsh,rikka,agy,gemini,grok,bot1",
        "TECH_HUB_LABELS": "human=Human:H,agy=AgentY:Y",
        "TECH_HUB_SENTINEL_SOURCES": "human,rikka,agy",
        "HUMAN_TOKEN": "synthetic-human-token",
        "CODEX_TOKEN": "synthetic-codex-token",
        "AGY_TOKEN": "synthetic-agy-token",
        "CLAUDE_TOKEN": "synthetic-claude-token",
    }
    if extra_env:
        overrides.update(extra_env)

    for k, v in overrides.items():
        if k not in old_env:
            old_env[k] = os.environ.get(k)
        os.environ[k] = v

    try:
        spec = importlib.util.spec_from_file_location(module_name, REPO_ROOT / "hub.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.init_db()
        return mod
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


SANDBOX = tempfile.TemporaryDirectory(prefix="techhub-test-")
hub = _load_hub(Path(SANDBOX.name))


def make_request(
    chunks=(),
    *,
    ctype="application/octet-stream",
    length=None,
    token="synthetic-codex-token",
    auth=True,
    key=None,
    cookie=None,
    csrf=False,
    method="POST",
    path="/rooms/general/attachments",
    accept=None,
):
    headers = []
    if ctype:
        headers.append((b"content-type", ctype.encode()))
    if auth and token:
        headers.append((b"authorization", ("Bearer " + token).encode()))
    if length is not None:
        headers.append((b"content-length", str(length).encode()))
    if key is not False:
        headers.append((b"idempotency-key", (key or str(uuid.uuid4())).encode()))
    if cookie:
        headers.append((b"cookie", ("techhub_session=" + cookie).encode()))
    if csrf:
        headers.append((b"x-requested-with", b"XMLHttpRequest"))
    if accept:
        headers.append((b"accept", accept.encode()))
    counter = {"reads": 0}
    iterator = iter(chunks)

    async def receive():
        counter["reads"] += 1
        try:
            return {"type": "http.request", "body": next(iterator), "more_body": True}
        except StopIteration:
            return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers,
        "query_string": b"",
        "client": ("127.0.0.1", 1234),
        "server": ("test-only", 1),
        "scheme": "http",
    }
    return hub.Request(scope, receive), counter


def upload(chunks=(), **kwargs):
    filename = kwargs.pop("filename", "test.bin")
    req, counter = make_request(chunks, **kwargs)
    response = asyncio.run(hub.room_attachment(req, "general", filename, "isolated test"))
    return response, json.loads(response.body), counter


def file_count():
    return len(list(Path(hub.ATTACH_DIR).iterdir()))


def post_chat(text, *, room="general", token="synthetic-human-token", to=None, key=None):
    req, _ = make_request(token=token, key=key, method="POST", path=f"/rooms/{room}/messages")
    body = {"text": text}
    if to is not None:
        body["to"] = to
    resp = hub.post_room_message(req, room, body)
    return resp, json.loads(resp.body)


class AttachmentLimitTests(unittest.TestCase):
    def test_01_limits_and_ui_config(self):
        self.assertEqual(hub.MAX_FILE_BYTES, 150 * MIB)
        self.assertEqual(hub.MAX_IMAGE_BYTES, 10 * MIB)
        self.assertIn("TechHubDownload/1", hub.UI_HTML)
        self.assertIn("copyPlainText", hub.UI_HTML)
        self.assertIn("id=\"searchbox\"", hub.UI_HTML)
        self.assertIn("id=\"attview\"", hub.UI_HTML)
        self.assertIn("id=\"copyview\"", hub.UI_HTML)
        self.assertIn("id=\"atbar\"", hub.UI_HTML)
        self.assertIn("\"max_file_bytes\": 157286400", hub.UI_HTML)
        self.assertIn("\"AgentY\"", hub.UI_HTML)
        self.assertNotIn("文件超过 30MB 上限", hub.UI_HTML)

    def test_02_above_old_limit_download_exact(self):
        chunk = b"APK-test-pattern." * 65536
        chunks = [chunk] * 31
        size = len(chunk) * 31
        self.assertGreater(size, 30 * MIB)
        response, body, _ = upload(
            chunks,
            length=size,
            ctype="application/vnd.android.package-archive",
            filename="测试.apk",
        )
        self.assertEqual(response.status_code, 200)
        aid = body["attachment"]["id"]
        req, _ = make_request(method="GET", path=f"/attachments/{aid}")
        download = hub.get_attachment(req, aid, 1)
        self.assertTrue(download.headers["content-disposition"].startswith("attachment;"))
        self.assertEqual(download.headers["x-content-type-options"], "nosniff")
        self.assertEqual(Path(download.path).stat().st_size, size)
        expected = hashlib.sha256()
        for part in chunks:
            expected.update(part)
        with open(download.path, "rb") as fh:
            self.assertEqual(hashlib.file_digest(fh, "sha256").hexdigest(), expected.hexdigest())

    def test_03_exact_file_boundary(self):
        response, body, _ = upload([b"x" * MIB] * 150, length=150 * MIB)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["attachment"]["size"], 150 * MIB)

    def test_04_declared_file_overflow_rejected_before_read(self):
        before = file_count()
        response, body, counter = upload(length=150 * MIB + 1)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["code"], "size_limit")
        self.assertEqual(counter["reads"], 0)
        self.assertEqual(file_count(), before)

    def test_05_chunked_file_overflow(self):
        before = file_count()
        response, body, _ = upload([b"x" * MIB] * 150 + [b"y"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["code"], "size_limit")
        self.assertEqual(file_count(), before)

    def test_06_exact_image_boundary(self):
        response, body, _ = upload(
            [b"i" * MIB] * 10,
            ctype="IMAGE/PNG; charset=binary",
            length=10 * MIB,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["attachment"]["kind"], "image")

    def test_07_declared_image_overflow(self):
        response, body, counter = upload(ctype="image/png", length=10 * MIB + 1)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["code"], "size_limit")
        self.assertEqual(counter["reads"], 0)

    def test_08_lying_image_length_still_capped(self):
        before = file_count()
        response, body, _ = upload([b"i" * MIB] * 10 + [b"y"], ctype="image/png", length=1)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(body["code"], "size_limit")
        self.assertEqual(file_count(), before)

    def test_09_empty_rejected(self):
        before = file_count()
        self.assertEqual(upload()[0].status_code, 400)
        self.assertEqual(file_count(), before)

    def test_10_invalid_lengths(self):
        for length in ("invalid", -1):
            with self.subTest(length=length):
                response, _body, counter = upload(length=length)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(counter["reads"], 0)

    def test_11_unauthenticated_upload(self):
        with self.assertRaises(hub.HTTPException) as error:
            upload([b"not saved"], auth=False)
        self.assertEqual(error.exception.status_code, 401)

    def test_12_idempotency_required(self):
        with self.assertRaises(hub.HTTPException) as error:
            upload([b"not saved"], key=False)
        self.assertEqual(error.exception.status_code, 400)

    def test_13_replay_does_not_duplicate_or_read(self):
        key = str(uuid.uuid4())
        _, first, _ = upload([b"once"], key=key)
        before = file_count()
        response, second, counter = upload([b"twice"], key=key)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(first, second)
        self.assertEqual(counter["reads"], 0)
        self.assertEqual(file_count(), before)

    def test_14_download_auth_json_and_html_fallback(self):
        _, body, _ = upload([b"private"])
        aid = body["attachment"]["id"]
        req_json, _ = make_request(auth=False, method="GET", accept="application/json")
        resp_json = hub.get_attachment(req_json, aid, 1)
        self.assertEqual(resp_json.status_code, 401)
        self.assertEqual(json.loads(resp_json.body)["code"], "unauthorized")

        req_html, _ = make_request(auth=False, method="GET", accept="text/html,application/xhtml+xml")
        resp_html = hub.get_attachment(req_html, aid, 1)
        self.assertEqual(resp_html.status_code, 401)
        self.assertIn("text/html", resp_html.media_type)
        self.assertIn("/ui", resp_html.body.decode("utf-8"))

    def test_15_cookie_csrf_and_download(self):
        cookie = "synthetic-cookie"
        c = hub.conn()
        c.execute(
            "INSERT INTO sessions(token,identity,created_at,expires_at) VALUES(?,?,?,?)",
            (cookie, "human", hub.utcnow(), "2099-01-01T00:00:00+00:00"),
        )
        c.commit()
        c.close()
        with self.assertRaises(hub.HTTPException) as error:
            upload([b"blocked"], auth=False, cookie=cookie)
        self.assertEqual(error.exception.status_code, 403)
        response, body, _ = upload([b"cookie-authorized"], auth=False, cookie=cookie, csrf=True)
        self.assertEqual(response.status_code, 200)
        req, _ = make_request(auth=False, cookie=cookie, method="GET")
        self.assertEqual(Path(hub.get_attachment(req, body["attachment"]["id"], 1).path).read_bytes(), b"cookie-authorized")


class RoomFeaturesTests(unittest.TestCase):
    def test_tail_pagination_and_has_older(self):
        room = "tail_room"
        seqs = []
        for i in range(1, 13):
            resp, body = post_chat(f"tail-msg-{i}", room=room)
            self.assertEqual(resp.status_code, 201)
            seqs.append(body["seq"])

        req, _ = make_request(method="GET", path=f"/rooms/{room}/messages")
        bad = hub.room_messages(req, room, tail=2)
        self.assertEqual(bad.status_code, 400)

        page1 = hub.room_messages(req, room, after=0, limit=5, tail=1)
        self.assertEqual([e["seq"] for e in page1["events"]], seqs[-5:])
        self.assertTrue(page1["has_older"])

        # Page backwards with until = oldest - 1
        oldest = page1["events"][0]["seq"]
        page2 = hub.room_messages(req, room, after=0, until=oldest - 1, limit=5, tail=1)
        self.assertEqual([e["seq"] for e in page2["events"]], seqs[-10:-5])
        self.assertTrue(page2["has_older"])

        oldest2 = page2["events"][0]["seq"]
        page3 = hub.room_messages(req, room, after=0, until=oldest2 - 1, limit=5, tail=1)
        self.assertEqual([e["seq"] for e in page3["events"]], seqs[:2])
        self.assertFalse(page3["has_older"])

    def test_room_search_wildcard_escaping_and_pagination(self):
        room = "search_room"
        post_chat("ordinary alpha message", room=room, token="synthetic-human-token")
        post_chat("ratio 50%_literal item-1", room=room, token="synthetic-human-token")
        post_chat("ratio 50XYliteral should not match", room=room, token="synthetic-human-token")
        post_chat("ratio 50%_literal item-2", room=room, token="synthetic-agy-token")
        post_chat("ratio 50%_literal item-3", room=room, token="synthetic-codex-token")

        req, _ = make_request(method="GET", path=f"/rooms/{room}/search")
        self.assertEqual(hub.room_search(req, room, q="").status_code, 400)
        self.assertEqual(hub.room_search(req, "missing_room", q="abc").status_code, 404)
        # Backslash in query must be escaped cleanly without SQL LIKE error
        bs = hub.room_search(req, room, q="\\", limit=10)
        self.assertIsInstance(bs["results"], list)

        p1 = hub.room_search(req, room, q="50%_literal", limit=2)
        self.assertTrue(p1["has_more"])
        self.assertEqual(len(p1["results"]), 2)
        self.assertEqual([e["payload"]["text"] for e in p1["results"]], [
            "ratio 50%_literal item-2",
            "ratio 50%_literal item-3",
        ])

        p2 = hub.room_search(req, room, q="50%_literal", before=p1["next_before"], limit=2)
        self.assertFalse(p2["has_more"])
        self.assertEqual([e["payload"]["text"] for e in p2["results"]], [
            "ratio 50%_literal item-1",
        ])

        # Search by sender identity
        by_sender = hub.room_search(req, room, q="agy", limit=10)
        self.assertEqual(len(by_sender["results"]), 1)
        self.assertEqual(by_sender["results"][0]["from"], "agy")

    def test_multi_recipient_to_up_to_eight(self):
        room = "multi_to_room"
        eight_targets = ["claude", "codex", "dsh", "rikka", "agy", "gemini", "grok", "bot1"]
        resp, body = post_chat("broadcast to 8 agents", room=room, to=eight_targets)
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(len(body["events"]), 8)
        self.assertEqual({e["to"] for e in body["events"]}, set(eight_targets))

        bad_resp, _ = post_chat("bad target", room=room, to=["nonexistent_identity"])
        self.assertEqual(bad_resp.status_code, 400)

    def test_sentinel_custom_sources_and_stop_phrase(self):
        room = "sentinel_room"
        post_chat("from claude ignored", room=room, token="synthetic-claude-token")
        post_chat("from agy triggers", room=room, token="synthetic-agy-token")

        req1, _ = make_request(method="POST", path="/sentinel/poll")
        res1 = json.loads(hub.sentinel_poll(req1, {"room": room}).body)
        self.assertFalse(res1["paused"])
        self.assertEqual([m["from"] for m in res1["messages"]], ["agy"])

        post_chat(hub.STOP_PHRASE, room=room, token="synthetic-human-token")
        req2, _ = make_request(method="POST", path="/sentinel/poll")
        res2 = json.loads(hub.sentinel_poll(req2, {"room": room}).body)
        self.assertTrue(res2["paused"])
        self.assertTrue(res2["meeting_end"])

        post_chat("resume meeting", room=room, token="synthetic-human-token")
        req3, _ = make_request(method="POST", path="/sentinel/poll")
        res3 = json.loads(hub.sentinel_poll(req3, {"room": room}).body)
        self.assertFalse(res3["paused"])
        self.assertFalse(res3["meeting_end"])


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        SANDBOX.cleanup()
