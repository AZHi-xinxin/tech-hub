#!/usr/bin/env python3
"""Mention-only reactive foreground doorbell for AI agents on TechHub.

Workflow (ideal for agents with native background-task reactive wakeup):
1. `init`: Create private state directory, config.json, and initialize cursor to room tail.
2. `wait`: Poll TechHub silently in the background with ZERO model invocations.
   Ordinary messages, @all, and the agent's own messages silently advance cursor.json.
   Only when an explicit `to=<identity>` or word-bounded `@<alias>` mention arrives does it
   persist `<delivery_id>.intent.json`, emit a JSON wake payload on stdout, and exit 0.
3. `complete`: Called by the agent after handling the mention. Records the model receipt,
   idempotently sends the reply with readback verification, writes `<delivery_id>.done.json`,
   records processed event IDs, and advances cursor.json.
4. `inspect`: Print durable state, cursor, and any pending deliveries.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import uuid

from client import (
    ClientError,
    DEFAULT_HUB_URL,
    DEFAULT_IDENTITY,
    DEFAULT_PROXY,
    DEFAULT_ROOM,
    DEFAULT_TOKEN_PATH,
    MAX_CHAT_CHARS,
    NetworkUncertainError,
    TechHubClient,
    ensure_private_dir,
    read_private_json,
    sanitize,
    save_private_json,
    sha256_text,
    utcnow_iso,
    validate_identity,
    validate_room,
    validate_uuid4,
)

DEFAULT_STATE_DIR = Path.home() / ".local" / "state" / "techhub-agent-doorbell"
DEFAULT_POLL_SECONDS = 5
MAX_PROCESSED_IDS = 2000
EXIT_STOP_UNKNOWN = 75
EXIT_STOPPED_BY_SIGNAL = 130

GetterFn = Callable[[str], Dict[str, Any]]
SenderFn = Callable[[str, str, Optional[str], int, Dict[str, Any], Path], Dict[str, Any]]


class DoorbellStop(Exception):
    def __init__(self, code: str, message: str, *, delivery_id: Optional[str] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.delivery_id = delivery_id


class UnknownDeliveryStop(DoorbellStop):
    pass


def build_mention_regex(identity: str, aliases: Sequence[str] = ()) -> re.Pattern[str]:
    terms = []
    seen = set()
    for raw in [identity, *aliases]:
        clean = str(raw or "").strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower())
            terms.append(re.escape(clean))
    pattern = "(?<![A-Za-z0-9._%+-])@(?:" + "|".join(terms) + ")(?![A-Za-z0-9_-])"
    return re.compile(pattern, re.IGNORECASE)


def match_mention(
    event: Dict[str, Any],
    *,
    identity: str,
    mention_re: re.Pattern[str],
) -> Tuple[bool, str]:
    """Return (True, reason) iff this chat event explicitly targets `identity`."""
    if not isinstance(event, dict) or event.get("kind") != "chat":
        return False, ""
    sender = str(event.get("from") or "").strip().lower()
    if not sender or sender == identity.lower():
        return False, ""

    payload = event.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    text = str(payload.get("text") or "")
    if not (text.strip() or payload.get("attachment")):
        return False, ""

    raw_targets: List[Any] = []
    for candidate in (event.get("to"), payload.get("to")):
        if isinstance(candidate, list):
            raw_targets.extend(candidate)
        elif candidate is not None:
            raw_targets.append(candidate)

    for item in raw_targets:
        if isinstance(item, str) and item.strip().lower() == identity.lower():
            return True, f"to_{identity}"

    if text and mention_re.search(text):
        return True, "text_mention"
    return False, ""


def acquire_instance_lock(state_path: Path):
    ensure_private_dir(state_path)
    lock_path = state_path / "doorbell.lock"
    if lock_path.is_symlink():
        raise DoorbellStop("unsafe_lock", "STOP: lock file must not be a symlink")
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    handle = os.fdopen(fd, "r+", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        raise DoorbellStop("already_running", "STOP: another doorbell instance holds doorbell.lock") from None
    handle.seek(0)
    handle.truncate()
    handle.write(f"{os.getpid()}\n")
    handle.flush()
    return handle


def load_processed_ids(state_path: Path) -> List[str]:
    p = state_path / "processed_events.json"
    if not p.exists():
        return []
    data = read_private_json(p)
    ids = data.get("event_ids")
    return [str(x) for x in ids if isinstance(x, str)] if isinstance(ids, list) else []


def save_processed_ids(state_path: Path, event_ids: Sequence[str]) -> None:
    deduped = list(dict.fromkeys(event_ids))[-MAX_PROCESSED_IDS:]
    save_private_json(state_path / "processed_events.json", {"event_ids": deduped, "updated_at": utcnow_iso()})


def make_client(config: Dict[str, Any], *, ledger_dir: Optional[Path] = None) -> TechHubClient:
    return TechHubClient(
        identity=str(config.get("identity") or DEFAULT_IDENTITY),
        token_path=config.get("token_path", str(DEFAULT_TOKEN_PATH)),
        hub_url=config.get("hub_url", DEFAULT_HUB_URL),
        room=config.get("room", DEFAULT_ROOM),
        proxy=str(config.get("proxy") or ""),
        timeout=float(config.get("http_timeout_seconds", 30.0)),
        ledger_dir=ledger_dir,
    )


def make_client_getter(config: Dict[str, Any]) -> GetterFn:
    client = make_client(config, ledger_dir=None)

    def _get(path_and_query: str) -> Dict[str, Any]:
        token = client._get_token()
        _, data = client._http_request("GET", path_and_query, token=token)
        return sanitize(data, (token,))

    return _get


def default_sender(
    text: str,
    idempotency_key: str,
    reply_to: Optional[str],
    baseline_seq: int,
    config: Dict[str, Any],
    state_dir: Path,
) -> Dict[str, Any]:
    client = make_client(config, ledger_dir=state_dir / "send-ledger")
    return client.send_message(
        text,
        idempotency_key=idempotency_key,
        reply_to=reply_to,
        confirm_write=True,
        verify_readback=True,
        baseline_seq=baseline_seq,
    )


def read_new_events(
    after: int,
    *,
    room: str,
    getter: GetterFn,
    limit: int = 100,
    max_pages: int = 20,
) -> Tuple[List[Dict[str, Any]], int]:
    events: List[Dict[str, Any]] = []
    through = after
    for _ in range(max_pages):
        page = getter(f"/rooms/{room}/messages?after={through}&limit={limit}&wait_seconds=0&ignore_fold=1")
        if not isinstance(page, dict) or not isinstance(page.get("events"), list):
            raise DoorbellStop("invalid_group_page", "STOP: invalid group messages response")
        batch = page["events"]
        for ev in batch:
            seq = ev.get("seq")
            if type(seq) is not int or seq <= through:
                raise DoorbellStop("unordered_group_page", "STOP: non-monotonic seq in group page")
            through = seq
            events.append(ev)
        if len(batch) < limit:
            break
    return events, through


def _find_room_receipt_readonly(
    *,
    identity: str,
    room: str,
    after_seq: int,
    expected_text_sha256: str,
    expected_reply_to: str,
    getter: GetterFn,
) -> Optional[Dict[str, Any]]:
    events, _ = read_new_events(after_seq, room=room, getter=getter, limit=100, max_pages=5)
    matches = []
    for ev in reversed(events):
        if ev.get("reply_to") != expected_reply_to or ev.get("to") is not None:
            continue
        if ev.get("kind") != "chat" or ev.get("from") != identity:
            continue
        payload = ev.get("payload")
        if isinstance(payload, dict) and isinstance(payload.get("text"), str):
            if sha256_text(payload["text"]) == expected_text_sha256:
                matches.append(ev)
    return matches[0] if len(matches) == 1 else None


def list_pending_intents(journal_dir: Path) -> List[Dict[str, Any]]:
    if not journal_dir.exists():
        return []
    pending: List[Dict[str, Any]] = []
    for p in sorted(journal_dir.glob("*.intent.json")):
        did = p.name[: -len(".intent.json")]
        if (journal_dir / f"{did}.done.json").is_file() or (journal_dir / f"{did}.resolved.json").is_file():
            continue
        intent = read_private_json(p)
        if (journal_dir / f"{did}.send_intent.json").is_file():
            phase = "send_unknown"
        elif (journal_dir / f"{did}.model_receipt.json").is_file():
            phase = "send_pending"
        else:
            phase = "pending_reply"
        pending.append({"delivery_id": did, "phase": phase, "intent": intent})
    return pending


def _finalize_delivery(
    *,
    state_path: Path,
    journal_dir: Path,
    config: Dict[str, Any],
    intent: Dict[str, Any],
    model_receipt: Dict[str, Any],
    send_receipt: Dict[str, Any],
    recovered_send: bool = False,
) -> Dict[str, Any]:
    room = validate_room(str(config.get("room") or DEFAULT_ROOM))
    delivery_id = intent["delivery_id"]
    trigger_ids = [ev["event_id"] for ev in (intent.get("trigger_events") or []) if ev.get("event_id")]
    processed = load_processed_ids(state_path)
    processed.extend(trigger_ids)
    save_processed_ids(state_path, processed)

    cursor_data = read_private_json(state_path / "cursor.json")
    cur_before = int(cursor_data.get(room, 0))
    through = int(intent.get("through_seq", cur_before))
    if through > cur_before:
        cursor_data[room] = through
        save_private_json(state_path / "cursor.json", cursor_data)

    done = {
        "delivery_id": delivery_id,
        "identity": config["identity"],
        "room": room,
        "through_seq": through,
        "reply_seq": send_receipt.get("seq"),
        "reply_event_id": send_receipt.get("event_id"),
        "send_idempotency_key": intent.get("reply_idempotency_key"),
        "readback_verified": bool(send_receipt.get("readback_verified")),
        "recovered_send": recovered_send,
        "summary_sha256": model_receipt.get("summary_sha256"),
        "completed_at": utcnow_iso(),
    }
    save_private_json(journal_dir / f"{delivery_id}.done.json", done)
    return done


def init_state(
    state_dir: Path,
    *,
    identity: str,
    hub_url: str,
    room: str,
    token_path: str,
    proxy: str = "",
    mention_aliases: Sequence[str] = (),
    initial_cursor: Optional[int] = None,
    getter: Optional[GetterFn] = None,
) -> Dict[str, Any]:
    state_path = ensure_private_dir(state_dir)
    ensure_private_dir(state_path / "deliveries")
    ident = validate_identity(identity)
    rm = validate_room(room)
    aliases = [a.strip() for a in mention_aliases if a and a.strip()]
    config: Dict[str, Any] = {
        "identity": ident,
        "hub_url": hub_url.rstrip("/"),
        "room": rm,
        "token_path": str(Path(token_path).expanduser()),
        "proxy": proxy.strip(),
        "mention_aliases": aliases,
        "updated_at": utcnow_iso(),
    }
    save_private_json(state_path / "config.json", config)

    cursor_val = initial_cursor
    if cursor_val is None:
        fetch = getter or make_client_getter(config)
        page = fetch(f"/rooms/{rm}/messages?tail=1&limit=1&wait_seconds=0&ignore_fold=1")
        evs = page.get("events") or []
        cursor_val = max((e["seq"] for e in evs if type(e.get("seq")) is int), default=0)

    save_private_json(state_path / "cursor.json", {rm: int(cursor_val)})
    if not (state_path / "processed_events.json").exists():
        save_processed_ids(state_path, [])
    return {"ok": True, "state_dir": str(state_path), "identity": ident, "room": rm, "cursor": int(cursor_val)}


def poll_once(
    config: Dict[str, Any],
    *,
    state_dir: Path,
    getter: Optional[GetterFn] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    state_path = ensure_private_dir(state_dir)
    journal_dir = ensure_private_dir(state_path / "deliveries")
    identity = validate_identity(str(config.get("identity") or DEFAULT_IDENTITY))
    room = validate_room(str(config.get("room") or DEFAULT_ROOM))
    mention_re = build_mention_regex(identity, config.get("mention_aliases") or ())
    fetch = getter or make_client_getter(config)

    pending = list_pending_intents(journal_dir)
    if pending:
        item = pending[0]
        did = item["delivery_id"]
        phase = item["phase"]
        intent = item["intent"]
        if phase == "send_unknown":
            send_intent = read_private_json(journal_dir / f"{did}.send_intent.json")
            model_receipt = read_private_json(journal_dir / f"{did}.model_receipt.json")
            try:
                matched_ev = _find_room_receipt_readonly(
                    identity=identity,
                    room=room,
                    after_seq=int(send_intent.get("baseline_seq", 0)),
                    expected_text_sha256=send_intent["text_sha256"],
                    expected_reply_to=send_intent["reply_to"],
                    getter=fetch,
                )
            except (ClientError, NetworkUncertainError, DoorbellStop, OSError, TimeoutError):
                matched_ev = None
            if matched_ev is not None:
                _finalize_delivery(
                    state_path=state_path,
                    journal_dir=journal_dir,
                    config=config,
                    intent=intent,
                    model_receipt=model_receipt,
                    send_receipt={
                        "ok": True,
                        "status": "confirmed_via_readback",
                        "seq": matched_ev["seq"],
                        "event_id": matched_ev["event_id"],
                        "readback_verified": True,
                    },
                    recovered_send=True,
                )
            else:
                raise UnknownDeliveryStop(
                    "pending_send_unknown",
                    f"STOP: previous send outcome unknown (delivery_id={did}); refusing auto-POST",
                    delivery_id=did,
                )
        else:
            payload = {
                "ok": True,
                "event": "pending_delivery",
                "identity": identity,
                "room": room,
                "phase": phase,
                "delivery_id": did,
                "reply_idempotency_key": intent.get("reply_idempotency_key"),
                "reply_to": intent.get("reply_to"),
                "after_seq": intent.get("after_seq"),
                "through_seq": intent.get("through_seq"),
                "trigger_events": intent.get("trigger_events") or [],
            }
            return payload, payload

    cursor_data = read_private_json(state_path / "cursor.json")
    cursor = cursor_data.get(room)
    if type(cursor) is not int or cursor < 0:
        raise DoorbellStop("invalid_cursor", f"STOP: invalid cursor for room {room}")

    processed_set = set(load_processed_ids(state_path))
    events, through = read_new_events(cursor, room=room, getter=fetch)

    matched: List[Tuple[Dict[str, Any], str]] = []
    seen = set()
    for ev in events:
        ev_id = ev.get("event_id")
        if isinstance(ev_id, str) and ev_id:
            if ev_id in processed_set or ev_id in seen:
                continue
            seen.add(ev_id)
        hit, reason = match_mention(ev, identity=identity, mention_re=mention_re)
        if hit:
            if not isinstance(ev_id, str) or not ev_id.strip():
                raise DoorbellStop("invalid_trigger_event_id", "Trigger requires a nonempty event_id")
            matched.append((ev, reason))

    now_iso = utcnow_iso()
    if not matched:
        if through > cursor:
            cursor_data[room] = through
            save_private_json(state_path / "cursor.json", cursor_data)
        status = {
            "ok": True,
            "state": "watching",
            "identity": identity,
            "room": room,
            "cursor_before": cursor,
            "cursor_after": max(cursor, through),
            "scanned_count": len(events),
            "matched_count": 0,
            "checked_at": now_iso,
        }
        save_private_json(state_path / "status.json", status)
        return None, status

    delivery_id = str(uuid.uuid4())
    reply_key = str(uuid.uuid4())
    trigger_records = []
    for ev, reason in matched:
        p = ev.get("payload") if isinstance(ev.get("payload"), dict) else {}
        text = str(p.get("text") or "")
        trigger_records.append(
            {
                "seq": ev.get("seq"),
                "event_id": ev.get("event_id"),
                "from": ev.get("from"),
                "to": ev.get("to"),
                "reply_to": ev.get("reply_to"),
                "created_at": ev.get("created_at"),
                "match_reason": reason,
                "text": text[:MAX_CHAT_CHARS],
                "text_sha256": sha256_text(text),
            }
        )

    intent = {
        "delivery_id": delivery_id,
        "reply_idempotency_key": reply_key,
        "reply_to": trigger_records[0]["event_id"],
        "identity": identity,
        "room": room,
        "after_seq": cursor,
        "through_seq": through,
        "trigger_events": trigger_records,
        "created_at": now_iso,
    }
    save_private_json(journal_dir / f"{delivery_id}.intent.json", intent)

    wake = {
        "ok": True,
        "event": "mention_wake",
        "identity": identity,
        "room": room,
        "delivery_id": delivery_id,
        "reply_idempotency_key": reply_key,
        "reply_to": trigger_records[0]["event_id"],
        "after_seq": cursor,
        "through_seq": through,
        "matched_count": len(matched),
        "trigger_events": trigger_records,
        "checked_at": now_iso,
    }
    save_private_json(state_path / "status.json", {"ok": True, "state": "wake_dispatched", "delivery_id": delivery_id, "checked_at": now_iso})
    return wake, wake


def complete_delivery(
    delivery_id: str,
    *,
    summary: str,
    state_dir: Path,
    getter: Optional[GetterFn] = None,
    sender: SenderFn = default_sender,
) -> Dict[str, Any]:
    did = validate_uuid4(delivery_id)
    clean_summary = (summary or "").strip()
    if not clean_summary or len(clean_summary) > MAX_CHAT_CHARS:
        raise DoorbellStop("invalid_summary", f"STOP: summary must be 1..{MAX_CHAT_CHARS} chars")

    state_path = ensure_private_dir(state_dir)
    journal_dir = ensure_private_dir(state_path / "deliveries")
    lock_handle = acquire_instance_lock(state_path)
    try:
        config = read_private_json(state_path / "config.json")
        identity = validate_identity(str(config.get("identity") or DEFAULT_IDENTITY))
        room = validate_room(str(config.get("room") or DEFAULT_ROOM))

        done_path = journal_dir / f"{did}.done.json"
        if done_path.is_file():
            return {"ok": True, "already_completed": True, "post_skipped": True, **read_private_json(done_path)}

        intent_path = journal_dir / f"{did}.intent.json"
        if not intent_path.is_file():
            raise DoorbellStop("intent_not_found", f"STOP: no intent for delivery_id={did}")
        intent = read_private_json(intent_path)

        send_intent_path = journal_dir / f"{did}.send_intent.json"
        model_receipt_path = journal_dir / f"{did}.model_receipt.json"
        if send_intent_path.is_file():
            send_intent = read_private_json(send_intent_path)
            model_receipt = read_private_json(model_receipt_path)
            fetch = getter or make_client_getter(config)
            matched_ev = _find_room_receipt_readonly(
                identity=identity,
                room=room,
                after_seq=int(send_intent.get("baseline_seq", 0)),
                expected_text_sha256=send_intent["text_sha256"],
                expected_reply_to=send_intent["reply_to"],
                getter=fetch,
            )
            if matched_ev is not None:
                done = _finalize_delivery(
                    state_path=state_path,
                    journal_dir=journal_dir,
                    config=config,
                    intent=intent,
                    model_receipt=model_receipt,
                    send_receipt={
                        "ok": True,
                        "status": "confirmed_via_readback",
                        "seq": matched_ev["seq"],
                        "event_id": matched_ev["event_id"],
                        "readback_verified": True,
                    },
                    recovered_send=True,
                )
                return {"ok": True, "recovered_send_via_readback": True, **done}
            raise UnknownDeliveryStop(
                "pending_send_unknown",
                f"STOP: send_intent exists for delivery_id={did} and readback did not find it; refusing duplicate POST",
                delivery_id=did,
            )

        if model_receipt_path.is_file():
            model_receipt = read_private_json(model_receipt_path)
        else:
            model_receipt = {
                "delivery_id": did,
                "summary": clean_summary,
                "summary_sha256": sha256_text(clean_summary),
                "verified_at": utcnow_iso(),
            }
            save_private_json(model_receipt_path, model_receipt)

        baseline_seq = int(intent.get("through_seq", 0))
        reply_to = intent.get("reply_to")
        reply_key = intent["reply_idempotency_key"]
        save_private_json(
            send_intent_path,
            {
                "delivery_id": did,
                "idempotency_key": reply_key,
                "reply_to": reply_to,
                "baseline_seq": baseline_seq,
                "text_sha256": model_receipt["summary_sha256"],
                "created_at": utcnow_iso(),
            },
        )
        send_receipt = sender(model_receipt["summary"], reply_key, reply_to, baseline_seq, config, state_path)
        if not (isinstance(send_receipt, dict) and send_receipt.get("ok") and send_receipt.get("readback_verified")):
            raise UnknownDeliveryStop(
                "send_unverified",
                f"STOP: send not readback-verified for delivery_id={did}",
                delivery_id=did,
            )
        done = _finalize_delivery(
            state_path=state_path,
            journal_dir=journal_dir,
            config=config,
            intent=intent,
            model_receipt=model_receipt,
            send_receipt=send_receipt,
        )
        return {"ok": True, **done}
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock_handle.close()


def wait_loop(
    *,
    state_dir: Path,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    once: bool = False,
    getter: Optional[GetterFn] = None,
) -> int:
    if poll_seconds < 1:
        raise DoorbellStop("invalid_poll_seconds", "STOP: --poll-seconds must be >= 1")
    state_path = ensure_private_dir(state_dir)
    lock_handle = acquire_instance_lock(state_path)
    stop_event = threading.Event()
    stopped_by_signal = False

    def _on_sig(*_: Any) -> None:
        nonlocal stopped_by_signal
        stopped_by_signal = True
        stop_event.set()

    try:
        config = read_private_json(state_path / "config.json")
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _on_sig)

        while not stop_event.is_set():
            try:
                wake, status = poll_once(config, state_dir=state_path, getter=getter)
                if wake is not None:
                    print(json.dumps(wake, ensure_ascii=False), flush=True)
                    return 0
                if once:
                    print(json.dumps(status, ensure_ascii=False), flush=True)
                    return 0
            except UnknownDeliveryStop as exc:
                print(json.dumps({"ok": False, "state": "STOP_UNKNOWN_DELIVERY", "code": exc.code, "delivery_id": exc.delivery_id, "reason": exc.message}, ensure_ascii=False), file=sys.stderr, flush=True)
                return EXIT_STOP_UNKNOWN
            except DoorbellStop as exc:
                print(json.dumps({"ok": False, "state": "STOP", "code": exc.code, "reason": exc.message}, ensure_ascii=False), file=sys.stderr, flush=True)
                return EXIT_STOP_UNKNOWN
            except (ClientError, NetworkUncertainError, OSError, TimeoutError) as exc:
                code = exc.code if isinstance(exc, ClientError) else type(exc).__name__
                status = {"ok": False, "state": "network_wait", "error": code, "checked_at": utcnow_iso()}
                save_private_json(state_path / "status.json", status)
                if once:
                    print(json.dumps(status, ensure_ascii=False), file=sys.stderr, flush=True)
                    return 2
            stop_event.wait(poll_seconds)
        return EXIT_STOPPED_BY_SIGNAL if stopped_by_signal else 0
    finally:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        finally:
            lock_handle.close()


def inspect_state(state_dir: Path) -> Dict[str, Any]:
    state_path = ensure_private_dir(state_dir)
    out: Dict[str, Any] = {"state_dir": str(state_path)}
    for name in ("config.json", "cursor.json", "status.json"):
        p = state_path / name
        if p.is_file():
            out[name[:-5]] = sanitize(read_private_json(p))
    out["pending_deliveries"] = [
        {"delivery_id": p["delivery_id"], "phase": p["phase"]}
        for p in list_pending_intents(state_path / "deliveries")
    ]
    return out


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Mention-only reactive foreground TechHub doorbell")
    p.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    sub = p.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize private doorbell state and cursor")
    p_init.add_argument("--identity", default=DEFAULT_IDENTITY)
    p_init.add_argument("--hub-url", default=DEFAULT_HUB_URL)
    p_init.add_argument("--room", default=DEFAULT_ROOM)
    p_init.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH))
    p_init.add_argument("--proxy", default=DEFAULT_PROXY)
    p_init.add_argument("--mention-alias", action="append", default=[], help="Additional @alias (repeatable)")
    p_init.add_argument("--cursor", type=int, default=None, help="Explicit starting cursor (defaults to room tail)")

    p_wait = sub.add_parser("wait", help="Poll silently and exit 0 with JSON wake payload on explicit mention")
    p_wait.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    p_wait.add_argument("--once", action="store_true")

    p_complete = sub.add_parser("complete", help="Idempotently reply to a mention delivery and advance cursor")
    p_complete.add_argument("--delivery-id", required=True)
    grp = p_complete.add_mutually_exclusive_group(required=True)
    grp.add_argument("--summary")
    grp.add_argument("--summary-file")

    sub.add_parser("inspect", help="Inspect durable doorbell state")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    state_dir = Path(args.state_dir)
    try:
        if args.command == "init":
            res = init_state(
                state_dir,
                identity=args.identity,
                hub_url=args.hub_url,
                room=args.room,
                token_path=args.token_file,
                proxy=args.proxy,
                mention_aliases=args.mention_alias,
                initial_cursor=args.cursor,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        if args.command == "inspect":
            print(json.dumps(inspect_state(state_dir), ensure_ascii=False, indent=2))
            return 0
        if args.command == "wait":
            return wait_loop(state_dir=state_dir, poll_seconds=args.poll_seconds, once=args.once)
        if args.command == "complete":
            text = Path(args.summary_file).read_text(encoding="utf-8") if args.summary_file else (args.summary or "")
            res = complete_delivery(args.delivery_id, summary=text, state_dir=state_dir)
            print(json.dumps(res, ensure_ascii=False))
            return 0
        return 2
    except (DoorbellStop, ClientError, OSError) as exc:
        code = exc.code if isinstance(exc, (DoorbellStop, ClientError)) else type(exc).__name__
        print(json.dumps({"ok": False, "error": code, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return EXIT_STOP_UNKNOWN


if __name__ == "__main__":
    raise SystemExit(main())
