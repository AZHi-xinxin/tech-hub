"""Offline board routes. Install FastAPI's TestClient dependencies to run."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import tempfile
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

if __package__:
    from .test_hub import _load_hub
else:
    from test_hub import _load_hub


class BoardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hub = _load_hub(Path(self.tmp.name), {
            "TECH_HUB_IDENTITIES": "human,bot1,bot2,bot3",
            "TECH_HUB_LABELS": "bot1=一号:A,bot2=二号:B",
            "BOT1_TOKEN": "synthetic-bot1-token",
        })
        self.client = TestClient(self.hub.app)
        self.addCleanup(self.client.close)
        self.human = {"Authorization": "Bearer synthetic-human-token"}
        self.agent = {"Authorization": "Bearer synthetic-bot1-token"}

    def create(self, **fields):
        response = self.client.post("/board", headers=self.human, json={"title": "验证预览", **fields})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()["item"]

    def list_items(self, **params):
        response = self.client.get("/board", headers=self.agent, params=params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def events(self):
        with closing(self.hub.conn()) as db:
            return [self.hub.event_api(r) for r in db.execute("SELECT * FROM events WHERE kind='chat' ORDER BY seq")]

    def test_login_and_csrf(self):
        self.assertEqual(self.client.get("/board").status_code, 401)
        response = self.client.post("/ui/login", json={"token": "synthetic-human-token"}, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.client.get("/board").status_code, 200)
        self.assertEqual(self.client.post("/board", json={"title": "A"}).status_code, 403)
        headers = {"X-Requested-With": "XMLHttpRequest"}
        self.assertEqual(self.client.post("/board", json={"title": "A"}, headers=headers).status_code, 201)
        self.assertEqual(self.client.patch("/board/1", json={"title": "B"}).status_code, 403)
        self.assertEqual(self.client.delete("/board/1").status_code, 403)

    def test_schema_reopen_and_defaults(self):
        first = self.create()
        self.assertEqual((first["owner"], first["source"], first["project"]), ("unassigned", "human", "techhub"))
        response = self.client.post("/board", headers=self.agent, json={"title": "B"})
        self.assertEqual(response.status_code, 201)
        second = response.json()["item"]
        self.assertEqual((second["owner"], second["created_by"], second["source"]), ("bot1", "bot1", "internal"))
        self.hub.init_db()
        self.assertEqual(self.list_items()["items"], [second, first])

    def test_limits_and_redaction(self):
        for fields in ({"title": ""}, {"title": "a" * 201}, {"owner": "missing"}, {"status": []},
                       {"summary": "a" * 2001}, {"options": [{}]}, {"options": [{"label": "B"}] * 7},
                       {"project": "invalid"}, {"source": "invalid"}, {"dedup_key": " "}):
            with self.subTest(fields=fields):
                response = self.client.post("/board", headers=self.agent, json={"title": "A", **fields})
                self.assertEqual(response.status_code, 400)
        self.assertEqual(self.list_items()["items"], [])
        item = self.create(summary="synthetic-human-token", options=[{"label": "synthetic-bot1-token"}])
        self.assertNotIn("synthetic", str(item))

    def test_search_counts_priority_and_filters(self):
        active = self.create(source="issue", project="backend", progress_note="PDF 100%")
        closed = self.create(source="mail", status="done")
        need = self.create(source="wish", status="need_decision")
        result = self.list_items(limit=1)
        self.assertEqual(result["items"], [need])
        self.assertEqual(result["counts"], {"active": 1, "need_decision": 1, "done": 1, "total": 3})
        self.assertEqual(self.list_items(q="pdf 100%")["items"], [active])
        self.assertEqual(self.list_items(source="mail_issue")["items"], [active, closed])
        self.assertEqual(self.list_items(status="active", project="backend")["items"], [active])
        self.assertEqual(self.list_items(status="closed")["items"], [closed])

    def test_upsert_preserves_omitted_fields_and_owner(self):
        self.create(dedup_key="ref-1", owner="bot2", summary="A", project="frontend")
        result = self.client.post("/board", headers=self.agent, json={"title": "B", "dedup_key": "ref-1"})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(result.json()["created"])
        item, = self.list_items()["items"]
        self.assertEqual((item["owner"], item["project"], item["summary"]), ("bot2", "frontend", "A"))
        result = self.client.patch("/board/1", headers=self.agent, json={"progress_note": "working"})
        self.assertEqual(result.json()["item"]["progress_note"], "working")

    def test_only_human_can_decide_or_delete(self):
        self.create(status="need_decision", dedup_key="x")
        for method, path, body in (
            ("POST", "/board/1/decide", {"note": "yes"}),
            ("PATCH", "/board/1", {"decision_text": "yes"}),
            ("PATCH", "/board/1", {"status": "done"}),
            ("POST", "/board", {"title": "B", "dedup_key": "x", "status": "done"}),
            ("DELETE", "/board/1", None),
        ):
            result = self.client.request(method, path, json=body, headers=self.agent)
            self.assertEqual(result.status_code, 403, result.text)
        self.assertFalse(self.events())
        self.assertEqual(self.client.delete("/board/1", headers=self.human).status_code, 200)
        self.assertEqual(self.client.delete("/board/1", headers=self.human).status_code, 404)

    def test_decision_replay_and_owner_labels(self):
        self.create(status="need_decision", owner="both", options=[{"label": "周五"}])
        path = "/board/1/decide"
        headers = {**self.human, "Idempotency-Key": str(uuid.uuid4())}
        body = {"option_key": "A", "note": "下午"}
        first = self.client.post(path, headers=headers, json=body)
        repeat = self.client.post(path, headers=headers, json=body)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json(), repeat.json())
        self.assertEqual(first.json()["item"]["decision_text"], "周五（备注：下午）")
        self.assertEqual(self.client.post(path, headers=self.human, json=body).status_code, 409)
        events = self.events()
        self.assertEqual([e["to"] for e in events], ["bot1", "bot2"])
        self.assertEqual(events[-1]["seq"], first.json()["notified_seq"])
        self.assertIn("@一号 @二号", events[0]["payload"]["text"])

    def test_quiet_decisions(self):
        for owner, body, status in (
            ("human", {"note": "ok"}, "in_progress"),
            ("unassigned", {"option_key": "custom", "note": "ok"}, "in_progress"),
            ("bot2", {"notify_chat": False, "note": "ok"}, "in_progress"),
            ("bot1", {"option_key": "defer"}, "deferred"),
            ("bot3", {"option_key": "reject"}, "rejected"),
        ):
            item = self.create(status="need_decision", owner=owner)
            result = self.client.post(f"/board/{item['id']}/decide", headers=self.human, json=body)
            self.assertEqual(result.status_code, 200)
            self.assertIsNone(result.json()["notified_seq"])
            self.assertEqual(result.json()["item"]["status"], status)
        self.assertFalse(self.events())

    def test_single_recipient_and_option_check(self):
        self.create(status="need_decision", owner="bot3")
        path = "/board/1/decide"
        for payload in ({"option_key": "missing"}, {"option_key": "custom"}, {"note": "ok", "notify_chat": "false"}):
            self.assertEqual(self.client.post(path, headers=self.human, json=payload).status_code, 400)
        result = self.client.post(path, headers=self.human, json={"note": "ok"})
        self.assertEqual(result.status_code, 200)
        event, = self.events()
        self.assertEqual(event["to"], "bot3")
        self.assertEqual(event["payload"]["to"], ["bot3"])

    def test_same_key_concurrent_write(self):
        headers = {**self.human, "Idempotency-Key": str(uuid.uuid4())}
        def create(_):
            return self.client.post("/board", headers=headers, json={"title": "X"})
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(create, range(8)))
        self.assertTrue(all(r.status_code == 201 and r.json() == results[0].json() for r in results))
        self.assertEqual(len(self.list_items()["items"]), 1)

    def test_atomic_failure_and_retry(self):
        self.create(status="need_decision", owner="both")
        headers = {**self.human, "Idempotency-Key": str(uuid.uuid4())}
        original = self.hub.create_event
        def fail_second(*args, **kwargs):
            if kwargs["to_"] == "bot2":
                raise RuntimeError("simulated delivery failure")
            return original(*args, **kwargs)
        with patch.object(self.hub, "create_event", fail_second):
            with self.assertRaisesRegex(RuntimeError, "simulated delivery failure"):
                self.client.post("/board/1/decide", headers=headers, json={"note": "ok"})
        self.assertEqual(self.list_items()["items"][0]["status"], "need_decision")
        self.assertFalse(self.events())
        result = self.client.post("/board/1/decide", headers=headers, json={"note": "ok"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(self.events()), 2)


if __name__ == "__main__":
    unittest.main()
