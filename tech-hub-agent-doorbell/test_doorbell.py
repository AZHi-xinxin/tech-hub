"""Offline unit tests for tech-hub-agent-doorbell (client ledger + mention doorbell)."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import client as th_client  # noqa: E402
import doorbell as th_doorbell  # noqa: E402


class ClientLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.token_file = self.root / "agent.token"
        self.token_file.write_text("synthetic-agent-secret-token\n", encoding="utf-8")
        self.token_file.chmod(0o600)
        self.ledger = self.root / "ledger"
        self.events = []
        self.post_calls = 0

    def tearDown(self):
        self.tmp.cleanup()

    def _make_transport(self, *, fail_post_after_landing=False):
        def transport(method, url, headers, body_bytes, timeout):
            if method == "GET":
                if "tail=1" in url:
                    return 200, {"events": self.events[-1:]}
                after = 0
                if "after=" in url:
                    after = int(url.split("after=")[1].split("&")[0])
                return 200, {"events": [e for e in self.events if e["seq"] > after]}
            if method == "POST":
                self.post_calls += 1
                body = json.loads(body_bytes.decode("utf-8"))
                seq = len(self.events) + 1
                ev = {
                    "seq": seq,
                    "event_id": f"ev-{seq}",
                    "kind": "chat",
                    "from": "agy",
                    "to": body.get("to") if isinstance(body.get("to"), str) else None,
                    "reply_to": body.get("reply_to"),
                    "payload": {"text": body["text"]},
                    "created_at": "2026-12-10T00:00:00.000+00:00",
                }
                self.events.append(ev)
                if fail_post_after_landing:
                    raise th_client.NetworkUncertainError("timeout_after_write")
                return 201, ev
            raise AssertionError(method)

        return transport

    def test_send_readback_and_local_receipt_replay(self):
        c = th_client.TechHubClient(
            identity="agy",
            token_path=self.token_file,
            hub_url="http://127.0.0.1:8791",
            ledger_dir=self.ledger,
            transport=self._make_transport(),
        )
        key = str(uuid.uuid4())
        r1 = c.send_message("hello team", idempotency_key=key, confirm_write=True)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["readback_verified"])
        self.assertEqual(self.post_calls, 1)

        # Replay same key + same payload -> zero POSTs
        r2 = c.send_message("hello team", idempotency_key=key, confirm_write=True)
        self.assertTrue(r2["reused_local_receipt"])
        self.assertEqual(self.post_calls, 1)

        # Same key + different payload -> refused before POST
        with self.assertRaises(th_client.ClientError) as err:
            c.send_message("different text", idempotency_key=key, confirm_write=True)
        self.assertEqual(err.exception.code, "idempotency_key_payload_mismatch")
        self.assertEqual(self.post_calls, 1)

    def test_uncertain_post_recovers_via_readonly_without_retry(self):
        c = th_client.TechHubClient(
            identity="agy",
            token_path=self.token_file,
            hub_url="http://127.0.0.1:8791",
            ledger_dir=self.ledger,
            transport=self._make_transport(fail_post_after_landing=True),
        )
        key = str(uuid.uuid4())
        r = c.send_message("status update", idempotency_key=key, reply_to="ev-0", confirm_write=True)
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "confirmed_via_readback")
        self.assertFalse(r["automatic_retry"])
        self.assertEqual(self.post_calls, 1)

    def test_security_guards(self):
        c = th_client.TechHubClient(
            identity="agy",
            token_path=self.token_file,
            hub_url="http://127.0.0.1:8791",
            ledger_dir=self.ledger,
            transport=self._make_transport(),
        )
        with self.assertRaises(th_client.ClientError) as err:
            c.send_message("leaking synthetic-agent-secret-token here", idempotency_key=str(uuid.uuid4()), confirm_write=True)
        self.assertEqual(err.exception.code, "credential_in_message_refused")

        self.token_file.chmod(0o644)
        with self.assertRaises(th_client.ClientError) as err2:
            c.read_tail()
        self.assertEqual(err2.exception.code, "unsafe_token_permissions")


class DoorbellTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.token_file = self.root / "agy.token"
        self.token_file.write_text("synthetic-token\n", encoding="utf-8")
        self.token_file.chmod(0o600)

    def tearDown(self):
        self.tmp.cleanup()

    def test_mention_boundary_matching(self):
        mention_re = th_doorbell.build_mention_regex("agy", ["antigravity", "assistant"])
        cases = [
            ({"kind": "chat", "from": "human", "to": "agy", "payload": {"text": "hi"}}, True),
            ({"kind": "chat", "from": "human", "to": None, "payload": {"text": "请@AGY核对"}}, True),
            ({"kind": "chat", "from": "human", "to": None, "payload": {"text": "(@Antigravity) check"}}, True),
            ({"kind": "chat", "from": "human", "to": None, "payload": {"text": "email foo@agy.com"}}, False),
            ({"kind": "chat", "from": "human", "to": None, "payload": {"text": "ping @agybot"}}, False),
            ({"kind": "chat", "from": "human", "to": None, "payload": {"text": "@all everyone"}}, False),
            ({"kind": "chat", "from": "agy", "to": "agy", "payload": {"text": "@agy self"}}, False),
        ]
        for ev, expected in cases:
            hit, _ = th_doorbell.match_mention(ev, identity="agy", mention_re=mention_re)
            self.assertEqual(hit, expected, msg=f"failed on {ev}")

    def test_wait_complete_and_cursor_lifecycle(self):
        events = [
            {"seq": 10, "event_id": "e10", "kind": "chat", "from": "human", "to": None, "payload": {"text": "normal chat"}},
        ]

        def getter(path):
            if "tail=1" in path:
                return {"events": events[-1:]}
            after = int(path.split("after=")[1].split("&")[0])
            return {"events": [e for e in events if e["seq"] > after]}

        th_doorbell.init_state(
            self.state,
            identity="agy",
            hub_url="http://127.0.0.1:8791",
            room="general",
            token_path=str(self.token_file),
            mention_aliases=["antigravity"],
            initial_cursor=9,
            getter=getter,
        )
        cfg = th_client.read_private_json(self.state / "config.json")

        # 1. Ordinary chat advances cursor silently with zero wake
        wake, status = th_doorbell.poll_once(cfg, state_dir=self.state, getter=getter)
        self.assertIsNone(wake)
        self.assertEqual(status["cursor_after"], 10)

        # 2. Explicit mention creates wake intent and holds cursor at 10 until complete
        events.append(
            {"seq": 11, "event_id": "e11", "kind": "chat", "from": "human", "to": None, "payload": {"text": "请@agy看下"}}
        )
        wake2, _ = th_doorbell.poll_once(cfg, state_dir=self.state, getter=getter)
        self.assertIsNotNone(wake2)
        self.assertEqual(wake2["event"], "mention_wake")
        self.assertEqual(th_client.read_private_json(self.state / "cursor.json")["general"], 10)

        # 3. Complete sends reply, verifies readback, advances cursor to 11
        sent = []

        def fake_sender(text, key, reply_to, baseline_seq, config, state_dir):
            sent.append((text, key, reply_to))
            return {"ok": True, "seq": 12, "event_id": "e12", "readback_verified": True}

        done = th_doorbell.complete_delivery(
            wake2["delivery_id"],
            summary="已查完，一切正常",
            state_dir=self.state,
            getter=getter,
            sender=fake_sender,
        )
        self.assertTrue(done["ok"])
        self.assertEqual(len(sent), 1)
        self.assertEqual(th_client.read_private_json(self.state / "cursor.json")["general"], 11)

        # 4. Re-completing same delivery_id skips POST cleanly
        done2 = th_doorbell.complete_delivery(
            wake2["delivery_id"],
            summary="已查完，一切正常",
            state_dir=self.state,
            getter=getter,
            sender=fake_sender,
        )
        self.assertTrue(done2["already_completed"])
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
