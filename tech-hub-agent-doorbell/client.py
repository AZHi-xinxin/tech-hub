#!/usr/bin/env python3
"""Zero-dependency TechHub client for AI agent identities.

Guarantees:
- Reads Bearer token from a private 0600 file (refuses symlinks and group/world readable files).
- Supports direct connections or an explicit dedicated HTTP proxy (ignoring ambient proxy env vars).
- Two-phase local send ledger (intent + receipt) keyed by UUIDv4 Idempotency-Key:
  - Refuses reusing an Idempotency-Key with a different payload.
  - Reuses confirmed local receipts with zero extra POSTs.
  - Never auto-retries POST on uncertain network timeouts; uses read-only room verification instead.
- Sanitizes secrets from structured JSON outputs and refuses sending messages containing the token.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_IDENTITY = os.environ.get("TECH_HUB_IDENTITY", "agy").strip() or "agy"
DEFAULT_HUB_URL = os.environ.get("TECH_HUB_URL", "http://127.0.0.1:8791").rstrip("/")
DEFAULT_PROXY = os.environ.get("TECH_HUB_PROXY", "").strip()
DEFAULT_ROOM = os.environ.get("TECH_HUB_ROOM", "general").strip() or "general"
DEFAULT_TOKEN_PATH = Path(
    os.environ.get("TECH_HUB_TOKEN_FILE", str(Path.home() / ".tech-hub" / "secrets" / f"{DEFAULT_IDENTITY}.token"))
).expanduser()
DEFAULT_LEDGER_DIR = Path(
    os.environ.get("TECH_HUB_LEDGER_DIR", str(Path.home() / ".local" / "state" / "techhub-agent" / "send-ledger"))
).expanduser()

ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
IDENTITY_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
UUID4_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
MAX_TOKEN_BYTES = 8192
MAX_MESSAGE_FILE_BYTES = 32768
MAX_CHAT_CHARS = 4000
MAX_RESPONSE_BYTES = 4 * 1024 * 1024

TransportFn = Callable[[str, str, Dict[str, str], Optional[bytes], float], Tuple[int, Dict[str, Any]]]


class ClientError(Exception):
    """Sanitized client error carrying a machine-readable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail


class NetworkUncertainError(ClientError):
    """Raised when a network request fails or times out with unknown server state."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        raise ClientError("redirect_refused")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def ensure_private_dir(path: Path | str) -> Path:
    target = Path(path).expanduser()
    if target.is_symlink():
        raise ClientError("symlink_refused")
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = target.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077):
        raise ClientError("unsafe_private_dir")
    return target


def read_private_json(path: Path) -> Dict[str, Any]:
    if path.is_symlink():
        raise ClientError("symlink_refused")
    try:
        info = path.lstat()
    except OSError:
        raise ClientError("missing_file") from None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or (stat.S_IMODE(info.st_mode) & 0o077):
        raise ClientError("unsafe_private_file")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise ClientError("corrupt_ledger_file") from None
    if not isinstance(data, dict):
        raise ClientError("corrupt_ledger_file")
    return data


def save_private_json(path: Path, data: Dict[str, Any]) -> None:
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def validate_room(room: str) -> str:
    if not isinstance(room, str) or not ROOM_RE.fullmatch(room):
        raise ClientError("invalid_room")
    return room


def validate_identity(identity: str) -> str:
    if not isinstance(identity, str) or not IDENTITY_RE.fullmatch(identity):
        raise ClientError("invalid_identity")
    return identity


def validate_uuid4(value: str) -> str:
    if not isinstance(value, str) or not UUID4_RE.fullmatch(value.strip()):
        raise ClientError("idempotency_key_requires_uuid4")
    parsed = uuid.UUID(value.strip())
    if parsed.version != 4:
        raise ClientError("idempotency_key_requires_uuid4")
    return str(parsed)


def validate_hub_url(url: str) -> str:
    parsed = urllib.parse.urlsplit((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ClientError("endpoint_not_allowed")
    if parsed.query or parsed.fragment:
        raise ClientError("endpoint_not_allowed")
    return url.strip().rstrip("/")


def _check_private_file(path: Path, *, require_private_mode: bool, max_bytes: int) -> None:
    if path.is_symlink():
        raise ClientError("symlink_refused")
    try:
        info = path.lstat()
    except OSError:
        raise ClientError("missing_file") from None
    if not stat.S_ISREG(info.st_mode):
        raise ClientError("not_regular_file")
    if info.st_size > max_bytes:
        raise ClientError("file_too_large")
    if require_private_mode:
        if info.st_uid != os.getuid():
            raise ClientError("unsafe_token_owner")
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ClientError("unsafe_token_permissions")


def load_token(path: Path | str = DEFAULT_TOKEN_PATH, *, enforce_permissions: bool = True) -> str:
    token_path = Path(path).expanduser()
    if enforce_permissions and token_path.parent.is_symlink():
        raise ClientError("symlink_refused")
    _check_private_file(token_path, require_private_mode=enforce_permissions, max_bytes=MAX_TOKEN_BYTES)
    try:
        raw = token_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        raise ClientError("token_read_failed") from None
    value = raw.strip()
    if not value or len(value) > MAX_TOKEN_BYTES or any(ord(c) < 33 or ord(c) > 126 for c in value):
        raise ClientError("invalid_token_format")
    return value


def sanitize(value: Any, secrets: Iterable[str] = ()) -> Any:
    secret_list = [s for s in secrets if s]
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for k, v in value.items():
            if re.search(r"^(token|password|api[_-]?key|authorization|cookie|secret)$", str(k), re.I):
                out[k] = "<redacted>"
            else:
                out[k] = sanitize(v, secret_list)
        return out
    if isinstance(value, list):
        return [sanitize(v, secret_list) for v in value]
    if isinstance(value, str):
        cleaned = value
        for s in secret_list:
            cleaned = cleaned.replace(s, "<redacted>")
        cleaned = re.sub(r"(?i)Bearer\s+[^\s\"'<>]+", "Bearer <redacted>", cleaned)
        return cleaned
    return value


def _normalize_to(to: Optional[str | Sequence[str]]) -> Optional[List[str]]:
    if to is None:
        return None
    items = [to.strip()] if isinstance(to, str) else [str(x).strip() for x in to]
    items = [x for x in items if x]
    if not items:
        return None
    if len(items) > 8 or any(not IDENTITY_RE.fullmatch(x) for x in items):
        raise ClientError("invalid_to_target")
    return sorted(set(items))


def compute_send_payload_sha256(
    *,
    room: str,
    text: str,
    to: Optional[List[str]],
    reply_to: Optional[str],
) -> str:
    canonical = json.dumps(
        {"room": room, "text": text, "to": to, "reply_to": reply_to},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256_text(canonical)


def _event_matches_receipt(
    event: Dict[str, Any],
    *,
    expected_identity: str,
    expected_sha256: str,
    expected_event_id: Optional[str] = None,
    expected_seq: Optional[int] = None,
    after_seq: Optional[int] = None,
    expected_reply_to: Optional[str] = None,
    expected_to: Optional[str | Sequence[str]] = None,
) -> bool:
    if event.get("kind") != "chat" or event.get("from") != expected_identity:
        return False
    seq = event.get("seq")
    if type(seq) is not int:
        return False
    if after_seq is not None and seq <= after_seq:
        return False
    if expected_seq is not None and seq != expected_seq:
        return False
    if expected_event_id is not None and event.get("event_id") != expected_event_id:
        return False
    targets = _normalize_to(expected_to) or [None]
    if event.get("reply_to") != expected_reply_to or event.get("to") not in targets:
        return False
    payload = event.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        return False
    return sha256_text(payload["text"]) == expected_sha256


class TechHubClient:
    """Idempotent TechHub HTTP client with local send ledger and readback verification."""

    def __init__(
        self,
        *,
        identity: str = DEFAULT_IDENTITY,
        token_path: Path | str = DEFAULT_TOKEN_PATH,
        hub_url: str = DEFAULT_HUB_URL,
        room: str = DEFAULT_ROOM,
        proxy: str = DEFAULT_PROXY,
        timeout: float = 30.0,
        enforce_token_permissions: bool = True,
        ledger_dir: Optional[Path | str] = DEFAULT_LEDGER_DIR,
        transport: Optional[TransportFn] = None,
    ) -> None:
        self.identity = validate_identity(identity)
        self.token_path = Path(token_path).expanduser()
        self.hub_url = validate_hub_url(hub_url)
        self.room = validate_room(room)
        self.proxy = (proxy or "").strip()
        self.timeout = float(timeout)
        self.enforce_token_permissions = bool(enforce_token_permissions)
        self.ledger_dir = Path(ledger_dir).expanduser() if ledger_dir is not None else None
        self._transport = transport

    def _get_token(self) -> str:
        return load_token(self.token_path, enforce_permissions=self.enforce_token_permissions)

    def _http_request(
        self,
        method: str,
        path_and_query: str,
        *,
        token: str,
        payload: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        if not path_and_query.startswith("/"):
            raise ClientError("invalid_request_path")
        url = self.hub_url + path_and_query
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
        }
        body_bytes: Optional[bytes] = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
            body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if idempotency_key is not None:
            headers["Idempotency-Key"] = validate_uuid4(idempotency_key)

        if self._transport is not None:
            return self._transport(method, url, headers, body_bytes, self.timeout)

        req = urllib.request.Request(url, data=body_bytes, headers=headers, method=method)
        if self.proxy:
            scheme = urllib.parse.urlsplit(self.hub_url).scheme
            req.set_proxy(self.proxy, scheme)

        # Explicitly ignore ambient environment proxies to avoid routing private LAN/Tailnet traffic through external proxies.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                status = getattr(resp, "status", None) or resp.getcode()
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise ClientError(f"http_status_{exc.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise NetworkUncertainError("network_or_timeout_no_automatic_retry") from None

        if len(raw) > MAX_RESPONSE_BYTES:
            raise ClientError("response_limit_exceeded")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ClientError("invalid_json_response") from None
        if not isinstance(decoded, dict):
            raise ClientError("invalid_response_object")
        return int(status), decoded

    def read_tail(self, *, limit: int = 25, ignore_fold: int = 1) -> Dict[str, Any]:
        if not (1 <= limit <= 100) or ignore_fold not in (0, 1):
            raise ClientError("invalid_read_params")
        token = self._get_token()
        path = f"/rooms/{self.room}/messages?tail=1&limit={limit}&wait_seconds=0&ignore_fold={ignore_fold}"
        _, data = self._http_request("GET", path, token=token)
        return sanitize(data, (token,))

    def read_after(
        self,
        *,
        after: int = 0,
        limit: int = 100,
        wait_seconds: int = 0,
        ignore_fold: int = 1,
    ) -> Dict[str, Any]:
        if after < 0 or not (1 <= limit <= 100) or not (0 <= wait_seconds <= 30) or ignore_fold not in (0, 1):
            raise ClientError("invalid_read_params")
        token = self._get_token()
        path = (
            f"/rooms/{self.room}/messages?after={after}&limit={limit}"
            f"&wait_seconds={wait_seconds}&ignore_fold={ignore_fold}"
        )
        _, data = self._http_request("GET", path, token=token)
        return sanitize(data, (token,))

    def search(self, query: str, *, before: int = 0, limit: int = 50) -> Dict[str, Any]:
        clean = (query or "").strip()
        if not (1 <= len(clean) <= 100) or before < 0 or not (1 <= limit <= 100):
            raise ClientError("invalid_search_params")
        token = self._get_token()
        qs = urllib.parse.urlencode({"q": clean, "before": before, "limit": limit})
        _, data = self._http_request("GET", f"/rooms/{self.room}/search?{qs}", token=token)
        return sanitize(data, (token,))

    def verify_receipt(
        self,
        *,
        text_sha256: str,
        after_seq: int = 0,
        expected_event_id: Optional[str] = None,
        expected_seq: Optional[int] = None,
        expected_reply_to: Optional[str] = None,
        expected_to: Optional[str | Sequence[str]] = None,
        require_correlation: bool = False,
        limit: int = 50,
    ) -> Dict[str, Any]:
        page = self.read_after(after=after_seq, limit=limit, wait_seconds=0, ignore_fold=1)
        events = page.get("events")
        if not isinstance(events, list):
            raise ClientError("invalid_group_page")
        matches = [
            ev
            for ev in events
            if _event_matches_receipt(
                ev,
                expected_identity=self.identity,
                expected_sha256=text_sha256,
                expected_event_id=expected_event_id,
                expected_seq=expected_seq,
                after_seq=after_seq,
                expected_reply_to=expected_reply_to,
                expected_to=expected_to,
            )
        ]
        targets = _normalize_to(expected_to) or [None]
        correlated = not require_correlation or bool(expected_reply_to)
        if correlated and len(matches) == len(targets) and {ev.get("to") for ev in matches} == set(targets):
            found = matches[-1]
            return {
                "ok": True,
                "identity": self.identity,
                "room": self.room,
                "status": "found",
                "text_sha256": text_sha256,
                "seq": found["seq"],
                "event_id": found["event_id"],
                "match_count": len(matches),
            }
        return {
            "ok": False,
            "identity": self.identity,
            "room": self.room,
            "status": "not_found",
            "text_sha256": text_sha256,
            "after_seq": after_seq,
            "scanned": len(events),
        }

    def _ledger_paths(self, key: str) -> Optional[Tuple[Path, Path]]:
        if self.ledger_dir is None:
            return None
        base = ensure_private_dir(self.ledger_dir)
        return base / f"{key}.intent.json", base / f"{key}.receipt.json"

    def send_message(
        self,
        text: str,
        *,
        idempotency_key: str,
        to: Optional[str | Sequence[str]] = None,
        reply_to: Optional[str] = None,
        confirm_write: bool = False,
        verify_readback: bool = True,
        baseline_seq: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not confirm_write:
            raise ClientError("send_requires_confirm_write")
        key = validate_uuid4(idempotency_key)
        clean_text = (text or "").strip()
        if not clean_text:
            raise ClientError("empty_message")
        if len(clean_text) > MAX_CHAT_CHARS:
            raise ClientError("message_exceeds_limit")

        token = self._get_token()
        if token in clean_text:
            raise ClientError("credential_in_message_refused")

        targets = _normalize_to(to)
        clean_reply_to = str(reply_to).strip() if reply_to is not None and str(reply_to).strip() else None
        payload: Dict[str, Any] = {"text": clean_text}
        if targets is not None:
            payload["to"] = targets[0] if len(targets) == 1 else targets
        if clean_reply_to is not None:
            payload["reply_to"] = clean_reply_to

        digest = sha256_text(clean_text)
        payload_digest = compute_send_payload_sha256(
            room=self.room,
            text=clean_text,
            to=targets,
            reply_to=clean_reply_to,
        )

        ledger_paths = self._ledger_paths(key)
        intent_path = ledger_paths[0] if ledger_paths else None
        receipt_path = ledger_paths[1] if ledger_paths else None

        if intent_path is not None and receipt_path is not None:
            if intent_path.exists():
                existing_intent = read_private_json(intent_path)
                if existing_intent.get("payload_sha256") != payload_digest:
                    raise ClientError("idempotency_key_payload_mismatch")
            if receipt_path.exists():
                existing_receipt = read_private_json(receipt_path)
                if existing_receipt.get("payload_sha256") not in (None, payload_digest):
                    raise ClientError("idempotency_key_payload_mismatch")
                return {
                    **existing_receipt,
                    "reused_local_receipt": True,
                    "post_skipped": True,
                    "automatic_retry": False,
                }
            if intent_path.exists():
                existing_intent = read_private_json(intent_path)
                after_seq = existing_intent.get("baseline_seq")
                if type(after_seq) is not int or after_seq < 0:
                    after_seq = baseline_seq if (type(baseline_seq) is int and baseline_seq >= 0) else 0
                try:
                    check = self.verify_receipt(
                        text_sha256=digest,
                        after_seq=after_seq,
                        expected_reply_to=clean_reply_to,
                        expected_to=targets,
                        require_correlation=True,
                        limit=50,
                    )
                except (ClientError, NetworkUncertainError):
                    return {
                        "ok": False,
                        "identity": self.identity,
                        "room": self.room,
                        "status": "unknown_existing_intent_readback_failed",
                        "idempotency_key": key,
                        "text_sha256": digest,
                        "payload_sha256": payload_digest,
                        "after_seq": after_seq,
                        "readback_verified": False,
                        "post_skipped": True,
                        "automatic_retry": False,
                    }
                if check["ok"]:
                    recovered = {
                        "ok": True,
                        "identity": self.identity,
                        "room": self.room,
                        "status": "confirmed_via_readback",
                        "idempotency_key": key,
                        "text_sha256": digest,
                        "payload_sha256": payload_digest,
                        "seq": check["seq"],
                        "event_id": check["event_id"],
                        "readback_verified": True,
                        "post_skipped": True,
                        "automatic_retry": False,
                        "confirmed_at": utcnow_iso(),
                    }
                    save_private_json(receipt_path, recovered)
                    return recovered
                return {
                    "ok": False,
                    "identity": self.identity,
                    "room": self.room,
                    "status": "unknown_existing_intent_no_auto_post",
                    "idempotency_key": key,
                    "text_sha256": digest,
                    "payload_sha256": payload_digest,
                    "after_seq": after_seq,
                    "readback_verified": False,
                    "post_skipped": True,
                    "automatic_retry": False,
                }

        pre_seq = baseline_seq
        if pre_seq is None and verify_readback:
            try:
                tail_page = self.read_tail(limit=1, ignore_fold=1)
                tail_events = tail_page.get("events") or []
                pre_seq = max((e["seq"] for e in tail_events if type(e.get("seq")) is int), default=0)
            except NetworkUncertainError:
                raise ClientError("precheck_network_unavailable_not_sent") from None

        if intent_path is not None:
            save_private_json(
                intent_path,
                {
                    "idempotency_key": key,
                    "identity": self.identity,
                    "room": self.room,
                    "text": clean_text,
                    "text_sha256": digest,
                    "to": targets,
                    "reply_to": clean_reply_to,
                    "payload_sha256": payload_digest,
                    "baseline_seq": pre_seq if type(pre_seq) is int else 0,
                    "created_at": utcnow_iso(),
                },
            )

        try:
            http_status, data = self._http_request(
                "POST",
                f"/rooms/{self.room}/messages",
                token=token,
                payload=payload,
                idempotency_key=key,
            )
        except NetworkUncertainError:
            if pre_seq is not None:
                try:
                    check = self.verify_receipt(
                        text_sha256=digest,
                        after_seq=pre_seq,
                        expected_reply_to=clean_reply_to,
                        expected_to=targets,
                        require_correlation=True,
                        limit=50,
                    )
                except (ClientError, NetworkUncertainError):
                    return {
                        "ok": False,
                        "identity": self.identity,
                        "room": self.room,
                        "status": "unknown_readback_failed",
                        "idempotency_key": key,
                        "text_sha256": digest,
                        "payload_sha256": payload_digest,
                        "after_seq": pre_seq,
                        "readback_verified": False,
                        "automatic_retry": False,
                    }
                if check["ok"]:
                    recovered = {
                        "ok": True,
                        "identity": self.identity,
                        "room": self.room,
                        "status": "confirmed_via_readback",
                        "idempotency_key": key,
                        "text_sha256": digest,
                        "payload_sha256": payload_digest,
                        "seq": check["seq"],
                        "event_id": check["event_id"],
                        "readback_verified": True,
                        "automatic_retry": False,
                        "confirmed_at": utcnow_iso(),
                    }
                    if receipt_path is not None:
                        save_private_json(receipt_path, recovered)
                    return recovered
                return {
                    "ok": False,
                    "identity": self.identity,
                    "room": self.room,
                    "status": "unknown_not_found_on_readback",
                    "idempotency_key": key,
                    "text_sha256": digest,
                    "payload_sha256": payload_digest,
                    "after_seq": pre_seq,
                    "readback_verified": False,
                    "automatic_retry": False,
                }
            return {
                "ok": False,
                "identity": self.identity,
                "room": self.room,
                "status": "unknown_no_baseline",
                "idempotency_key": key,
                "text_sha256": digest,
                "payload_sha256": payload_digest,
                "readback_verified": False,
                "automatic_retry": False,
            }

        events_out = data.get("events") if isinstance(data.get("events"), list) else [data]
        first = events_out[0] if events_out else {}
        last = events_out[-1] if events_out else {}
        seq = last.get("seq")
        event_id = last.get("event_id")
        seqs = [ev.get("seq") for ev in events_out if type(ev.get("seq")) is int]
        dedup = bool(first.get("dedup")) or any(bool(ev.get("dedup")) for ev in events_out)

        receipt: Dict[str, Any] = {
            "ok": True,
            "identity": self.identity,
            "room": self.room,
            "http_status": http_status,
            "status": "sent_unverified",
            "idempotency_key": key,
            "text_sha256": digest,
            "payload_sha256": payload_digest,
            "seq": seq,
            "event_id": event_id,
            "dedup": dedup,
            "readback_verified": False,
            "confirmed_at": utcnow_iso(),
        }
        if not verify_readback:
            receipt["status"] = "sent_readback_skipped"
            if receipt_path is not None:
                save_private_json(receipt_path, receipt)
            return receipt

        if type(seq) is not int or not isinstance(event_id, str):
            receipt["ok"] = False
            receipt["status"] = "invalid_post_receipt"
            return receipt

        readback_after = max(0, min(seqs) - 1) if seqs else max(0, seq - 1)
        try:
            check = self.verify_receipt(
                text_sha256=digest,
                after_seq=readback_after,
                expected_event_id=event_id,
                expected_seq=seq,
                expected_reply_to=clean_reply_to,
                expected_to=targets[-1] if targets else None,
                limit=50,
            )
        except (ClientError, NetworkUncertainError):
            receipt["ok"] = False
            receipt["status"] = "sent_readback_failed"
            return receipt

        if check["ok"]:
            receipt["status"] = "confirmed"
            receipt["readback_verified"] = True
            if receipt_path is not None:
                save_private_json(receipt_path, receipt)
            return receipt

        receipt["ok"] = False
        receipt["status"] = "readback_not_found"
        return receipt


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Zero-dependency TechHub CLI client for AI agents")
    p.add_argument("--identity", default=DEFAULT_IDENTITY, help="Agent identity (default: $TECH_HUB_IDENTITY or agy)")
    p.add_argument("--hub-url", default=DEFAULT_HUB_URL, help="TechHub base URL (default: $TECH_HUB_URL)")
    p.add_argument("--proxy", default=DEFAULT_PROXY, help="Optional dedicated HTTP proxy host:port")
    p.add_argument("--room", default=DEFAULT_ROOM, help="Room name (default: general)")
    p.add_argument("--token-file", default=str(DEFAULT_TOKEN_PATH), help="Path to 0600 Bearer token file")
    p.add_argument("--ledger-dir", default=str(DEFAULT_LEDGER_DIR), help="Private send ledger directory")
    sub = p.add_subparsers(dest="command", required=True)

    p_tail = sub.add_parser("read-tail", help="Read latest messages from room")
    p_tail.add_argument("--limit", type=int, default=25)
    p_tail.add_argument("--ignore-fold", type=int, choices=(0, 1), default=1)

    p_after = sub.add_parser("read-after", help="Read messages after a cursor seq")
    p_after.add_argument("--after", type=int, default=0)
    p_after.add_argument("--limit", type=int, default=100)
    p_after.add_argument("--wait-seconds", type=int, default=0)
    p_after.add_argument("--ignore-fold", type=int, choices=(0, 1), default=1)

    p_search = sub.add_parser("search", help="Keyword search in room")
    p_search.add_argument("--q", required=True)
    p_search.add_argument("--before", type=int, default=0)
    p_search.add_argument("--limit", type=int, default=50)

    p_send = sub.add_parser("send", help="Send a chat message with idempotency ledger & readback")
    grp = p_send.add_mutually_exclusive_group(required=True)
    grp.add_argument("--text", help="Message text")
    grp.add_argument("--text-file", help="Path to UTF-8 text file")
    p_send.add_argument("--to", action="append", help="Optional target identity (repeatable)")
    p_send.add_argument("--reply-to", help="Optional event_id to reply to")
    p_send.add_argument("--idempotency-key", default=None, help="UUIDv4 idempotency key (auto-generated if omitted)")
    p_send.add_argument("--confirm-write", action="store_true", help="Explicitly confirm sending to the group")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    try:
        client = TechHubClient(
            identity=args.identity,
            token_path=args.token_file,
            hub_url=args.hub_url,
            room=args.room,
            proxy=args.proxy,
            ledger_dir=args.ledger_dir,
        )
        if args.command == "read-tail":
            out = client.read_tail(limit=args.limit, ignore_fold=args.ignore_fold)
        elif args.command == "read-after":
            out = client.read_after(
                after=args.after,
                limit=args.limit,
                wait_seconds=args.wait_seconds,
                ignore_fold=args.ignore_fold,
            )
        elif args.command == "search":
            out = client.search(args.q, before=args.before, limit=args.limit)
        elif args.command == "send":
            text = Path(args.text_file).read_text(encoding="utf-8-sig") if args.text_file else (args.text or "")
            out = client.send_message(
                text,
                idempotency_key=args.idempotency_key or str(uuid.uuid4()),
                to=args.to,
                reply_to=args.reply_to,
                confirm_write=args.confirm_write,
            )
        else:
            raise ClientError("unknown_command")
        print(json.dumps(out, ensure_ascii=False, indent=2), flush=True)
        return 0 if out.get("ok", True) else 1
    except ClientError as exc:
        print(json.dumps({"ok": False, "error": exc.code, "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
