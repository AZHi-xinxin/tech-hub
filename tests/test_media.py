"""Offline voice, attachment, quote and avatar checks with synthetic data."""
from contextlib import closing
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid
import wave

from fastapi.testclient import TestClient

if __package__:
    from .test_hub import _load_hub
else:
    from test_hub import _load_hub


def silent_wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", ""))
        out.writeframes(b"\0" * 32000)
    return buf.getvalue()


WAV = silent_wav()
JPEG = b"\xff\xd8\xffsynthetic\xff\xd9"


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.avatars = self.root / "avatars"
        self.avatars.mkdir()
        for name in ("bot1", "unlisted"):
            (self.avatars / (name + ".jpg")).write_bytes(JPEG)
        env = patch.dict(os.environ, {"HOME": tmp.name, "PATH": os.defpath}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.hub = _load_hub(self.root, {
            "TECH_HUB_IDENTITIES": "human,bot1,bot2",
            "TECH_HUB_LABELS": "human=测试:H,bot1=一号:A,bot2=二号:B",
            "TECH_HUB_AVATAR_DIR": str(self.avatars),
            "TECH_HUB_MAX_FILE_BYTES": "16384",
            "TECH_HUB_MAX_IMAGE_BYTES": "4096",
            "BOT1_TOKEN": "synthetic-bot1-token",
        })
        self.client = TestClient(self.hub.app)
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer synthetic-human-token"}

    def send(self, endpoint, *, key=None, room="general", mime=None, **kwargs):
        headers = {**self.auth, "Idempotency-Key": key or str(uuid.uuid4())}
        if mime:
            headers["Content-Type"] = mime
        return self.client.post(f"/rooms/{room}/{endpoint}", headers=headers, **kwargs)

    def message(self, text, room="general", **kwargs):
        r = self.send("messages", room=room, json={"text": text, **kwargs})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def messages(self, room="general", **params):
        r = self.client.get(f"/rooms/{room}/messages", headers=self.auth, params=params)
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["events"]

    def search(self, q):
        r = self.client.get("/rooms/general/search", headers=self.auth, params={"q": q})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["results"]

    def voice(self, key=None, **params):
        r = self.send("voice", key=key, mime="audio/wav", content=WAV,
                      params={"filename": "test.wav", "duration_ms": 1000, **params})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()

    def test_audio_playback_without_asr_and_idempotent_retry(self):
        key = str(uuid.uuid4())
        with patch.object(self.hub.subprocess, "run", side_effect=AssertionError):
            item = self.voice(key)
            self.assertEqual(self.voice(key), item)
        self.assertEqual(item["transcript"], "")
        self.assertEqual(item["duration_ms"], 1000)
        event, = self.messages()
        self.assertEqual(event["payload"]["attachment"], item["attachment"])
        self.assertIsNone(event["to"])
        path = "/attachments/" + item["attachment"]["id"]
        self.assertEqual(self.client.get(path).status_code, 401)
        r = self.client.get(path, headers=self.auth)
        self.assertEqual((r.status_code, r.headers["content-type"]), (200, "audio/wav"))
        self.assertTrue(r.headers["content-disposition"].startswith("inline;"))
        self.assertEqual(r.content, WAV)
        with wave.open(io.BytesIO(r.content)) as audio:
            self.assertEqual((audio.getframerate(), audio.getnframes()), (16000, 16000))
        r = self.client.get(path, headers=self.auth, params={"download": 1})
        self.assertTrue(r.headers["content-disposition"].startswith("attachment;"))
        self.assertEqual(len(list(Path(self.hub.ATTACH_DIR).iterdir())), 1)

    def test_optional_asr_and_voice_recipients(self):
        # Use a real local child process with a deterministic synthetic result.
        script = self.root / "transcribe.py"
        script.write_text(
            "import json, pathlib, sys\n"
            "assert pathlib.Path(sys.argv[1]).read_bytes()[:4] == b'RIFF'\n"
            "print(json.dumps(dict(ok=True, text='测试语音 synthetic-bot1-token', duration_ms=1100)))\n",
            encoding="utf-8",
        )
        os.environ["TECH_HUB_ASR_SCRIPT"] = self.hub.VOICE_ASR_SCRIPT = str(script)
        self.hub.VOICE_ASR_PYTHON = sys.executable
        origin = self.message("原消息")
        item = self.voice(to="bot2, bot1,bot2", reply_to=origin["event_id"])
        self.assertEqual(item["transcript"], "测试语音 <redacted>")
        self.assertEqual(item["duration_ms"], 1100)
        self.assertNotIn("synthetic-bot1-token", str(item))
        self.assertIn("@二号", item["text"])
        self.assertIn("@一号", item["text"])
        events = self.search("测试语音")
        self.assertCountEqual([e["to"] for e in events], ["bot1", "bot2"])
        for event in events:
            self.assertEqual(event["payload"]["attachment"], item["attachment"])
            self.assertEqual(event["reply_preview"]["text"], "原消息")
        self.message("收到", reply_to=item["event_id"])
        reply, = self.messages(tail=1, limit=1)
        self.assertEqual(reply["reply_preview"]["att_kind"], "audio")
        self.assertIn("测试语音", reply["reply_preview"]["text"])

    def test_malformed_transcription_keeps_audio(self):
        script = self.root / "broken.py"
        script.write_text("print('malformed')\n", encoding="utf-8")
        os.environ["TECH_HUB_ASR_SCRIPT"] = self.hub.VOICE_ASR_SCRIPT = str(script)
        item = self.voice(to="bot1")
        self.assertEqual((item["transcript"], item["duration_ms"]), ("", 1000))
        event, = self.messages()
        self.assertEqual((event["to"], event["payload"]["to"]), ("bot1", ["bot1"]))
        self.assertEqual(event["payload"]["attachment"]["kind"], "audio")

    def test_media_validation_and_cleanup(self):
        for endpoint in ("voice", "attachments"):
            for params, content in (({"to": "bot1,missing"}, WAV[:100]), ({}, b"")):
                with self.subTest(endpoint=endpoint, params=params):
                    r = self.send(endpoint, content=content, params=params)
                    self.assertEqual(r.status_code, 400)
        with patch.object(self.hub, "MAX_VOICE_BYTES", 10):
            self.assertEqual(self.send("voice", content=WAV).status_code, 400)
        self.assertEqual(self.messages(), [])
        self.assertEqual(list(Path(self.hub.ATTACH_DIR).iterdir()), [])

    def test_media_transaction_rollback(self):
        # Fail after message insertion to exercise rollback of events, deliveries and blobs.
        with closing(self.hub.conn()) as db:
            db.execute("CREATE TRIGGER reject BEFORE INSERT ON attachments "
                       "BEGIN SELECT RAISE(ABORT, 'synthetic write error'); END")
        with closing(TestClient(self.hub.app, raise_server_exceptions=False)) as client:
            for endpoint in ("voice", "attachments"):
                headers = {**self.auth, "Idempotency-Key": str(uuid.uuid4())}
                r = client.post("/rooms/general/" + endpoint, headers=headers,
                                content=b"sample", params={"to": "bot1,bot2"})
                self.assertEqual(r.status_code, 500)
        with closing(self.hub.conn()) as db:
            for table in ("events", "deliveries", "attachments"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
        self.assertEqual(list(Path(self.hub.ATTACH_DIR).iterdir()), [])

    def test_attachment_dual_target_and_quoted_preview(self):
        origin = self.message("看一下这个")
        r = self.send("attachments", content=JPEG, mime="image/jpeg",
                      params={"filename": "图.jpg", "text": "手绘", "to": "bot1,bot1,bot2",
                              "reply_to": origin["event_id"]})
        self.assertEqual(r.status_code, 200, r.text)
        events = self.search("手绘")
        self.assertCountEqual([e["to"] for e in events], ["bot1", "bot2"])
        for event in events:
            self.assertEqual(event["reply_preview"]["event_id"], origin["event_id"])
            self.assertEqual(event["payload"]["attachment"], r.json()["attachment"])
        self.message("图片已收", reply_to=events[0]["event_id"])
        reply, = self.search("图片已收")
        self.assertEqual(reply["reply_preview"]["att_kind"], "image")
        with closing(self.hub.conn()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0], 1)

    def test_inline_pdf_video_audio_and_text_download(self):
        for mime, kind, disposition in [
            ("application/pdf", "file", "inline"),
            ("video/mp4", "video", "inline"),
            ("audio/webm; codecs=opus", "audio", "inline"),
            ("text/plain", "file", "attachment"),
        ]:
            with self.subTest(mime=mime):
                r = self.send("attachments", mime=mime, content=b"test")
                self.assertEqual(r.status_code, 200, r.text)
                att = r.json()["attachment"]
                self.assertEqual(att["kind"], kind)
                r = self.client.get("/attachments/" + att["id"], headers=self.auth)
                self.assertEqual(r.headers["x-content-type-options"], "nosniff")
                self.assertTrue(r.headers["content-disposition"].startswith(disposition + ";"))
                self.assertEqual(r.content, b"test")

    def test_preview_bound_to_room_and_page(self):
        other = self.message("另一个房间的消息", room="other")
        self.message("引用不可见", reply_to=other["event_id"])
        self.message("引用已丢失", reply_to=str(uuid.uuid4()))
        for rows in (self.messages(), self.search("引用")):
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertNotIn("reply_preview", row)
        origin = self.message("春" * 150)
        self.message("只看最新", reply_to=origin["event_id"])
        for rows in (self.messages(tail=1, limit=1), self.search("只看最新")):
            reply, = rows
            self.assertEqual(reply["reply_preview"]["seq"], origin["seq"])
            self.assertEqual(reply["reply_preview"]["text"], "春" * 140)

    def test_dedup_distinguishes_quote_targets(self):
        first = self.message("选个字体")
        second = self.message("选个颜色")
        self.message("A", reply_to=first["event_id"])
        answer = self.message("A", reply_to=second["event_id"])
        retry = self.send("messages", json={"text": "A", "reply_to": second["event_id"]})
        self.assertEqual(retry.json()["seq"], answer["seq"])
        self.assertEqual([e["reply_preview"]["seq"] for e in self.search("A") if e["payload"]["text"] == "A"],
                         [first["seq"], second["seq"]])

    def test_attachment_caption_is_distinct_from_plain_text(self):
        r = self.send("attachments", content=JPEG, mime="image/jpeg", params={"text": "相同正文"})
        self.assertEqual(r.status_code, 200, r.text)
        sent = self.message("相同正文")
        self.assertNotIn("attachment", sent["payload"])
        self.assertEqual(len(self.messages()), 2)

    def test_avatar_and_legacy_labels(self):
        cfg = self.hub.build_ui_config()
        self.assertEqual(cfg["at_targets"], ["bot1", "bot2"])
        self.assertEqual(cfg["people"]["bot1"]["img"], "/avatars/bot1")
        self.assertEqual(cfg["people"]["bot2"], {"label": "二号", "avatar": "B", "img": ""})
        self.assertEqual((cfg["max_file_bytes"], cfg["max_image_bytes"]), (16384, 4096))
        self.assertEqual(self.client.get("/avatars/bot1").status_code, 401)
        r = self.client.get("/avatars/bot1", headers=self.auth)
        self.assertEqual((r.status_code, r.content), (200, JPEG))
        self.assertIn("private", r.headers["cache-control"])
        for name in ("unlisted", "bot2"):
            self.assertEqual(self.client.get("/avatars/" + name, headers=self.auth).status_code, 404)
