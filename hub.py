#!/usr/bin/env python3
"""tech-hub v0.2.4 — 多 AI 协作总线与任务账本

部署: 任意常驻机器, 端口由 TECH_HUB_PORT 指定(默认 8791), SQLite(WAL) 持久化
运行: cron 看门狗 source credentials.env 后启动 hub.py
凭证: 环境变量 HUMAN_TOKEN/CLAUDE_TOKEN/CODEX_TOKEN/DSH_TOKEN/RIKKA_TOKEN 等
      （与 TECH_HUB_IDENTITIES 对应）, 只存 credentials.env(600),
      日志/事件不落 Authorization 头与明文凭证。
"""
import asyncio
import subprocess
import sys
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from urllib.parse import quote, parse_qs
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TECH_HUB_DB", os.path.join(BASE_DIR, "techhub.db"))
PORT = int(os.environ.get("TECH_HUB_PORT", "8791"))
ATTACH_DIR = os.environ.get("TECH_HUB_ATTACH_DIR", os.path.join(BASE_DIR, "data", "attachments"))
MAX_IMAGE_BYTES = int(os.environ.get("TECH_HUB_MAX_IMAGE_BYTES", str(10 * 1024 * 1024)))
MAX_FILE_BYTES = int(os.environ.get("TECH_HUB_MAX_FILE_BYTES", str(150 * 1024 * 1024)))
os.makedirs(ATTACH_DIR, exist_ok=True)
VERSION = "0.2.4"
AVATAR_DIR = os.environ.get("TECH_HUB_AVATAR_DIR", os.path.join(BASE_DIR, "avatars"))
MAX_VOICE_BYTES = 15 * 1024 * 1024
VOICE_ASR_PYTHON = os.environ.get("TECH_HUB_ASR_PYTHON", sys.executable)
VOICE_ASR_SCRIPT = os.environ.get("TECH_HUB_ASR_SCRIPT", os.path.join(BASE_DIR, "voice_asr.py"))

LEASE_MIN = 10                      # 租约默认 10 分钟
APPROVAL_WINDOW_MIN = 30            # 审批一次批准 30 分钟有效
IDEM_TTL_H = 24                     # 幂等键 24 小时
SWEEP_INTERVAL_S = 30               # 后台清扫周期
IDENTITIES = tuple(x.strip() for x in (os.environ.get("TECH_HUB_IDENTITIES") or "human,claude,codex,dsh,rikka").split(",") if x.strip())
WORKER_IDENTITIES = tuple(x.strip() for x in (os.environ.get("TECH_HUB_WORKER_IDENTITIES") or "claude,codex,dsh").split(",") if x.strip())
WORKERS = {"codex-worker-1": "codex", "dsh-worker-1": "dsh", "claude-worker-1": "claude"}
SYSTEM_IDENTITY = os.environ.get("TECH_HUB_SYSTEM_IDENTITY", "claude")
STOP_PHRASE = os.environ.get("TECH_HUB_STOP_PHRASE", "本次任务已结束")
SENTINEL_SOURCES = tuple(
    x.strip() for x in (os.environ.get("TECH_HUB_SENTINEL_SOURCES") or "human,rikka").split(",") if x.strip()
) or ("human",)
MAX_TO_TARGETS = max(8, len(IDENTITIES))

_DEFAULT_PEOPLE = {
    "human": {"label": "Human", "avatar": "H"},
    "rikka": {"label": "Rikka", "avatar": "R"},
    "orbis": {"label": "Orbis", "avatar": "O"},
    "claude": {"label": "Claude", "avatar": "C"},
    "codex": {"label": "Codex", "avatar": "G"},
    "dsh": {"label": "DSH", "avatar": "D"},
    "agy": {"label": "AGY", "avatar": "A"},
    "gemini": {"label": "Gemini", "avatar": "M"},
    "grok": {"label": "Grok", "avatar": "K"},
}


def _parse_ui_people() -> dict:
    """Build UI display labels/avatars from IDENTITIES + optional TECH_HUB_LABELS.

    TECH_HUB_LABELS format: `id=DisplayName,id2=DisplayName:A`
    """
    people = {}
    for ident in IDENTITIES:
        base = _DEFAULT_PEOPLE.get(ident.lower())
        if base:
            people[ident] = dict(base)
        else:
            people[ident] = {"label": ident, "avatar": ident[0].upper()}
    raw = (os.environ.get("TECH_HUB_LABELS") or "").strip()
    if raw:
        for item in raw.split(","):
            item = item.strip()
            if not item or "=" not in item:
                continue
            ident, spec = item.split("=", 1)
            ident = ident.strip()
            spec = spec.strip()
            if not ident or not spec:
                continue
            if ":" in spec:
                label, avatar = spec.rsplit(":", 1)
                label = label.strip() or ident
                avatar = (avatar.strip() or label[0])[:2]
            else:
                label = spec
                avatar = label[0]
            people[ident] = {"label": label, "avatar": avatar}
    return people


UI_PEOPLE = _parse_ui_people()


def build_ui_config() -> dict:
    return {
        "version": VERSION,
        "identities": list(IDENTITIES),
        "people": {k: dict(UI_PEOPLE[k], img=f"/avatars/{k}" if _has_avatar(k) else "")
                   for k in IDENTITIES},
        "desktop_enabled": _desktop_relay.enabled(),
        "at_targets": [i for i in IDENTITIES if i != "human"],
        "max_file_bytes": MAX_FILE_BYTES,
        "max_image_bytes": MAX_IMAGE_BYTES,
    }
TERMINAL = {"completed", "failed", "cancelled"}
TRANSITIONS = {
    "queued": {"running", "cancelled"},
    "running": {"waiting_input", "waiting_approval", "completed", "failed", "cancelled", "needs_human"},
    "waiting_input": {"running", "cancelled"},
    "waiting_approval": {"running", "failed", "cancelled"},
    "needs_human": {"running", "cancelled"},
    "completed": set(), "failed": set(), "cancelled": set(),
}
DEFAULT_BUDGET = {"max_events": 50, "max_duration_min": 60, "max_retries": 3}
MAX_SIZES = {"request": 4000, "chat": 4000, "summary": 4000, "log": 2000,
             "artifact": 8000, "event_payload": 16384, "task_payload": 262144}
TASK_TYPES = {"analyze", "fix", "build", "deploy", "test", "query", "other"}
RISK_LEVELS = {"read_only", "workspace_edit", "dangerous"}
TARGETS = {"codex", "dsh", "claude", "auto"}
ROOM_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# 凭证: 身份 token -> identity（不含 *_OLD 过渡变量）
TOKENS = {}
for _name in IDENTITIES:
    _v = os.environ.get(_name.upper() + "_TOKEN", "").strip()
    if _v:
        TOKENS[_v] = _name

SCHEMA = """
CREATE TABLE IF NOT EXISTS identities(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS workspaces(
  workspace_id TEXT PRIMARY KEY, description TEXT, registered_at TEXT);
CREATE TABLE IF NOT EXISTS workers(
  worker_id TEXT PRIMARY KEY, identity TEXT NOT NULL, note TEXT);
CREATE TABLE IF NOT EXISTS rooms(room TEXT PRIMARY KEY, description TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS tasks(
  task_id TEXT PRIMARY KEY, room TEXT NOT NULL DEFAULT 'general',
  target TEXT, project TEXT, type TEXT NOT NULL, request TEXT NOT NULL,
  risk_level TEXT NOT NULL DEFAULT 'read_only',
  budget TEXT NOT NULL DEFAULT '{}', reply_to TEXT,
  from_ TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
  claimed_by TEXT, lease_until TEXT, retries INTEGER NOT NULL DEFAULT 0,
  cost_tokens INTEGER NOT NULL DEFAULT 0, result_summary TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, created_at);
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE NOT NULL, task_id TEXT, room TEXT,
  from_ TEXT NOT NULL, to_ TEXT, kind TEXT NOT NULL,
  payload TEXT NOT NULL DEFAULT '{}', reply_to TEXT,
  urgent INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq);
CREATE INDEX IF NOT EXISTS idx_events_room ON events(room, seq);
CREATE TABLE IF NOT EXISTS deliveries(
  seq INTEGER NOT NULL, recipient TEXT NOT NULL, PRIMARY KEY(seq, recipient));
CREATE INDEX IF NOT EXISTS idx_deliveries_recipient ON deliveries(recipient, seq);
CREATE TABLE IF NOT EXISTS ack_cursors(identity TEXT PRIMARY KEY, cursor INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS idempotency(
  identity TEXT NOT NULL, endpoint TEXT NOT NULL, key TEXT NOT NULL,
  status INTEGER NOT NULL, body TEXT NOT NULL, created_at TEXT NOT NULL,
  PRIMARY KEY(identity, endpoint, key));
CREATE TABLE IF NOT EXISTS approvals(
  event_id TEXT PRIMARY KEY, task_id TEXT NOT NULL,
  decision TEXT, note TEXT, expires_at TEXT NOT NULL, decided_at TEXT);
CREATE TABLE IF NOT EXISTS sessions(
  token TEXT PRIMARY KEY, identity TEXT NOT NULL,
  created_at TEXT NOT NULL, expires_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sentinel(
  room TEXT PRIMARY KEY, cursor INTEGER NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS room_fold(
  room TEXT PRIMARY KEY, fold_after_seq INTEGER NOT NULL DEFAULT 0,
  summary TEXT, folded_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS room_folds(
  room TEXT NOT NULL, fold_after_seq INTEGER NOT NULL,
  summary TEXT NOT NULL DEFAULT '', folded_at TEXT NOT NULL DEFAULT '',
  folded_by TEXT NOT NULL DEFAULT '', marker_seq INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(room, fold_after_seq));
CREATE TABLE IF NOT EXISTS attachments(
  id TEXT PRIMARY KEY, room TEXT NOT NULL, event_seq INTEGER NOT NULL DEFAULT 0,
  filename TEXT NOT NULL, stored_name TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0,
  content_type TEXT NOT NULL DEFAULT 'application/octet-stream', kind TEXT NOT NULL DEFAULT 'file',
  uploader TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT, identity TEXT,
  detail TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS board_items(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  dedup_key TEXT UNIQUE,
  title TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT 'internal',
  source_ref TEXT NOT NULL DEFAULT '',
  project TEXT NOT NULL DEFAULT 'techhub',
  status TEXT NOT NULL DEFAULT 'todo',
  owner TEXT NOT NULL DEFAULT 'unassigned',
  summary TEXT NOT NULL DEFAULT '',
  progress_note TEXT NOT NULL DEFAULT '',
  options_json TEXT NOT NULL DEFAULT '[]',
  decision_text TEXT NOT NULL DEFAULT '',
  decided_at TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT 'human',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_board_status_updated ON board_items(status, updated_at DESC);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def ts_to_dt(s) -> datetime:
    return datetime.fromisoformat(s)


def conn():
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=15000")
    return c


def init_db():
    c = conn()
    c.executescript(SCHEMA)
    c.execute("PRAGMA journal_mode=WAL")
    now = utcnow()
    for i in IDENTITIES:
        c.execute("INSERT OR IGNORE INTO identities(name) VALUES(?)", (i,))
        c.execute("INSERT OR IGNORE INTO ack_cursors(identity, cursor) VALUES(?, 0)", (i,))
    c.execute("INSERT OR IGNORE INTO rooms(room, description, created_at) VALUES('general', '默认房间', ?)", (now,))
    c.execute("INSERT OR IGNORE INTO workspaces(workspace_id, description, registered_at) "
              "VALUES('tech-hub', 'default workspace', ?)", (now,))
    for w, i in WORKERS.items():
        c.execute("INSERT OR IGNORE INTO workers(worker_id, identity, note) VALUES(?, ?, 'seeded v0.1.1')", (w, i))
    c.commit()
    c.close()


# ---------------- 脱敏 ----------------

_REDACT_PATTERNS = [
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{12,}", re.I), "Bearer <redacted>"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
     "<redacted private-key>"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{15,}\.[A-Za-z0-9_-]{15,}(\.[A-Za-z0-9_-]{10,})?"), "<redacted jwt>"),
]
# 任务文本禁止携带的可执行绝对路径
_EXEC_PATH = re.compile(r"[A-Za-z]:[\\/]|/(?:usr|bin|sbin|etc)(?:/|$)|\S+\.(?:exe|bat|cmd)\b", re.I)


def redact_text(text: str) -> str:
    for tok in TOKENS:
        if tok:
            text = text.replace(tok, "<redacted>")
    for pat, rep in _REDACT_PATTERNS:
        text = pat.sub(rep, text)
    return text


def redact_obj(obj):
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj)
    return obj


# ---------------- 事件系统 ----------------

def event_row(c, seq):
    row = c.execute("SELECT * FROM events WHERE seq=?", (seq,)).fetchone()
    return row


def event_api(row) -> dict:
    return {
        "seq": row["seq"], "event_id": row["event_id"], "task_id": row["task_id"], "room": row["room"],
        "from": row["from_"], "to": row["to_"], "kind": row["kind"],
        "payload": json.loads(row["payload"] or "{}"),
        "reply_to": row["reply_to"], "created_at": row["created_at"],
    }


def task_row(c, task_id):
    return c.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()


def budget_of(t) -> dict:
    b = json.loads(t["budget"] or "{}")
    return {**DEFAULT_BUDGET, **{k: v for k, v in b.items() if isinstance(v, int)}}


def task_api(row) -> dict:
    return {
        "task_id": row["task_id"], "room": row["room"], "target": row["target"], "project": row["project"],
        "type": row["type"], "request": row["request"], "risk_level": row["risk_level"],
        "budget": json.loads(row["budget"] or "{}"), "reply_to": row["reply_to"],
        "from": row["from_"], "status": row["status"], "claimed_by": row["claimed_by"],
        "lease_until": row["lease_until"], "retries": row["retries"], "cost_tokens": row["cost_tokens"],
        "result_summary": row["result_summary"], "created_at": row["created_at"], "updated_at": row["updated_at"],
    }


def summary_of(row) -> str:
    p = json.loads(row["payload"] or "{}")
    kind = row["kind"]
    if kind == "chat":
        s = "%s: %s" % (row["from_"], str(p.get("text", "")))
    elif kind == "task_created":
        s = "新任务 %s [%s] %s" % ((row["task_id"] or "")[:8], str(p.get("type", "")), str(p.get("request", "")))
    elif kind == "claim":
        s = "%s 领取任务 %s" % (str(p.get("worker_id", "")), (row["task_id"] or "")[:8])
    elif kind == "log":
        s = "[%s] %s" % (str(p.get("level", "info")), str(p.get("text", "")))
    elif kind == "result":
        s = "%s: %s" % (str(p.get("status", "")), str(p.get("result_summary", "")))
    elif kind == "control":
        s = "control %s: %s" % (str(p.get("action", "")), str(p.get("text") or p.get("note") or ""))
    elif kind == "approval_request":
        s = "待审批: %s" % str(p.get("op_summary", ""))
    elif kind == "approval":
        s = "审批 %s: %s" % (str(p.get("decision", "")), str(p.get("note", "")))
    else:
        s = str(p.get("text", "")) or kind
    return (s or kind)[:200]


def recipients_for(c, kind, from_, task_id, room):
    t = task_row(c, task_id) if task_id else None
    out = set()
    if kind == "chat":
        out = set(IDENTITIES)
    elif kind == "task_created":
        out.add(from_)
        tgt = t["target"] if t else None
        if tgt in ("codex", "dsh", "claude"):
            out.add(tgt)
        elif tgt == "auto":
            out.add("codex")
    elif kind == "claim":
        out.add(t["from_"] if t else from_)
    elif kind == "log":
        if t:
            out.add(t["from_"])
        if room:
            out |= set(IDENTITIES)
    elif kind == "result":
        if t:
            out.add(t["from_"])
    elif kind == "control":
        if t:
            out.add(t["from_"])
            if t["claimed_by"]:
                out.add(WORKERS.get(t["claimed_by"], ""))
    elif kind == "approval_request":
        out.add("human")
    elif kind == "approval":
        if t:
            out.add(t["from_"])
            if t["claimed_by"]:
                out.add(WORKERS.get(t["claimed_by"], ""))
    elif kind == "system":
        out |= {"human", "claude"}
    out.discard("")
    return sorted(out)


def create_event(c, *, kind, from_, task_id=None, room=None, to_=None, payload=None, reply_to=None, urgent=False, commit=True):
    payload = redact_obj(payload if payload is not None else {})
    now = utcnow()
    cur = c.execute(
        "INSERT INTO events(event_id,task_id,room,from_,to_,kind,payload,reply_to,urgent,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (str(uuid.uuid4()), task_id, room, from_, to_, kind,
         json.dumps(payload, ensure_ascii=False), reply_to, 1 if urgent else 0, now))
    seq = cur.lastrowid
    for r in recipients_for(c, kind, from_, task_id, room):
        c.execute("INSERT OR IGNORE INTO deliveries(seq, recipient) VALUES(?, ?)", (seq, r))
    if commit:
        c.commit()
    return event_api(event_row(c, seq))

# 指纹去重: 3 秒内 同房间/同身份/同收件人/同文本 的 chat 事件只落一条(防误重发), 命中返回已有事件行
DEDUP_WINDOW_S = 3.0


def find_dupe_event(c, room, from_, to_, text, reply_to=None):
    row = c.execute(
        "SELECT * FROM events WHERE room=? AND from_=? AND kind='chat' AND to_ IS ? "
        "ORDER BY seq DESC LIMIT 1", (room, from_, to_)).fetchone()
    if not row:
        return None
    try:
        p = json.loads(row["payload"] or "{}")
    except Exception:
        return None
    if (p.get("text") != text or p.get("attachment")
            or (row["reply_to"] or None) != (reply_to or None)):
        return None
    if datetime.now(timezone.utc) - ts_to_dt(row["created_at"]) > timedelta(seconds=DEDUP_WINDOW_S):
        return None
    return row




# 审计事件（system kind），60 秒内同键只记一次
_audit_throttle = {}
_audit_lock = threading.Lock()


def audit_event(c, detail, identity="unknown", throttle_key=None):
    key = throttle_key or (identity + "|" + detail[:40])
    with _audit_lock:
        now_t = time.monotonic()
        last = _audit_throttle.get(key, 0)
        if now_t - last < 60:
            return
        _audit_throttle[key] = now_t
    c.execute("INSERT INTO audit(kind, identity, detail, created_at) VALUES('system', ?, ?, ?)",
              (identity, detail, utcnow()))
    c.commit()
    create_event(c, kind="system", from_=SYSTEM_IDENTITY,
                 payload={"text": "audit: %s" % detail, "code": "audit"})


def task_payload_size(c, task_id) -> int:
    row = c.execute("SELECT COALESCE(SUM(length(payload)), 0) AS n FROM events WHERE task_id=?", (task_id,)).fetchone()
    return row["n"]


def enforce_event_budget(c, task_id):
    """任务事件数超预算 → running 自动置 needs_human（非终态，人工接管）"""
    t = task_row(c, task_id)
    if t is None or t["status"] not in ("running", "waiting_input", "waiting_approval"):
        return
    b = budget_of(t)
    cnt = c.execute("SELECT COUNT(*) AS n FROM events WHERE task_id=?", (task_id,)).fetchone()["n"]
    if cnt > b["max_events"]:
        if t["status"] == "running":
            c.execute("UPDATE tasks SET status='needs_human', updated_at=? WHERE task_id=?", (utcnow(), task_id))
            c.commit()
            create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=task_id, room=t["room"],
                         payload={"text": "事件数(%d)超过预算上限(%d)，任务转入 needs_human" % (cnt, b["max_events"]),
                                  "code": "budget_max_events"})
        else:
            create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=task_id, room=t["room"],
                         payload={"text": "事件数(%d)超过预算上限(%d)" % (cnt, b["max_events"]),
                                  "code": "budget_max_events"})


# ---------------- 鉴权 / 幂等 ----------------

def get_identity(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        ident = TOKENS.get(auth[7:].strip())
        if ident:
            request.state.auth_mode = "bearer"
            return ident
    sess = request.cookies.get("techhub_session")
    if sess:
        c = conn()
        row = c.execute("SELECT identity, expires_at FROM sessions WHERE token=?", (sess,)).fetchone()
        c.close()
        if row and row["expires_at"] >= utcnow():
            request.state.auth_mode = "cookie"
            return row["identity"]
    with closing(conn()) as c:
        audit_event(c, "auth failure from %s" % request.client.host if request.client else "auth failure",
                    throttle_key="authfail|%s" % (request.client.host if request.client else "?"))
    raise HTTPException(401, "invalid or missing token")


def check_csrf(request: Request):
    """Cookie 会话的写请求必须带自定义头（X-Requested-With），配合 SameSite=Lax 防 CSRF"""
    if getattr(request.state, "auth_mode", "") == "cookie" and request.method != "GET":
        if request.headers.get("X-Requested-With") != "XMLHttpRequest":
            raise HTTPException(403, "CSRF: X-Requested-With header required for cookie sessions")


_IDEM_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")


def idem_begin(request: Request, identity: str, endpoint: str):
    key = request.headers.get("Idempotency-Key", "")
    if not _IDEM_RE.match(key):
        raise HTTPException(400, "Idempotency-Key header required (UUID v4)")
    c = conn()
    row = c.execute("SELECT status, body, created_at FROM idempotency WHERE identity=? AND endpoint=? AND key=?",
                    (identity, endpoint, key)).fetchone()
    c.close()
    if row and ts_to_dt(row["created_at"]) + timedelta(hours=IDEM_TTL_H) >= datetime.now(timezone.utc):
        return key, JSONResponse(status_code=row["status"], content=json.loads(row["body"]))
    return key, None


def idem_end(identity: str, endpoint: str, key: str, status: int, body):
    c = conn()
    c.execute("INSERT OR REPLACE INTO idempotency(identity, endpoint, key, status, body, created_at) "
              "VALUES(?,?,?,?,?,?)",
              (identity, endpoint, key, status, json.dumps(body, ensure_ascii=False), utcnow()))
    c.commit()
    c.close()


def err(code: str, message: str, status: int):
    return JSONResponse(status_code=status, content={"code": code, "message": message})


def size_ok(value: str, limit: int) -> bool:
    return len(value or "") <= limit


def check_worker(identity, worker_id):
    """worker 身份绑定：token 身份与 worker_id 前缀一致且已登记，违规 403"""
    if identity not in WORKER_IDENTITIES:
        raise HTTPException(403, "worker identity required")
    if not isinstance(worker_id, str) or not worker_id.startswith(identity + "-worker-"):
        raise HTTPException(403, "worker_id prefix must match token identity")
    c = conn()
    w = c.execute("SELECT identity FROM workers WHERE worker_id=?", (worker_id,)).fetchone()
    c.close()
    if not w or w["identity"] != identity:
        raise HTTPException(403, "worker_id not registered")


def claimer_identity(c, task_id):
    t = task_row(c, task_id)
    if t and t["claimed_by"]:
        return WORKERS.get(t["claimed_by"])
    return None


# ---------------- FastAPI ----------------

@asynccontextmanager
async def lifespan(app):
    init_db()
    threading.Thread(target=sweeper_loop, daemon=True, name="sweeper").start()
    c = conn()
    create_event(c, kind="system", from_=SYSTEM_IDENTITY,
                 payload={"text": "tech-hub v%s started" % VERSION, "code": "startup"})
    c.close()
    yield


app = FastAPI(title="tech-hub", version=VERSION, lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def on_validation_error(request, exc):
    return err("bad_request", "invalid request body", 400)


@app.exception_handler(HTTPException)
async def on_http_exception(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code,
                        content={"code": "forbidden" if exc.status_code == 403 else
                                 ("unauthorized" if exc.status_code == 401 else
                                  ("not_found" if exc.status_code == 404 else "conflict" if exc.status_code == 409 else "bad_request")),
                                 "message": str(exc.detail)})


# ---------------- /health ----------------

@app.get("/health")
def health():
    return {"status": "ok", "version": VERSION, "time": utcnow()}


# ---------------- 任务 ----------------

@app.post("/task")
def create_task(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/task")
    if replay:
        return replay
    if not isinstance(body.get("type"), str) or body["type"] not in TASK_TYPES:
        return err("bad_request", "type required: analyze|fix|build|deploy|test|query|other", 400)
    req_text = body.get("request")
    if not isinstance(req_text, str) or not req_text.strip():
        return err("bad_request", "request required", 400)
    if not size_ok(req_text, MAX_SIZES["request"]):
        return err("size_limit", "request exceeds %d chars" % MAX_SIZES["request"], 400)
    if _EXEC_PATH.search(req_text):
        return err("bad_request", "request 不得携带可执行绝对路径(scope_lock)，请用 workspace 相对表述", 400)
    req_text = redact_text(req_text.strip())
    room = body.get("room") or "general"
    if not isinstance(room, str) or not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    target = body.get("target")
    if target is not None and target not in TARGETS:
        return err("bad_request", "invalid target", 400)
    project = body.get("project")
    if project is not None:
        c = conn()
        ws = c.execute("SELECT 1 FROM workspaces WHERE workspace_id=?", (project,)).fetchone()
        c.close()
        if not ws:
            return err("bad_request", "unknown workspace_id: %s" % project, 400)
    risk = body.get("risk_level") or "read_only"
    if risk not in RISK_LEVELS:
        return err("bad_request", "invalid risk_level", 400)
    budget = body.get("budget") if isinstance(body.get("budget"), dict) else {}
    bad = [k for k, v in budget.items()
           if (k not in DEFAULT_BUDGET and k != "max_cost_tokens") or not isinstance(v, int) or v < 0]
    if bad:
        return err("bad_request", "invalid budget field: %s" % bad[0], 400)
    reply_to = body.get("reply_to")
    task_id = str(uuid.uuid4())
    now = utcnow()
    c = conn()
    c.execute(
        "INSERT INTO tasks(task_id, room, target, project, type, request, risk_level, budget, reply_to, "
        "from_, status, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (task_id, room, target, project, body["type"], req_text, risk,
         json.dumps(budget, ensure_ascii=False), reply_to, identity, "queued", now, now))
    c.execute("INSERT OR IGNORE INTO rooms(room, description, created_at) VALUES(?, '', ?)", (room, now))
    c.commit()
    create_event(c, kind="task_created", from_=identity, task_id=task_id, room=room,
                 to_=target, payload={"task_id": task_id, "request": req_text,
                                      "type": body["type"], "risk_level": risk})
    t = task_api(task_row(c, task_id))
    c.close()
    idem_end(identity, "/task", key, 201, t)
    return JSONResponse(status_code=201, content=t)


def _task_visible(c, identity, t) -> bool:
    if identity in ("human", "claude"):
        return True
    if t["from_"] == identity:
        return True
    if t["claimed_by"] and WORKERS.get(t["claimed_by"]) == identity:
        return True
    return False


@app.get("/task/{task_id}")
def get_task(request: Request, task_id: str):
    identity = get_identity(request)
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    if not _task_visible(c, identity, t):
        c.close()
        return err("forbidden", "not permitted", 403)
    cnt = c.execute("SELECT COUNT(*) AS n FROM events WHERE task_id=?", (task_id,)).fetchone()["n"]
    apps = c.execute("SELECT a.event_id, a.decision, a.expires_at, e.payload AS payload "
                     "FROM approvals a JOIN events e ON e.event_id=a.event_id "
                     "WHERE a.task_id=?", (task_id,)).fetchall()
    out = {"task": task_api(t), "events_count": cnt,
           "approvals": [{"event_id": a["event_id"], "decision": a["decision"],
                          "expires_at": a["expires_at"],
                          "summary": json.loads(a["payload"] or "{}").get("op_summary", "")}
                         for a in apps]}
    c.close()
    return out


@app.get("/task/{task_id}/events")
def get_task_events(request: Request, task_id: str,
                    after: int = 0, limit: int = 50, exclude_logs: bool = True):
    identity = get_identity(request)
    if not (0 <= after <= 10 ** 12) or not (1 <= limit <= 200):
        return err("bad_request", "invalid after/limit", 400)
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    if not _task_visible(c, identity, t):
        c.close()
        return err("forbidden", "not permitted", 403)
    q = "SELECT * FROM events WHERE task_id=? AND seq>?"
    args = [task_id, after]
    if exclude_logs:
        q += " AND kind!='log'"
    q += " ORDER BY seq LIMIT ?"
    args.append(limit)
    rows = c.execute(q, args).fetchall()
    c.close()
    events = [event_api(r) for r in rows]
    next_cursor = events[-1]["seq"] if events else after
    return {"events": events, "next_cursor": next_cursor}


@app.post("/task/{task_id}/events")
def post_task_events(request: Request, task_id: str, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/task/%s/events" % task_id)
    if replay:
        return replay
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    if identity not in WORKER_IDENTITIES or claimer_identity(c, task_id) != identity:
        c.close()
        return err("forbidden", "only the claiming worker may post events", 403)
    kind = body.get("kind")
    payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
    if kind not in ("log", "approval_request"):
        c.close()
        return err("forbidden", "kind limited to log/approval_request at this endpoint", 403)
    if t["status"] in TERMINAL:
        c.close()
        return err("conflict", "task already terminal", 409)
    if json.dumps(payload, ensure_ascii=False).__len__() > MAX_SIZES["event_payload"]:
        c.close()
        return err("size_limit", "event payload exceeds 16KB", 400)
    if task_payload_size(c, task_id) + len(json.dumps(payload, ensure_ascii=False)) > MAX_SIZES["task_payload"]:
        c.close()
        return err("size_limit", "task cumulative payload exceeds 256KB, use {path,sha256} ref", 400)
    if kind == "log":
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip():
            c.close()
            return err("bad_request", "log payload.text required", 400)
        if not size_ok(text, MAX_SIZES["log"]):
            c.close()
            return err("size_limit", "log text exceeds %d chars" % MAX_SIZES["log"], 400)
        if payload.get("worker_id") != t["claimed_by"]:
            c.close()
            return err("forbidden", "payload.worker_id must equal task.claimed_by", 403)
    if kind == "approval_request":
        if payload.get("risk_level") != "dangerous":
            c.close()
            return err("bad_request", "approval_request 仅用于 dangerous 操作", 400)
        if not isinstance(payload.get("op_summary"), str) or not payload["op_summary"].strip():
            c.close()
            return err("bad_request", "op_summary required", 400)
        if t["status"] == "running":
            c.execute("UPDATE tasks SET status='waiting_approval', updated_at=? WHERE task_id=?",
                      (utcnow(), task_id))
            c.commit()
        elif t["status"] != "waiting_approval":
            c.close()
            return err("conflict", "approval_request not allowed in status %s" % t["status"], 409)
        expires = payload.get("expires_at")
        try:
            exp_dt = datetime.fromisoformat(expires) if expires else None
        except (TypeError, ValueError):
            exp_dt = None
        if exp_dt is None:
            exp_dt = datetime.now(timezone.utc) + timedelta(minutes=APPROVAL_WINDOW_MIN)
        payload["expires_at"] = exp_dt.isoformat(timespec="milliseconds")
        payload["one_shot"] = True
    ev = create_event(c, kind=kind, from_=identity, task_id=task_id, room=t["room"],
                      to_="human" if kind == "approval_request" else t["from_"], payload=payload)
    if kind == "approval_request":
        c.execute("INSERT OR REPLACE INTO approvals(event_id, task_id, decision, note, expires_at, decided_at) "
                  "VALUES(?,?,NULL,NULL,?,NULL)", (ev["event_id"], task_id, payload["expires_at"]))
        c.commit()
    enforce_event_budget(c, task_id)
    c.close()
    idem_end(identity, "/task/%s/events" % task_id, key, 201, ev)
    return JSONResponse(status_code=201, content=ev)


@app.post("/task/{task_id}/control")
def control_task(request: Request, task_id: str, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/task/%s/control" % task_id)
    if replay:
        return replay
    action = body.get("action")
    if action not in ("continue", "steer", "interrupt", "cancel"):
        return err("bad_request", "invalid action", 400)
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    is_creator = t["from_"] == identity
    is_claimer = bool(t["claimed_by"]) and WORKERS.get(t["claimed_by"]) == identity
    if not (identity in ("human", "claude") or is_creator or is_claimer):
        c.close()
        return err("forbidden", "only task creator, current executor or human may control", 403)
    if t["status"] in TERMINAL:
        c.close()
        return err("conflict", "task already terminal", 409)
    now = utcnow()
    new_status = None
    if action == "continue":
        if t["status"] in ("waiting_input", "waiting_approval"):
            new_status = "running"
        elif t["status"] == "needs_human" and identity in ("human", "claude"):
            new_status = "running"
        else:
            c.close()
            return err("conflict", "continue not allowed in status %s" % t["status"], 409)
    elif action == "interrupt":
        if t["status"] != "running":
            c.close()
            return err("conflict", "interrupt only from running", 409)
        new_status = "waiting_input"
    elif action == "cancel":
        new_status = "cancelled"
    # steer: 仅追加方向性事件，不改状态
    payload = dict(body.get("payload") or {})
    if new_status:
        c.execute("UPDATE tasks SET status=?, updated_at=? WHERE task_id=?", (new_status, now, task_id))
        c.commit()
    ev = create_event(c, kind="control", from_=identity, task_id=task_id, room=t["room"],
                      to_=t["from_"], payload={"action": action,
                                               "text": payload.get("text"), "note": payload.get("note")})
    c.close()
    idem_end(identity, "/task/%s/control" % task_id, key, 200, ev)
    return ev


# ---------------- worker ----------------

@app.post("/claim")
def claim(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    worker_id = body.get("worker_id")
    check_worker(identity, worker_id)
    wait_seconds = body.get("wait_seconds", 0)
    if not isinstance(wait_seconds, int) or not (0 <= wait_seconds <= 30):
        return err("bad_request", "wait_seconds must be 0..30", 400)
    filt = None
    if isinstance(body.get("filter"), dict):
        filt = body["filter"].get("target")
    if filt is not None and filt not in TARGETS:
        return err("bad_request", "invalid filter.target", 400)
    key, replay = idem_begin(request, identity, "/claim")
    if replay:
        return replay
    deadline = time.monotonic() + wait_seconds
    claimed = None
    while True:
        claimed = try_claim(identity, worker_id, filt)
        if claimed:
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if claimed:
        resp = {"task_id": claimed["task_id"], "lease_until": claimed["lease_until"], "task": claimed}
        idem_end(identity, "/claim", key, 200, resp)
        return resp
    resp = {"task_id": None}
    idem_end(identity, "/claim", key, 200, resp)
    return resp


def try_claim(identity, worker_id, filt):
    c = conn()
    try:
        c.execute("BEGIN IMMEDIATE")
        if filt:
            rows = c.execute("SELECT * FROM tasks WHERE status='queued' AND target=? "
                             "ORDER BY created_at LIMIT 1", (filt,)).fetchall()
        elif identity == "codex":
            rows = c.execute("SELECT * FROM tasks WHERE status='queued' AND "
                             "(target IS NULL OR target IN ('codex','auto')) ORDER BY created_at LIMIT 1").fetchall()
        else:
            rows = c.execute("SELECT * FROM tasks WHERE status='queued' AND target=? "
                             "ORDER BY created_at LIMIT 1", (identity,)).fetchall()
        if not rows:
            c.rollback()
            return None
        t = rows[0]
        lease = (datetime.now(timezone.utc) + timedelta(minutes=LEASE_MIN)).isoformat(timespec="milliseconds")
        c.execute("UPDATE tasks SET status='running', claimed_by=?, lease_until=?, updated_at=? "
                  "WHERE task_id=? AND status='queued'",
                  (worker_id, lease, utcnow(), t["task_id"]))
        c.commit()
        t = task_row(c, t["task_id"])
        create_event(c, kind="claim", from_=identity, task_id=t["task_id"], room=t["room"],
                     to_=t["from_"], payload={"worker_id": worker_id, "lease_until": lease})
        return task_api(t)
    finally:
        c.close()


@app.post("/heartbeat")
def heartbeat(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    worker_id = body.get("worker_id")
    check_worker(identity, worker_id)
    task_id = body.get("task_id")
    key, replay = idem_begin(request, identity, "/heartbeat")
    if replay:
        return replay
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    if t["claimed_by"] != worker_id:
        c.close()
        return err("conflict", "lease holder mismatch", 409)
    if t["status"] in TERMINAL:
        c.close()
        return err("conflict", "task already terminal", 409)
    lease = (datetime.now(timezone.utc) + timedelta(minutes=LEASE_MIN)).isoformat(timespec="milliseconds")
    c.execute("UPDATE tasks SET lease_until=?, updated_at=? WHERE task_id=?", (lease, utcnow(), task_id))
    c.commit()
    c.close()
    resp = {"lease_until": lease}
    idem_end(identity, "/heartbeat", key, 200, resp)
    return resp


@app.post("/result")
def result(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    worker_id = body.get("worker_id")
    check_worker(identity, worker_id)
    task_id = body.get("task_id")
    status = body.get("status")
    if status not in ("completed", "failed", "needs_human", "waiting_input", "waiting_approval"):
        return err("bad_request", "invalid result status", 400)
    summary = body.get("result_summary")
    if not isinstance(summary, str) or not summary.strip():
        return err("bad_request", "result_summary required", 400)
    if not size_ok(summary, MAX_SIZES["summary"]):
        return err("size_limit", "result_summary exceeds %d chars" % MAX_SIZES["summary"], 400)
    artifacts = body.get("artifacts") if isinstance(body.get("artifacts"), list) else []
    if len(artifacts) > 10:
        return err("bad_request", "artifacts max 10", 400)
    for a in artifacts:
        if not isinstance(a, dict) or a.get("type") not in ("diff", "log", "file", "link", "note") \
                or not isinstance(a.get("label"), str):
            return err("bad_request", "invalid artifact", 400)
        if not size_ok(a.get("content"), MAX_SIZES["artifact"]):
            return err("size_limit", "artifact.content exceeds %d chars" % MAX_SIZES["artifact"], 400)
    cost = body.get("cost_tokens") or 0
    if not isinstance(cost, int) or cost < 0:
        return err("bad_request", "invalid cost_tokens", 400)
    key, replay = idem_begin(request, identity, "/result")
    if replay:
        return replay
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    if t["claimed_by"] != worker_id:
        c.close()
        return err("conflict", "lease holder mismatch", 409)
    if t["status"] in TERMINAL:
        c.close()
        return err("conflict", "task already terminal", 409)
    old = t["status"]
    new_status = status
    if status == old:
        new_status = old  # 同状态幂等接受（worker 危险流程先发 approval_request 再回 waiting_approval）
    if new_status != old and not (new_status in TRANSITIONS.get(old, set())):
        c.close()
        return err("conflict", "illegal transition %s -> %s" % (old, new_status), 409)
    new_cost = t["cost_tokens"] + cost
    c.execute("UPDATE tasks SET status=?, result_summary=?, cost_tokens=?, updated_at=? WHERE task_id=?",
              (new_status, redact_text(summary.strip()), new_cost, utcnow(), task_id))
    c.commit()
    payload = {"status": new_status, "result_summary": summary.strip(),
               "artifacts": artifacts, "cost_tokens": cost}
    ev = create_event(c, kind="result", from_=identity, task_id=task_id, room=t["room"],
                      to_=t["from_"], payload=payload)
    b = budget_of(t)
    if b.get("max_cost_tokens") and new_cost > b["max_cost_tokens"] and new_status not in TERMINAL:
        if new_status == "running":
            c.execute("UPDATE tasks SET status='needs_human', updated_at=? WHERE task_id=?", (utcnow(), task_id))
            c.commit()
        create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=task_id, room=t["room"],
                     payload={"text": "cost_tokens(%d) 超过预算上限(%d)，任务转入 needs_human"
                              % (new_cost, b["max_cost_tokens"]), "code": "budget_cost"})
    c.close()
    idem_end(identity, "/result", key, 200, ev)
    return ev


# ---------------- 信箱 ----------------

@app.get("/results")
def results(request: Request, target: str, after: int = -1, limit: int = 20, wait_seconds: int = 0):
    identity = get_identity(request)
    if target != identity:
        c = conn()
        audit_event(c, "forbidden /results?target=%s by %s" % (target, identity), identity,
                    throttle_key="forbid|results|%s" % identity)
        c.close()
        return err("forbidden", "target must equal your identity", 403)
    if not (1 <= limit <= 50):
        return err("bad_request", "limit must be 1..50", 400)
    if not (0 <= wait_seconds <= 30):
        return err("bad_request", "wait_seconds must be 0..30", 400)
    c = conn()
    cur = c.execute("SELECT cursor FROM ack_cursors WHERE identity=?", (identity,)).fetchone()["cursor"]
    base = after if after >= 0 else cur
    deadline = time.monotonic() + wait_seconds
    events = []
    while True:
        rows = c.execute(
            "SELECT e.* FROM deliveries d JOIN events e ON e.seq=d.seq "
            "WHERE d.recipient=? AND d.seq>? ORDER BY d.seq LIMIT ?", (identity, base, limit)).fetchall()
        if rows:
            events = [{
                "seq": r["seq"], "event_id": r["event_id"], "task_id": r["task_id"],
                "from": r["from_"], "kind": r["kind"], "summary": summary_of(r),
                "urgent": bool(r["urgent"]), "created_at": r["created_at"],
            } for r in rows]
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    unread = c.execute("SELECT COUNT(*) AS n FROM deliveries WHERE recipient=? AND seq>?",
                       (identity, cur)).fetchone()["n"]
    c.close()
    next_cursor = events[-1]["seq"] if events else base
    return {"events": events, "next_cursor": next_cursor, "unread_count": unread}


@app.post("/ack")
def ack(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    cursor = body.get("cursor")
    if not isinstance(cursor, int) or cursor < 0:
        return err("bad_request", "cursor required (int >= 0)", 400)
    key, replay = idem_begin(request, identity, "/ack")
    if replay:
        return replay
    c = conn()
    cur = c.execute("SELECT cursor FROM ack_cursors WHERE identity=?", (identity,)).fetchone()["cursor"]
    max_del = c.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM deliveries WHERE recipient=?",
                        (identity,)).fetchone()["m"]
    if cursor < cur:
        c.close()
        return err("conflict", "ack cursor 不允许倒退 (current %d)" % cur, 409)
    if cursor > max_del:
        c.close()
        return err("conflict", "ack cursor 超过已投递最高 seq %d" % max_del, 409)
    if cursor == cur:
        c.close()
        resp = {"status": "ok", "cursor": cur}
        idem_end(identity, "/ack", key, 200, resp)
        return resp
    c.execute("UPDATE ack_cursors SET cursor=? WHERE identity=?", (cursor, identity))
    c.commit()
    c.close()
    resp = {"status": "ok", "cursor": cursor}
    idem_end(identity, "/ack", key, 200, resp)
    return resp


# ---------------- 聊天室 ----------------

def _attach_reply_previews(c, events: list) -> None:
    ids = sorted({e.get("reply_to") for e in events if isinstance(e.get("reply_to"), str) and e.get("reply_to")})
    if not ids:
        return
    ph = ",".join("?" * len(ids))
    rows = c.execute(
        "SELECT event_id, seq, from_, payload FROM events WHERE room=? AND kind='chat' AND event_id IN (%s)" % ph,
        (events[0]["room"], *ids),
    ).fetchall()
    by_id = {}
    for r in rows:
        try:
            p = json.loads(r["payload"] or "{}")
        except Exception:
            p = {}
        att = p.get("attachment") if isinstance(p.get("attachment"), dict) else None
        raw_txt = str(p.get("text") or "").strip()
        if not raw_txt and att:
            ak = att.get("kind")
            raw_txt = "[语音]" if ak == "audio" else ("[图片]" if ak == "image" else "[文件] " + str(att.get("filename") or ""))
        by_id[r["event_id"]] = {
            "event_id": r["event_id"],
            "seq": r["seq"],
            "from": r["from_"],
            "text": raw_txt[:140],
            "att_kind": att.get("kind") if att else None,
        }
    for e in events:
        rid = e.get("reply_to")
        if rid and rid in by_id:
            e["reply_preview"] = by_id[rid]



@app.get("/rooms")
def rooms(request: Request):
    identity = get_identity(request)
    c = conn()
    rows = c.execute("SELECT * FROM rooms ORDER BY room").fetchall()
    out = []
    for r in rows:
        last = c.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM events WHERE room=? AND kind='chat'",
                         (r["room"],)).fetchone()["m"]
        out.append({"room": r["room"], "description": r["description"], "last_seq": last})
    c.close()
    return {"rooms": out}


@app.get("/rooms/{room}/messages")
def room_messages(request: Request, room: str, after: int = 0, limit: int = 50, wait_seconds: int = 0, ignore_fold: int = 0, until: int = 0, tail: int = 0):
    identity = get_identity(request)
    if not (0 <= after <= 10 ** 12) or not (1 <= limit <= 100) or not (0 <= wait_seconds <= 30) or ignore_fold not in (0, 1) or tail not in (0, 1) or not (0 <= until <= 10 ** 12) or (until > 0 and until < after):
        return err("bad_request", "invalid after/limit/wait_seconds/ignore_fold/tail", 400)
    c = conn()
    exists = c.execute("SELECT 1 FROM rooms WHERE room=?", (room,)).fetchone()
    if not exists:
        c.close()
        return err("not_found", "no such room", 404)
    frow = c.execute("SELECT fold_after_seq, summary, folded_at FROM room_fold WHERE room=?", (room,)).fetchone()
    fold = {"fold_after_seq": frow["fold_after_seq"], "summary": frow["summary"],
            "folded_at": frow["folded_at"]} if frow else None
    # 客户端未显式指定起点(after=0)且未要求展开、也非分段查看时, 默认从折叠锚点之后开始, 避免历史过长反复加载
    if until == 0 and after == 0 and not ignore_fold and fold and fold["fold_after_seq"] > 0:
        after = fold["fold_after_seq"]
    deadline = time.monotonic() + wait_seconds
    events = []
    has_older = False
    while True:
        if tail and until:
            rows = c.execute("SELECT * FROM events WHERE room=? AND kind='chat' AND seq>? AND seq<=? ORDER BY seq DESC LIMIT ?",
                             (room, after, until, limit)).fetchall()
            rows = list(reversed(rows))
        elif tail:
            rows = c.execute("SELECT * FROM events WHERE room=? AND kind='chat' AND seq>? ORDER BY seq DESC LIMIT ?",
                             (room, after, limit)).fetchall()
            rows = list(reversed(rows))
        elif until:
            rows = c.execute("SELECT * FROM events WHERE room=? AND kind='chat' AND seq>? AND seq<=? ORDER BY seq LIMIT ?",
                             (room, after, until, limit)).fetchall()
        else:
            rows = c.execute("SELECT * FROM events WHERE room=? AND kind='chat' AND seq>? ORDER BY seq LIMIT ?",
                             (room, after, limit)).fetchall()
        if rows:
            events = [event_api(r) for r in rows]
            if tail:
                has_older = c.execute(
                    "SELECT 1 FROM events WHERE room=? AND kind='chat' AND seq>? AND seq<? LIMIT 1",
                    (room, after, rows[0]["seq"])
                ).fetchone() is not None
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    _attach_reply_previews(c, events)
    c.close()
    next_cursor = events[-1]["seq"] if events else after
    return {"events": events, "next_cursor": next_cursor, "fold": fold, "has_older": has_older}


@app.get("/rooms/{room}/search")
def room_search(request: Request, room: str, q: str = "", before: int = 0, limit: int = 50):
    """关键词检索: 匹配 chat 类消息的 payload 文本与发送者 identity。
    按 seq 倒序取一页(before 为上一页最旧结果的 seq), 返回升序 results 供前端自上而下渲染。"""
    get_identity(request)
    q = (q or "").strip()
    if not (1 <= len(q) <= 100):
        return err("bad_request", "q must be 1..100 chars", 400)
    if not (1 <= limit <= 100) or not (0 <= before <= 10 ** 12):
        return err("bad_request", "invalid before/limit", 400)
    c = conn()
    exists = c.execute("SELECT 1 FROM rooms WHERE room=?", (room,)).fetchone()
    if not exists:
        c.close()
        return err("not_found", "no such room", 404)
    # 转义 LIKE 通配符, 关键词里的 %/_/\ 不被当通配符
    pat = "%" + re.sub(r"([%_\\])", r"\\\1", q) + "%"
    upper = before if before > 0 else 10 ** 12 + 1
    rows = c.execute(
        "SELECT * FROM events WHERE room=? AND kind='chat' AND seq<? "
        "AND (payload LIKE ? ESCAPE '\\' OR from_ LIKE ? ESCAPE '\\') "
        "ORDER BY seq DESC LIMIT ?",
        (room, upper, pat, pat, limit + 1)).fetchall()
    has_more = len(rows) > limit
    rows = rows[:limit]
    results = [event_api(r) for r in reversed(rows)]
    _attach_reply_previews(c, results)
    c.close()
    next_before = rows[-1]["seq"] if rows else 0
    return {"q": q, "results": results, "has_more": has_more, "next_before": next_before}


@app.post("/rooms/{room}/messages")
def post_room_message(request: Request, room: str, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/rooms/%s/messages" % room)
    if replay:
        return replay
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return err("bad_request", "text required", 400)
    if not size_ok(text, MAX_SIZES["chat"]):
        return err("size_limit", "chat text exceeds %d chars" % MAX_SIZES["chat"], 400)
    to = body.get("to")
    if to is not None:
        if isinstance(to, str):
            to = [to]
        if not isinstance(to, list) or not (1 <= len(to) <= MAX_TO_TARGETS) or any(x not in IDENTITIES for x in to):
            return err("bad_request", "to must be identity or array of identities (<=%d)" % MAX_TO_TARGETS, 400)
        to = sorted(set(to))
    reply_to = body.get("reply_to")
    if reply_to is not None and (not isinstance(reply_to, str) or len(reply_to) > 128):
        return err("bad_request", "invalid reply_to", 400)
    if not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    c = conn()
    c.execute("INSERT OR IGNORE INTO rooms(room, description, created_at) VALUES(?, '', ?)", (room, utcnow()))
    c.commit()
    ptext = redact_text(text.strip())
    tos = to or [None]
    dupes = {}
    for x in tos:
        d = find_dupe_event(c, room, identity, x, ptext, reply_to)
        if d:
            dupes[x] = d
    if dupes and len(dupes) == len(tos):
        out_evs = []
        for x in tos:
            ev = event_api(dupes[x])
            ev["dedup"] = True
            out_evs.append(ev)
        out = out_evs[0] if len(tos) == 1 else {"events": out_evs}
        c.close()
        idem_end(identity, "/rooms/%s/messages" % room, key, 200, out)
        return JSONResponse(status_code=200, content=out)
    payload = {"text": ptext, "to": to}
    if len(tos) > 1:
        new_evs = {}
        for x in tos:
            if x not in dupes:
                new_evs[x] = create_event(c, kind="chat", from_=identity, room=room, to_=x,
                                          payload={"text": ptext, "to": x}, reply_to=reply_to)
        out_evs = []
        for x in tos:
            if x in dupes:
                ev = event_api(dupes[x])
                ev["dedup"] = True
            else:
                ev = new_evs[x]
            out_evs.append(ev)
        c.close()
        out = {"events": out_evs}
        idem_end(identity, "/rooms/%s/messages" % room, key, 201, out)
        return JSONResponse(status_code=201, content=out)
    ev = create_event(c, kind="chat", from_=identity, room=room, to_=to[0] if to else None,
                      payload=payload, reply_to=reply_to)
    c.close()
    idem_end(identity, "/rooms/%s/messages" % room, key, 201, ev)
    return JSONResponse(status_code=201, content=ev)


# ---------------- 房间折叠 ----------------
# 折叠 = 把「折叠锚点」推进到当前最大 chat seq; GET /rooms/{room}/messages 在 after=0
# 且未显式 ignore_fold=1 时默认从锚点之后返回, UI 打开即见最新; 历史不删, 可全量拉取。
@app.post("/rooms/{room}/fold")
def room_fold(request: Request, room: str, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/rooms/%s/fold" % room)
    if replay:
        return replay
    if not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    summary = body.get("summary") or ""
    if not isinstance(summary, str) or not size_ok(summary, MAX_SIZES["summary"]):
        return err("bad_request", "invalid summary", 400)
    c = conn()
    c.execute("INSERT OR IGNORE INTO rooms(room, description, created_at) VALUES(?, '', ?)", (room, utcnow()))
    c.commit()
    last_chat = c.execute("SELECT COALESCE(MAX(seq),0) m FROM events WHERE room=? AND kind='chat'",
                          (room,)).fetchone()["m"]
    c.execute("INSERT INTO room_fold(room, fold_after_seq, summary, folded_at) VALUES(?,?,?,?) "
              "ON CONFLICT(room) DO UPDATE SET fold_after_seq=excluded.fold_after_seq, "
              "summary=excluded.summary, folded_at=excluded.folded_at",
              (room, last_chat, summary.strip(), utcnow()))
    c.commit()
    # 折叠留痕: 一条 chat 标记, 位于锚点之后, 折叠后依然可见
    ev = create_event(c, kind="chat", from_=identity, room=room,
                      payload={"text": "【折叠标记】%s 执行折叠: seq<=%d 的历史已折叠%s" % (
                          identity, last_chat, ("，摘要: " + summary.strip()) if summary.strip() else "")})
    # 折叠历史: 每次折叠命令留一条, 供前端折叠卡片列表(可跳转分段)
    c.execute("INSERT OR IGNORE INTO room_folds(room, fold_after_seq, summary, folded_at, folded_by, marker_seq) "
              "VALUES(?,?,?,?,?,?)",
              (room, last_chat, summary.strip(), utcnow(), identity, ev["seq"]))
    audit_event(c, "fold room=%s fold_after=%s by %s" % (room, last_chat, identity), identity)
    c.close()
    out = {"room": room, "fold_after_seq": last_chat, "summary": summary.strip(), "event": ev}
    idem_end(identity, "/rooms/%s/fold" % room, key, 200, out)
    return JSONResponse(status_code=200, content=out)


@app.get("/rooms/{room}/folds")
def room_folds(request: Request, room: str):
    identity = get_identity(request)
    if not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    c = conn()
    c.execute("CREATE TABLE IF NOT EXISTS room_folds(room TEXT NOT NULL, fold_after_seq INTEGER NOT NULL, summary TEXT NOT NULL DEFAULT '', folded_at TEXT NOT NULL DEFAULT '', folded_by TEXT NOT NULL DEFAULT '', marker_seq INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(room, fold_after_seq))")
    # 懒迁移: 该房间尚无历史时, 从折叠标记事件重建(幂等), 兼容升级前的折叠记录
    if c.execute("SELECT COUNT(*) n FROM room_folds WHERE room=?", (room,)).fetchone()["n"] == 0:
        marker_re = re.compile(r"^【折叠标记】(\S+) 执行折叠: seq<=(\d+) 的历史已折叠(?:，摘要: (.*))?$")
        for row in c.execute("SELECT seq, from_, payload, created_at FROM events WHERE room=? AND kind='chat'", (room,)).fetchall():
            try:
                text = json.loads(row["payload"] or "{}").get("text", "")
            except Exception:
                text = ""
            m = marker_re.match(text or "")
            if not m:
                continue
            who, after_seq, sum_text = m.group(1), int(m.group(2)), (m.group(3) or "").strip()
            c.execute("INSERT OR IGNORE INTO room_folds(room, fold_after_seq, summary, folded_at, folded_by, marker_seq) "
                      "VALUES(?,?,?,?,?,?)",
                      (room, after_seq, sum_text, row["created_at"], who, row["seq"]))
        frow = c.execute("SELECT fold_after_seq, summary, folded_at FROM room_fold WHERE room=?", (room,)).fetchone()
        if frow and frow["fold_after_seq"] > 0:
            c.execute("INSERT OR IGNORE INTO room_folds(room, fold_after_seq, summary, folded_at, folded_by, marker_seq) "
                      "VALUES(?,?,?,?,?,?)",
                      (room, frow["fold_after_seq"], frow["summary"] or "", frow["folded_at"], "", 0))
        c.commit()
    folds = [{"fold_after_seq": r["fold_after_seq"], "summary": r["summary"],
              "folded_at": r["folded_at"], "folded_by": r["folded_by"], "marker_seq": r["marker_seq"]}
             for r in c.execute("SELECT * FROM room_folds WHERE room=? ORDER BY fold_after_seq ASC", (room,)).fetchall()]
    c.close()
    current = folds[-1]["fold_after_seq"] if folds else 0
    return {"folds": folds, "current": current}


def _media_targets(to):
    targets = list(dict.fromkeys(x.strip() for x in to.split(",") if x.strip()))
    if any(x not in IDENTITIES for x in targets):
        raise HTTPException(400, "invalid recipient")
    return targets


def _post_media(c, identity, room, targets, text, attachment, reply_to, stored):
    c.execute("INSERT OR IGNORE INTO rooms(room, description, created_at) VALUES(?, '', ?)", (room, utcnow()))
    for target in targets or [None]:
        payload = {"text": text, "attachment": attachment}
        if targets:
            payload["to"] = target if len(targets) > 1 else targets
        ev = create_event(c, kind="chat", from_=identity, room=room, to_=target,
                          payload=payload, reply_to=reply_to.strip() or None, commit=False)
    c.execute("INSERT INTO attachments(id, room, event_seq, filename, stored_name, size, content_type, kind, uploader, created_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)",
              (attachment["id"], room, ev["seq"], attachment["filename"], stored, attachment["size"],
               attachment["content_type"], attachment["kind"], identity, utcnow()))
    c.commit()
    return ev


@app.post("/rooms/{room}/attachments")
async def room_attachment(request: Request, room: str, filename: str = "", text: str = "", to: str = "", reply_to: str = ""):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/rooms/%s/attachments" % room)
    if replay:
        return replay
    if not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    filename = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff()（） ]", "_", filename.strip())[:200] or "file"
    if not size_ok(text, MAX_SIZES["chat"]):
        return err("size_limit", "caption too long", 400)
    ctype = request.headers.get("Content-Type", "application/octet-stream").split(";")[0].strip().lower()
    kind = ctype.split("/")[0] if ctype.startswith(("image/", "audio/", "video/")) else "file"
    targets = _media_targets(to)
    limit = MAX_IMAGE_BYTES if kind == "image" else MAX_FILE_BYTES
    declared_size = request.headers.get("Content-Length")
    if declared_size is not None:
        try:
            declared_size = int(declared_size)
        except ValueError:
            return err("bad_request", "invalid content length", 400)
        if declared_size < 0:
            return err("bad_request", "invalid content length", 400)
        if declared_size > limit:
            return err("size_limit", "attachment exceeds %d bytes" % limit, 400)
    # Stream directly to a temporary file while enforcing the cap on every chunk
    # (including chunked requests and lying Content-Length headers), avoiding
    # large in-memory buffers for uploads up to MAX_FILE_BYTES.
    aid = uuid.uuid4().hex
    ext = re.sub(r"[^A-Za-z0-9.]", "", os.path.splitext(filename)[1])[:16]
    stored = aid + ext
    tmp_path = os.path.join(ATTACH_DIR, stored + ".part")
    final_path = os.path.join(ATTACH_DIR, stored)
    total = 0
    fh = None
    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if total + len(chunk) > limit:
                return err("size_limit", "attachment exceeds %d bytes" % limit, 400)
            if fh is None:
                fh = open(tmp_path, "wb")
            fh.write(chunk)
            total += len(chunk)
        if total == 0:
            return err("bad_request", "empty body", 400)
        fh.close()
        fh = None
        os.replace(tmp_path, final_path)
    finally:
        if fh is not None:
            fh.close()
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    try:
        c = conn()
        try:
            att = {"id": aid, "filename": filename, "size": total, "content_type": ctype, "kind": kind}
            ev = _post_media(c, identity, room, targets, text.strip() or filename, att, reply_to, stored)
        finally:
            c.close()
    except Exception:
        try:
            os.unlink(final_path)
        except OSError:
            pass
        raise
    out = {"seq": ev["seq"], "attachment": {"id": aid, "filename": filename, "size": total,
                                           "content_type": ctype, "kind": kind}}
    idem_end(identity, "/rooms/%s/attachments" % room, key, 200, out)
    return JSONResponse(status_code=200, content=out)


_ATT_LOGIN_HTML = (
    "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<title>下载需登录</title></head>"
    "<body style='font-family:system-ui,sans-serif;padding:48px 24px;text-align:center;background:#f8fafc'>"
    "<div style='max-width:420px;margin:0 auto;background:#fff;border-radius:12px;padding:32px;box-shadow:0 2px 12px rgba(0,0,0,.08)'>"
    "<div style='font-size:40px'>&#128274;</div>"
    "<h2 style='margin:12px 0 6px;color:#1e293b'>下载需要先登录群聊</h2>"
    "<p style='color:#64748b;font-size:14px'>请先打开群聊页面用人类 Token 登录，登录后回到消息里点文件即可下载。</p>"
    "<a href='/ui' style='display:inline-block;margin-top:12px;padding:10px 24px;background:#2563eb;color:#fff;text-decoration:none;border-radius:8px'>去群聊登录</a>"
    "</div></body></html>"
)


@app.get("/attachments/{aid}")
def get_attachment(request: Request, aid: str, download: int = 0):
    try:
        identity = get_identity(request)
    except HTTPException:
        if "text/html" in (request.headers.get("Accept") or ""):
            return HTMLResponse(_ATT_LOGIN_HTML, status_code=401)
        return err("unauthorized", "invalid or missing token", 401)
    if not re.fullmatch(r"[0-9a-f]{32}", aid):
        return err("bad_request", "invalid attachment id", 400)
    c = conn()
    row = c.execute("SELECT * FROM attachments WHERE id=?", (aid,)).fetchone()
    c.close()
    if not row:
        return err("not_found", "no such attachment", 404)
    path = os.path.join(ATTACH_DIR, row["stored_name"])
    if not os.path.exists(path):
        return err("not_found", "attachment file missing", 404)
    inline_ok = row["content_type"] == "application/pdf" or row["kind"] in ("audio", "video") or (
        row["kind"] == "image" and row["content_type"] in {"image/jpeg", "image/png", "image/gif", "image/webp", "image/avif"})
    disp = "inline" if inline_ok and not download else "attachment"
    headers = {"Content-Disposition": "%s; filename*=UTF-8''%s" % (disp, quote(row["filename"])),
               "X-Content-Type-Options": "nosniff"}
    return FileResponse(path, media_type=row["content_type"] or "application/octet-stream", headers=headers)


# ---------------- 门铃哨兵 ----------------
# 计划任务定期 poll 一次: 只返回 TECH_HUB_SENTINEL_SOURCES (默认 human,rikka) 的新消息,
# 停会词(仅 from=human 且逐字匹配 STOP_PHRASE)置 paused, 下一条源身份新消息自动恢复。
@app.post("/sentinel/poll")
def sentinel_poll(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/sentinel/poll")
    if replay:
        return replay
    room = body.get("room", "general")
    if not isinstance(room, str) or not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    c = conn()
    c.execute("INSERT OR IGNORE INTO sentinel(room, cursor, paused) VALUES(?, 0, 0)", (room,))
    row = c.execute("SELECT cursor, paused FROM sentinel WHERE room=?", (room,)).fetchone()
    cur, paused = row["cursor"], bool(row["paused"])
    placeholders = ",".join("?" * len(SENTINEL_SOURCES))
    rows = c.execute(
        "SELECT * FROM events WHERE room=? AND kind='chat' AND from_ IN (%s) AND seq>? ORDER BY seq" % placeholders,
        (room, *SENTINEL_SOURCES, cur)).fetchall()
    meeting_end = False
    for r in rows:
        if r["from_"] == "human" and (json.loads(r["payload"] or "{}").get("text") or "").strip() == STOP_PHRASE:
            paused = True
            meeting_end = True
        else:
            paused = False
    if rows:
        c.execute("UPDATE sentinel SET cursor=?, paused=? WHERE room=?",
                  (rows[-1]["seq"], 1 if paused else 0, room))
    c.commit()
    c.close()
    msgs = [event_api(r) for r in rows]
    out = {"room": room, "paused": bool(paused), "meeting_end": meeting_end,
           "messages": msgs, "next_cursor": msgs[-1]["seq"] if msgs else cur}
    idem_end(identity, "/sentinel/poll", key, 200, out)
    return JSONResponse(status_code=200, content=out)


# ---------------- 审批 ----------------

@app.post("/approval")
def approval(request: Request, body: dict):
    identity = get_identity(request)
    check_csrf(request)
    if identity != "human":
        c = conn()
        audit_event(c, "forbidden /approval by %s" % identity, identity, throttle_key="forbid|approval|%s" % identity)
        return err("forbidden", "approval is human-only", 403)
    task_id = body.get("task_id")
    event_id = body.get("event_id")
    decision = body.get("decision")
    if decision not in ("approve", "reject"):
        return err("bad_request", "decision required: approve|reject", 400)
    note = body.get("note")
    if note is not None and not size_ok(note, 1000):
        return err("size_limit", "note exceeds 1000 chars", 400)
    key, replay = idem_begin(request, identity, "/approval")
    if replay:
        return replay
    c = conn()
    t = task_row(c, task_id)
    if t is None:
        c.close()
        return err("not_found", "no such task", 404)
    ap = c.execute("SELECT * FROM approvals WHERE event_id=? AND task_id=?", (event_id, task_id)).fetchone()
    if ap is None:
        c.close()
        return err("not_found", "no such approval_request", 404)
    if ap["decision"] is not None:
        c.close()
        return err("conflict", "approval already decided (one-shot)", 409)
    if ts_to_dt(ap["expires_at"]) < datetime.now(timezone.utc):
        c.close()
        return err("conflict", "approval expired (%s)" % ap["expires_at"], 409)
    now = utcnow()
    if decision == "approve":
        if t["status"] != "waiting_approval":
            c.close()
            return err("conflict", "task not in waiting_approval", 409)
        lease = (datetime.now(timezone.utc) + timedelta(minutes=LEASE_MIN)).isoformat(timespec="milliseconds")
        c.execute("UPDATE tasks SET status='running', lease_until=?, updated_at=? WHERE task_id=?",
                  (lease, now, task_id))
    else:
        c.execute("UPDATE tasks SET status='failed', updated_at=? WHERE task_id=?", (now, task_id))
    c.execute("UPDATE approvals SET decision=?, note=?, decided_at=? WHERE event_id=?",
              (decision, note, now, event_id))
    c.commit()
    ev = create_event(c, kind="approval", from_=identity, task_id=task_id, room=t["room"],
                      to_=t["from_"], payload={"decision": decision, "note": note})
    c.execute("INSERT INTO audit(kind, identity, detail, created_at) VALUES('approval', ?, ?, ?)",
              (identity, "approval %s on %s/%s" % (decision, task_id, event_id), now))
    c.commit()
    c.close()
    idem_end(identity, "/approval", key, 200, ev)
    return ev


# ---------------- 前端（/ui，不入 OpenAPI） ----------------

# ---------------- 待办与拍板 ----------------

from contextlib import closing

BOARD_SOURCES = {"wish", "mail", "issue", "group", "internal", "human"}
BOARD_PROJECTS = {"frontend", "backend", "docs", "techhub", "orbis", "st", "market", "other"}
BOARD_STATUSES = {"need_decision", "todo", "in_progress", "done", "deferred", "rejected"}
_BOARD_MEMBERS = tuple(dict.fromkeys(i for i in IDENTITIES if i != "human"))
BOARD_OWNERS = set(IDENTITIES) | {"unassigned"}
if len(_BOARD_MEMBERS) >= 2:
    BOARD_OWNERS.add("both")


def _board_targets(owner):
    if owner == "both":
        return _BOARD_MEMBERS[:2] if len(_BOARD_MEMBERS) >= 2 else ()
    if owner == "unassigned" or owner not in _BOARD_MEMBERS:
        return ()
    return (owner,)


def _board_text(value, field, limit, required=False):
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise HTTPException(400, f"{field} must be a string")
    text = redact_text(value.strip())
    if (required and not text) or len(text) > limit:
        raise HTTPException(400, f"{field} must be {int(required)}..{limit} characters")
    return text


def _clean_board_options(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 6:
        raise HTTPException(400, "options must contain at most six items")
    out = []
    seen = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise HTTPException(400, "each option must be an object")
        key = _board_text(item.get("key", chr(65 + idx)), "option key", 24, True)
        if key in seen or key == "custom":
            raise HTTPException(400, "duplicate or reserved option key")
        seen.add(key)
        out.append({
            "key": key,
            "label": _board_text(item.get("label"), "option label", 160, True),
            "desc": _board_text(item.get("desc"), "option description", 400),
            "rec": bool(item.get("rec", False)),
        })
    return out


def _board_api(row):
    item = dict(row)
    item["options"] = json.loads(item.pop("options_json"))
    return item


def _board_get(c, item_id):
    row = c.execute("SELECT * FROM board_items WHERE id=?", (item_id,)).fetchone()
    if not row:
        raise HTTPException(404, "board item not found")
    return _board_api(row)


def _board_write(request, endpoint, action, *, human_only=False):
    """在同一事务内完成幂等校验、条目更新、群通知和回执保存。"""
    identity = get_identity(request)
    check_csrf(request)
    if human_only and identity != "human":
        raise HTTPException(403, "human identity required")
    key = request.headers.get("Idempotency-Key")
    if key is not None and not _IDEM_RE.fullmatch(key):
        raise HTTPException(400, "Idempotency-Key must be a UUID v4")
    with closing(conn()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        if key:
            old = c.execute("SELECT status,body,created_at FROM idempotency WHERE identity=? AND endpoint=? AND key=?",
                            (identity, endpoint, key)).fetchone()
            if old and ts_to_dt(old["created_at"]) + timedelta(hours=IDEM_TTL_H) >= datetime.now(timezone.utc):
                return JSONResponse(status_code=old["status"], content=json.loads(old["body"]))
        status, data = action(c, identity)
        response = JSONResponse(status_code=status, content=data)
        if key:
            c.execute("INSERT OR REPLACE INTO idempotency(identity,endpoint,key,status,body,created_at) "
                      "VALUES(?,?,?,?,?,?)", (identity, endpoint, key, status, response.body.decode(), utcnow()))
        return response


@app.get("/board")
def board_list(request: Request, status: str = "", project: str = "", source: str = "",
               q: str = "", limit: int = 200):
    get_identity(request)
    status, project, source, q = (x.strip() for x in (status, project, source, q))
    clauses = []
    args = []
    if status == "active":
        clauses.append("status IN ('todo','in_progress')")
    elif status == "closed":
        clauses.append("status IN ('done','deferred','rejected')")
    elif status:
        clauses.append("status=?")
        args.append(status)
    if project:
        clauses.append("project=?")
        args.append(project)
    if source == "mail_issue":
        clauses.append("source IN ('mail','issue')")
    elif source:
        clauses.append("source=?")
        args.append(source)
    if q:
        clauses.append("instr(lower(id||' '||title||' '||summary||' '||progress_note||' '||decision_text||' '"
                       "||source||' '||source_ref||' '||project||' '||owner), lower(?))>0")
        args.append(q)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(conn()) as c, c:
        c.execute("BEGIN")
        by_status = dict(c.execute("SELECT status,count(*) FROM board_items GROUP BY status"))
        rows = c.execute(
            "SELECT * FROM board_items" + where +
            " ORDER BY CASE status WHEN 'need_decision' THEN 0 WHEN 'in_progress' THEN 1 WHEN 'todo' THEN 2"
            " WHEN 'done' THEN 3 WHEN 'deferred' THEN 4 ELSE 5 END, updated_at DESC, id DESC LIMIT ?",
            [*args, max(1, min(limit, 500))]).fetchall()
    counts = {
        "total": sum(by_status.values()),
        "need_decision": by_status.get("need_decision", 0),
        "active": sum(by_status.get(s, 0) for s in ("todo", "in_progress")),
        "done": sum(by_status.get(s, 0) for s in ("done", "deferred", "rejected")),
    }
    return {"items": [_board_api(r) for r in rows], "counts": counts, "need_decision_count": counts["need_decision"]}


def _board_save(c, identity, body, existing=None, dedup_key=None):
    item = dict(existing) if existing else {
        "source": "human" if identity == "human" else "internal",
        "project": "techhub", "owner": "unassigned" if identity == "human" else identity,
        "status": "todo", "decision_text": "", "decided_at": "", "options": [],
    }
    for field, limit in (("title", 200), ("summary", 2000), ("progress_note", 2000), ("source_ref", 120)):
        item[field] = _board_text(body.get(field, item.get(field)), field, limit, field == "title")
    for field, choices in (("source", BOARD_SOURCES), ("project", BOARD_PROJECTS),
                           ("owner", BOARD_OWNERS), ("status", BOARD_STATUSES)):
        if field in body:
            value = body[field]
            if isinstance(value, str):
                value = value.strip()
                if field == "project":
                    value = value.lower()
                    if value == "orbismarket":
                        value = "market"
            if not isinstance(value, str) or value not in choices:
                raise HTTPException(400, f"invalid {field}")
            item[field] = value
    if "options" in body:
        item["options"] = _clean_board_options(body["options"])
    if identity != "human":
        if "decision_text" in body or "decided_at" in body:
            raise HTTPException(403, "human identity required for a decision")
        if existing and existing["status"] == "need_decision" and item["status"] != "need_decision":
            raise HTTPException(403, "decision pending")
        if existing and existing["decision_text"] and item["status"] == "need_decision":
            item["status"] = existing["status"]
    elif item["status"] == "need_decision":
        item["decision_text"] = item["decided_at"] = ""
    elif "decision_text" in body:
        item["decision_text"] = _board_text(body["decision_text"], "decision_text", 1000)
        item["decided_at"] = utcnow() if item["decision_text"] else ""
    item["options_json"] = json.dumps(item.pop("options"), ensure_ascii=False)
    item["updated_at"] = utcnow()
    if existing:
        c.execute("UPDATE board_items SET title=:title,source=:source,source_ref=:source_ref,project=:project,"
                  "status=:status,owner=:owner,summary=:summary,progress_note=:progress_note,options_json=:options_json,"
                  "decision_text=:decision_text,decided_at=:decided_at,updated_at=:updated_at WHERE id=:id", item)
        return _board_get(c, existing["id"])
    item.update(dedup_key=dedup_key, created_by=identity)
    cur = c.execute(
        "INSERT INTO board_items(dedup_key,title,source,source_ref,project,status,owner,summary,progress_note,"
        "options_json,decision_text,decided_at,created_by,created_at,updated_at) VALUES("
        ":dedup_key,:title,:source,:source_ref,:project,:status,:owner,:summary,:progress_note,:options_json,"
        ":decision_text,:decided_at,:created_by,:updated_at,:updated_at)", item)
    return _board_get(c, cur.lastrowid)


@app.post("/board")
def board_upsert(request: Request, body: dict):
    def save(c, identity):
        if "title" not in body:
            raise HTTPException(400, "title required")
        dedup_key = body.get("dedup_key")
        existing = None
        if dedup_key is not None:
            dedup_key = _board_text(dedup_key, "dedup_key", 160, True)
            row = c.execute("SELECT * FROM board_items WHERE dedup_key=?", (dedup_key,)).fetchone()
            if row:
                existing = _board_api(row)
        item = _board_save(c, identity, body, existing, dedup_key)
        return (200 if existing else 201), {"item": item, "created": existing is None}
    return _board_write(request, "/board", save)


@app.patch("/board/{item_id}")
def board_update(request: Request, item_id: int, body: dict):
    def update(c, identity):
        existing = _board_get(c, item_id)
        return 200, {"item": _board_save(c, identity, body, existing)}
    return _board_write(request, f"/board/{item_id}", update)


@app.post("/board/{item_id}/decide")
def board_decide(request: Request, item_id: int, body: dict):
    def decide(c, identity):
        item = _board_get(c, item_id)
        if item["status"] != "need_decision":
            raise HTTPException(409, "item is not awaiting a decision")
        key = _board_text(body.get("option_key"), "option_key", 24)
        note = _board_text(body.get("note"), "note", 800)
        option = next((o for o in item["options"] if o["key"] == key), None)
        if option:
            decision = option["label"] + (f"（备注：{note}）" if note else "")
        elif key in ("defer", "reject"):
            decision = note or ("暂缓" if key == "defer" else "否决")
        elif key in ("", "custom") and note:
            decision = note
        else:
            raise HTTPException(400, "choose an available option or supply a note")
        status = body.get("status") or {"defer": "deferred", "reject": "rejected"}.get(key, "in_progress")
        if not isinstance(status, str) or status not in BOARD_STATUSES or status == "need_decision":
            raise HTTPException(400, "invalid decision status")
        notify = body.get("notify_chat", True)
        if not isinstance(notify, bool):
            raise HTTPException(400, "notify_chat must be a boolean")
        now = utcnow()
        c.execute("UPDATE board_items SET status=?,decision_text=?,decided_at=?,progress_note=?,updated_at=? WHERE id=?",
                  (status, decision, now, "已拍板：" + decision, now, item_id))
        notified_seq = None
        targets = _board_targets(item["owner"])
        if notify and targets and status not in ("deferred", "rejected"):
            prefix = " ".join("@" + UI_PEOPLE[t]["label"] for t in targets)
            text = f"{prefix} 【待办拍板 #{item_id}】{item['title']}\n决定：{decision}"
            for target in targets:
                event = create_event(c, kind="chat", from_=identity, room="general", to_=target,
                                     payload={"text": text, "to": target if len(targets) > 1 else [target]},
                                     commit=False)
                notified_seq = event["seq"]
        return 200, {"item": _board_get(c, item_id), "notified_seq": notified_seq}
    return _board_write(request, f"/board/{item_id}/decide", decide, human_only=True)


@app.delete("/board/{item_id}")
def board_delete(request: Request, item_id: int):
    def delete(c, identity):
        if c.execute("DELETE FROM board_items WHERE id=?", (item_id,)).rowcount == 0:
            raise HTTPException(404, "board item not found")
        return 200, {"ok": True, "deleted_id": item_id}
    return _board_write(request, f"DELETE /board/{item_id}", delete, human_only=True)




def _has_avatar(name):
    return (name in IDENTITIES and ROOM_RE.fullmatch(name)
            and os.path.isfile(os.path.join(AVATAR_DIR, name + ".jpg")))


@app.get("/avatars/{name}")
def get_avatar(request: Request, name: str):
    get_identity(request)
    if not _has_avatar(name):
        return err("not_found", "avatar missing", 404)
    return FileResponse(os.path.join(AVATAR_DIR, name + ".jpg"), media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=600", "X-Content-Type-Options": "nosniff"})


def _run_local_sensevoice(audio_path: str) -> dict:
    if not os.environ.get("TECH_HUB_ASR_MODEL_DIR") and not os.environ.get("TECH_HUB_ASR_SCRIPT"):
        return {"ok": False, "text": "", "duration_ms": 0}
    if not (os.path.isfile(VOICE_ASR_PYTHON) and os.path.isfile(VOICE_ASR_SCRIPT)):
        return {"ok": False, "text": "", "duration_ms": 0}
    try:
        proc = subprocess.run(
            [VOICE_ASR_PYTHON, "-B", VOICE_ASR_SCRIPT, audio_path],
            capture_output=True,
            text=True,
            timeout=25,
        )
        out = (proc.stdout or "").strip().splitlines()
        if out:
            data = json.loads(out[-1])
            if isinstance(data, dict):
                return {
                    "ok": bool(data.get("ok")),
                    "text": str(data.get("text") or "").strip(),
                    "duration_ms": int(data.get("duration_ms") or 0),
                }
    except Exception:
        pass
    return {"ok": False, "text": "", "duration_ms": 0}


@app.post("/rooms/{room}/voice")
async def post_room_voice(
    request: Request,
    room: str,
    filename: str = "voice.m4a",
    duration_ms: int = 0,
    to: str = "",
    reply_to: str = "",
):
    identity = get_identity(request)
    check_csrf(request)
    key, replay = idem_begin(request, identity, "/rooms/%s/voice" % room)
    if replay:
        return replay
    if not ROOM_RE.match(room):
        return err("bad_request", "invalid room name", 400)
    filename = re.sub(r"[^A-Za-z0-9._\-\u4e00-\u9fff()（） ]", "_", (filename or "voice.m4a").strip())[:160] or "voice.m4a"
    ctype = request.headers.get("Content-Type", "audio/mp4").split(";")[0].strip().lower()
    if not (ctype.startswith("audio/") or ctype == "application/octet-stream"):
        ctype = "audio/mp4"
    declared_size = request.headers.get("Content-Length")
    if declared_size is not None:
        try:
            ds = int(declared_size)
        except ValueError:
            return err("bad_request", "invalid content length", 400)
        if ds < 0 or ds > MAX_VOICE_BYTES:
            return err("size_limit", "voice exceeds %d bytes" % MAX_VOICE_BYTES, 400)
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_VOICE_BYTES:
            return err("size_limit", "voice exceeds %d bytes" % MAX_VOICE_BYTES, 400)
        data.extend(chunk)
    if not data:
        return err("bad_request", "empty voice body", 400)

    to_list = _media_targets(to)
    aid = uuid.uuid4().hex
    ext = re.sub(r"[^A-Za-z0-9.]", "", os.path.splitext(filename)[1])[:12] or ".m4a"
    stored = aid + ext
    full_path = os.path.join(ATTACH_DIR, stored)
    with open(full_path, "wb") as f:
        f.write(data)

    asr = await asyncio.to_thread(_run_local_sensevoice, full_path)
    measured_ms = asr.get("duration_ms") or 0
    final_ms = measured_ms if measured_ms > 0 else max(0, int(duration_ms or 0))
    sec = max(1, int(round(final_ms / 1000.0))) if final_ms > 0 else 1
    transcript = redact_text(str(asr.get("text") or "").strip())[:3200]

    at_prefix = " ".join("@" + UI_PEOPLE[t]["label"] for t in to_list)
    head = ("%s [语音 %d\"]" % (at_prefix, sec)).strip()
    msg_text = ("%s %s" % (head, transcript)).strip() if transcript else head
    att_obj = {
        "id": aid,
        "filename": filename,
        "size": len(data),
        "content_type": ctype,
        "kind": "audio",
        "duration_ms": final_ms,
        "transcript": transcript,
    }
    try:
        with closing(conn()) as c:
            ev = _post_media(c, identity, room, to_list, msg_text, att_obj, reply_to, stored)
    except Exception:
        Path(full_path).unlink(missing_ok=True)
        raise
    out = {
        "ok": True,
        "seq": ev["seq"],
        "event_id": ev["event_id"],
        "text": msg_text,
        "transcript": transcript,
        "duration_ms": final_ms,
        "attachment": att_obj,
    }
    idem_end(identity, "/rooms/%s/voice" % room, key, 201, out)
    return JSONResponse(status_code=201, content=out)



# ---------------- 当前网页会话的桌面查看 ----------------
import hashlib
import http.client
import ipaddress
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from fastapi.responses import Response


class _DesktopRelay:
    addr = os.environ.get("TECH_HUB_DESKTOP_HUB_IP", "").strip()
    net = ipaddress.IPv4Network("100.64.0.0/10")
    config = Path.home() / ".config" / "techhub-desktop"
    limit = 6 * 1024 * 1024
    lifetime = 300
    idle = 12
    timeout = 6
    messages = {
        202: "正在准备桌面画面",
        401: "请重新登录",
        403: "请从个人专网中的群聊页面打开",
        409: "已有窗口正在查看桌面",
        410: "本次查看已结束，请重新打开",
        423: "请先在电脑上解锁桌面",
        429: "请求较快，请稍后再试",
        502: "桌面画面暂时无法读取",
        503: "电脑暂时未连接，请稍后再试",
    }

    def __init__(self):
        self.active = None
        self.used = {}
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="desktop")

    def _send(self, action, view, start=False):
        # 固定私网目标，单独信任家中电脑证书，双向验证。
        if action == "frame" and view is not self.active:
            return 410, None
        connection = None
        try:
            host = (self.config / "host").read_text("ascii").strip()
            if ipaddress.IPv4Address(host) not in self.net:
                return 503, None
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_verify_locations(cafile=str(self.config / "server.crt"))
            context.load_cert_chain(str(self.config / "client.crt"),
                                    str(self.config / "client.key"), password=b"")
            connection = http.client.HTTPSConnection(host, 17443, timeout=self.timeout,
                                                    context=context)
            headers = {"X-Desktop-View": view["id"], "Connection": "close"}
            if start:
                headers["X-Desktop-Start"] = "1"
            connection.connect()
            if action == "frame" and view is not self.active:
                return 410, None
            connection.request("POST", "/" + action, body=b"", headers=headers)
            with connection.getresponse() as upstream:
                if upstream.status != 200 or action != "frame":
                    if upstream.status == 204 and action == "stop":
                        return 204, None
                    return (upstream.status if upstream.status in self.messages else 502), None
                mime = upstream.getheader("Content-Type", "").split(";")[0].strip().lower()
                size = upstream.getheader("Content-Length")
                if (mime != "image/jpeg" or upstream.getheader("Content-Encoding")
                        or (size is not None and (not size.isdecimal() or int(size) > self.limit))):
                    return 502, None
                image = upstream.read(self.limit + 1)
                if (len(image) > self.limit or (size is not None and len(image) != int(size))
                        or not image.startswith(b"\xff\xd8\xff") or not image.endswith(b"\xff\xd9")):
                    return 502, None
                return 200, image
        except Exception:
            return 503, None
        finally:
            if connection:
                connection.close()

    @staticmethod
    def _auth(request):
        if get_identity(request) != "human" or getattr(request.state, "auth_mode", "") != "cookie":
            raise HTTPException(403)
        check_csrf(request)

    @staticmethod
    def _session(cookie):
        return hashlib.sha256(cookie.encode()).digest()

    @classmethod
    def enabled(cls):
        try:
            return ipaddress.IPv4Address(cls.addr) in cls.net
        except ValueError:
            return False

    def _check(self, request):
        if not self.enabled():
            raise HTTPException(403)
        h = request.headers
        scheme = request.scope["scheme"]
        server = request.scope.get("server")
        if (request.method != "POST" or request.scope.get("query_string")
                or request.scope["path"] not in ("/ui/desktop/frame", "/ui/desktop/stop")
                or scheme not in ("http", "https") or not server or server[0] != self.addr
                or not request.client):
            raise HTTPException(403)
        try:
            ip = ipaddress.IPv4Address(request.client.host)
        except ValueError:
            raise HTTPException(403)
        host = h.get("host")
        allowed = (host == f"{self.addr}:{PORT}" and server[1] == PORT) or (
            scheme == "https" and host == self.addr and server[1] in (443, None))
        if (ip not in self.net or not allowed
                or h.getlist("origin") != [scheme + "://" + host]
                or h.getlist("x-requested-with") != ["XMLHttpRequest"]
                or h.get("sec-fetch-site", "same-origin") != "same-origin"
                or h.get("content-length", "0") != "0"
                or any(k in h for k in ("authorization", "proxy-authorization", "forwarded",
                                        "via", "x-real-ip", "x-client-ip", "true-client-ip",
                                        "cf-connecting-ip", "transfer-encoding"))
                or any(k.startswith(("x-forwarded", "x-original-", "x-proxy-")) for k in h)
                or any(len(h.getlist(k)) > 1 for k in ("host", "sec-fetch-site", "cookie",
                        "content-length", "x-desktop-view", "x-desktop-start"))):
            raise HTTPException(403)
        cookie = request.cookies.get("techhub_session", "")
        if (not re.fullmatch(r"[0-9a-f]{64}", cookie)
                or len(re.findall(r"(?:^|;)\s*techhub_session\s*=", h.get("cookie", ""))) != 1):
            raise HTTPException(401)
        token = h.get("x-desktop-view", "")
        start = "x-desktop-start" in h
        stop = request.scope["path"] == "/ui/desktop/stop"
        if (not re.fullmatch(r"[0-9a-f]{32}", token)
                or (start and (stop or h["x-desktop-start"] != "1"))):
            raise HTTPException(403)
        return (self._session(cookie), str(ip), token), start, stop

    def _close(self, view):
        if view is not self.active or view is None:
            return None
        self.active = None
        view["timer"].cancel()
        return view["loop"].run_in_executor(self.pool, self._send, "stop", view)

    def logout(self, cookie):
        view = self.active
        if view and cookie and self._session(cookie) == view["key"][0]:
            view["loop"].call_soon_threadsafe(self._close, view)

    def _expire(self):
        view = self.active
        if view and time.monotonic() >= view["until"]:
            self._close(view)

    def _remember(self, key, now):
        # 会话有效期为 30 天。已停止、过期或乱序到达的首帧只能消费一次。
        while self.used and next(iter(self.used.values())) <= now:
            del self.used[next(iter(self.used))]
        tag = (key[0], key[2])
        if tag in self.used:
            return False
        if len(self.used) >= 65536:
            raise HTTPException(429)
        self.used[tag] = now + 31 * 86400
        return True

    async def _handle(self, request):
        key, start, stop = self._check(request)
        async for chunk in request.stream():
            if chunk:
                raise HTTPException(403)
        try:
            await asyncio.to_thread(self._auth, request)
        except HTTPException as exc:
            if exc.status_code == 401 and self.active and key[0] == self.active["key"][0]:
                self._close(self.active)
            raise
        self._expire()
        now = time.monotonic()
        loop = asyncio.get_running_loop()
        view = self.active
        if stop:
            self._remember(key, now)
            if not view or key != view["key"]:
                return 204, None
            return await asyncio.wait_for(self._close(view), self.timeout)
        if start:
            if not self._remember(key, now):
                return 410, None
            if view:
                return 409, None
            view = {"key": key, "id": secrets.token_hex(16), "loop": loop,
                    "end": now + self.lifetime, "busy": False, "timer": None}
        if not view or key != view["key"]:
            return 410, None
        if view["busy"]:
            return 429, None
        if view["timer"]:
            view["timer"].cancel()
        view["until"] = min(view["end"], now + self.idle)
        view["timer"] = loop.call_later(view["until"] - now, self._close, view)
        view["busy"] = True
        self.active = view
        disconnect = asyncio.create_task(request.receive())
        try:
            frame = loop.run_in_executor(self.pool, self._send, "frame", view, start)
            done, _ = await asyncio.wait((disconnect, frame),
                                         timeout=min(self.timeout, view["until"] - now),
                                         return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done or frame not in done:
                self._close(view)
                return (410 if disconnect in done else 503), None
            status, image = frame.result()
            await asyncio.to_thread(self._auth, request)
            self._expire()
            if self.active is not view or disconnect.done():
                self._close(view)
                return 410, None
            if status not in (200, 202, 429):
                self._close(view)
            return status, image
        except (Exception, asyncio.CancelledError):
            self._close(view)
            raise
        finally:
            disconnect.cancel()
            view["busy"] = False

    async def __call__(self, scope, receive, send):
        try:
            status, image = await self._handle(Request(scope, receive))
        except HTTPException as exc:
            status = exc.status_code if exc.status_code in self.messages else 403
        except Exception:
            status = 503
        headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                   "Cross-Origin-Resource-Policy": "same-origin"}
        if status == 200:
            response = Response(image, media_type="image/jpeg", headers=headers)
        elif status == 204:
            response = Response(status_code=204, headers=headers)
        else:
            response = JSONResponse({"message": self.messages[status]},
                                    status_code=status, headers=headers)
        await response(scope, receive, send)


_desktop_relay = _DesktopRelay()
for _desktop_path in ("/ui/desktop/frame", "/ui/desktop/stop"):
    app.add_route(_desktop_path, _desktop_relay, include_in_schema=False)
    app.add_route(_desktop_path + "/", _desktop_relay, include_in_schema=False)



@app.get("/ui")
def ui():
    return HTMLResponse(UI_HTML)


@app.post("/ui/login")
async def ui_login(request: Request):
    token = None
    ctype = request.headers.get("Content-Type", "")
    if ctype.startswith("application/json"):
        try:
            token = (await request.json()).get("token")
        except Exception:
            token = None
    elif ctype.startswith("application/x-www-form-urlencoded"):
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        token = form.get("token", [None])[0]
    elif ctype.startswith("multipart/form-data"):
        try:
            token = (await request.form()).get("token")
        except (AssertionError, ValueError):
            return err("bad_request", "use JSON or URL-encoded login", 400)
    if TOKEN_HUMAN and isinstance(token, str) and secrets.compare_digest(token.encode(), TOKEN_HUMAN.encode()):
        sess = secrets.token_hex(32)
        exp = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="milliseconds")
        c = conn()
        c.execute("INSERT INTO sessions(token, identity, created_at, expires_at) VALUES(?,?,?,?)",
                  (sess, "human", utcnow(), exp))
        c.commit()
        c.close()
        resp = RedirectResponse(url="/ui", status_code=303)
        resp.set_cookie("techhub_session", sess, httponly=True, samesite="lax", max_age=30 * 86400, path="/")
        return resp
    with closing(conn()) as c:
        audit_event(c, "ui login failure", throttle_key="authfail|ui-login")
    return err("unauthorized", "wrong token", 401)


@app.post("/ui/logout")
def ui_logout(request: Request):
    sess = request.cookies.get("techhub_session")
    if sess:
        c = conn()
        c.execute("DELETE FROM sessions WHERE token=?", (sess,))
        c.commit()
        c.close()
    _desktop_relay.logout(sess)
    resp = RedirectResponse(url="/ui", status_code=303)
    resp.delete_cookie("techhub_session", path="/")
    return resp


_UI_ACTIVE_STATUSES = ("queued", "running", "waiting_input", "waiting_approval", "needs_human", "failed")


def last_step_text(c, task_id) -> str:
    """任务卡「当前步骤」: 取该任务最新一条事件的可读文本"""
    row = c.execute("SELECT kind, payload FROM events WHERE task_id=? ORDER BY seq DESC LIMIT 1",
                    (task_id,)).fetchone()
    if not row:
        return ""
    p = json.loads(row["payload"] or "{}")
    kind = row["kind"]
    if kind == "log":
        return str(p.get("text", ""))
    if kind == "result":
        s = str(p.get("result_summary", ""))
        return ("[%s] %s" % (p.get("status", ""), s)).strip() if s else ""
    if kind == "system":
        return str(p.get("text", ""))
    if kind == "control":
        return "control %s" % str(p.get("action", ""))
    if kind == "approval_request":
        return "待审批: %s" % str(p.get("op_summary", ""))
    return ""


@app.get("/ui/tasks")
def ui_tasks(request: Request, limit: int = 50):
    identity = get_identity(request)
    if identity != "human":
        return err("forbidden", "human only", 403)
    c = conn()
    lim = min(limit, 200)
    rows = c.execute(
        "SELECT * FROM tasks WHERE type!='query' AND status IN (%s) "
        "ORDER BY updated_at DESC LIMIT ?" % ",".join("?" * len(_UI_ACTIVE_STATUSES)),
        (*_UI_ACTIVE_STATUSES, lim)).fetchall()
    hrows = c.execute(
        "SELECT * FROM tasks WHERE type!='query' AND status IN ('completed','cancelled') AND updated_at >= ? "
        "ORDER BY updated_at DESC LIMIT ?",
        ((datetime.now(timezone.utc) - timedelta(hours=48)).isoformat(timespec="milliseconds"),
         min(lim, 30))).fetchall()
    sys_total = c.execute("SELECT COUNT(*) AS n FROM tasks WHERE type='query'").fetchone()["n"]
    sys_active = c.execute(
        "SELECT COUNT(*) AS n FROM tasks WHERE type='query' AND status NOT IN ('completed','cancelled')"
    ).fetchone()["n"]

    def decorate(t):
        cnt = c.execute("SELECT COUNT(*) AS n FROM events WHERE task_id=?", (t["task_id"],)).fetchone()["n"]
        d = task_api(t)
        d["events_count"] = cnt
        d["last_step"] = last_step_text(c, t["task_id"])
        return d

    out = [decorate(t) for t in rows]
    hist = [decorate(t) for t in hrows]
    c.close()
    return {"tasks": out, "history": hist, "sys_total": sys_total, "sys_active": sys_active}


@app.get("/ui/approvals")
def ui_approvals(request: Request):
    identity = get_identity(request)
    if identity != "human":
        return err("forbidden", "human only", 403)
    c = conn()
    rows = c.execute(
        "SELECT a.event_id, a.task_id, a.expires_at, a.decision, t.status AS task_status, "
        "t.from_ AS from_identity, e.payload "
        "FROM approvals a JOIN tasks t ON t.task_id=a.task_id JOIN events e ON e.event_id=a.event_id "
        "WHERE a.decision IS NULL ORDER BY a.expires_at").fetchall()
    out = []
    for r in rows:
        p = json.loads(r["payload"] or "{}")
        out.append({
            "event_id": r["event_id"], "task_id": r["task_id"], "expires_at": r["expires_at"],
            "task_status": r["task_status"], "from": r["from_identity"],
            "op_summary": p.get("op_summary", ""),
            "op_scope": p.get("op_scope", []), "risk_level": p.get("risk_level"),
        })
    c.close()
    return {"approvals": out}


# ---------------- 后台清扫 ----------------

def sweeper_loop():
    while True:
        time.sleep(SWEEP_INTERVAL_S)
        try:
            sweep_once()
        except Exception as exc:  # 清扫失败不致命，下轮重试
            print("sweeper error: %s" % exc, flush=True)


def sweep_once():
    c = conn()
    now_dt = datetime.now(timezone.utc)
    now = utcnow()
    # 1) 租约过期回收
    rows = c.execute("SELECT * FROM tasks WHERE status='running' AND lease_until IS NOT NULL AND lease_until < ?",
                     (now,)).fetchall()
    for t in rows:
        b = budget_of(t)
        retries = t["retries"] + 1
        if retries > b["max_retries"]:
            c.execute("UPDATE tasks SET status='failed', claimed_by=NULL, lease_until=NULL, retries=?, updated_at=? "
                      "WHERE task_id=?", (retries, now, t["task_id"]))
            c.commit()
            create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=t["task_id"], room=t["room"],
                         payload={"text": "租约过期回收 %d 次超过上限，任务 failed" % retries,
                                  "code": "lease_exhausted"})
        else:
            c.execute("UPDATE tasks SET status='queued', claimed_by=NULL, lease_until=NULL, retries=?, updated_at=? "
                      "WHERE task_id=?", (retries, now, t["task_id"]))
            c.commit()
            create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=t["task_id"], room=t["room"],
                         payload={"text": "租约过期，任务重新排队 (retries=%d)" % retries, "code": "lease_expired"})
        c.execute("INSERT INTO audit(kind, identity, detail, created_at) VALUES('system', 'claude', ?, ?)",
                  ("lease reclaim %s" % t["task_id"], now))
        c.commit()
    # 2) 存活时长超预算 → cancelled（needs_human 除外，人工接管）
    rows = c.execute("SELECT * FROM tasks WHERE status IN ('queued','running','waiting_input','waiting_approval')",
                     ).fetchall()
    for t in rows:
        b = budget_of(t)
        if ts_to_dt(t["created_at"]) + timedelta(minutes=b["max_duration_min"]) <= now_dt:
            c.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE task_id=?", (now, t["task_id"]))
            c.commit()
            create_event(c, kind="system", from_=SYSTEM_IDENTITY, task_id=t["task_id"], room=t["room"],
                         payload={"text": "任务存活超过 max_duration_min(%d) 分钟，自动 cancelled"
                                  % b["max_duration_min"], "code": "budget_duration"})
    # 3) 幂等键 / 会话过期清理
    c.execute("DELETE FROM idempotency WHERE created_at < ?",
              ((now_dt - timedelta(hours=IDEM_TTL_H)).isoformat(timespec="milliseconds"),))
    c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
    c.commit()
    c.close()


# ---------------- UI HTML ----------------

TOKEN_HUMAN = next((t for t, i in TOKENS.items() if i == "human"), None)

_UI_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="light">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>星光茶室 · TechHub</title>
<script>
(function(){
  try {
    var t = localStorage.getItem('techhub_theme');
    if (t === 'dark' || t === 'light') document.documentElement.setAttribute('data-theme', t);
  } catch(e){}
})();
</script>
<style>
:root{
  --bg:#faf5ee;
  --bg-pattern:radial-gradient(circle at 18% 12%,rgba(247,196,170,.22),transparent 38%),radial-gradient(circle at 86% 18%,rgba(244,182,208,.18),transparent 36%),radial-gradient(circle at 50% 90%,rgba(196,222,208,.18),transparent 42%);
  --surface:#fffdf9;
  --header-bg:rgba(255,253,249,.92);
  --surface-soft:#f6efe5;
  --surface-hover:#f1e6d8;
  --border:#eadfce;
  --border-strong:#dccab1;
  --ink:#3a2f2a;
  --ink-soft:#74645a;
  --ink-muted:#9c8d82;
  --accent:#d97745;
  --accent-soft:#fff0e6;
  --accent-ink:#9a4419;
  --rose:#db5e96;
  --rose-soft:#fff0f6;
  --jade:#257862;
  --jade-soft:#eaf7f2;
  --sky:#326eb0;
  --sky-soft:#edf4fc;
  --amber:#b86f12;
  --amber-soft:#fef6e4;
  --fold-bd:#e5b771;
  --red:#d14343;
  --red-soft:#fff1f1;
  --red-border:#f7c2c2;
  --need-bg:linear-gradient(180deg,#fff5f5 0%,#fffdf9 44%);
  --opt-rec-bd:#7cc2aa;
  --shadow:0 6px 24px rgba(102,74,50,.06);
  --shadow-sm:0 2px 8px rgba(102,74,50,.05);
  --msg-bg:#fdfaf5;
  --quote-bg:rgba(122,94,70,.08);
  --quote-bd:#d99a6c;
  /* Signature Bubbles (Day) */
  --bubble-human-bg:linear-gradient(145deg,#fff5ea 0%,#ffe7d2 100%);
  --bubble-human-bd:#f4c095;
  --bubble-human-ink:#582a12;
  --bubble-human-accent:#e68a47;
  --bubble-agy-bg:linear-gradient(145deg,#fff6fa 0%,#fde7f2 62%,#fff1e8 100%);
  --bubble-agy-bd:#f2bbd6;
  --bubble-agy-ink:#5c203e;
  --bubble-agy-accent:#e873a8;
  --bubble-codex-bg:linear-gradient(145deg,#f3f8fe 0%,#e2eefb 100%);
  --bubble-codex-bd:#b3d1ee;
  --bubble-codex-ink:#1a3a58;
  --bubble-codex-accent:#4589cf;
  --bubble-rikka-bg:linear-gradient(145deg,#eff9f4 0%,#e0f2e9 65%,#f7f3e4 100%);
  --bubble-rikka-bd:#add9c3;
  --bubble-rikka-ink:#164334;
  --bubble-rikka-accent:#2d8a6d;
  --bubble-claude-bg:#f4ebff;
  --bubble-claude-bd:#dec4fc;
  --bubble-claude-ink:#4c1d66;
  --bubble-dsh-bg:#fff8db;
  --bubble-dsh-bd:#f2dd96;
  --bubble-dsh-ink:#5c4212;
  --bubble-other-bg:#ffffff;
  --bubble-other-bd:#e8dfd2;
  --bubble-other-ink:#3a2f2a;
}
[data-theme="dark"]{
  --bg:#151720;
  --bg-pattern:radial-gradient(circle at 20% 10%,rgba(235,148,184,.10),transparent 38%),radial-gradient(circle at 82% 20%,rgba(122,179,235,.10),transparent 36%),radial-gradient(circle at 50% 88%,rgba(116,196,162,.08),transparent 40%);
  --surface:#1e212e;
  --header-bg:rgba(30,33,46,.92);
  --surface-soft:#262a3a;
  --surface-hover:#2e3346;
  --border:#31364a;
  --border-strong:#434a64;
  --ink:#f2ece4;
  --ink-soft:#bab0a4;
  --ink-muted:#8a837d;
  --accent:#ec9262;
  --accent-soft:rgba(236,146,98,.18);
  --accent-ink:#ffc7a8;
  --rose:#f29bc0;
  --rose-soft:rgba(242,155,192,.18);
  --jade:#66c2a5;
  --jade-soft:rgba(102,194,165,.16);
  --sky:#7eb6f0;
  --sky-soft:rgba(126,182,240,.16);
  --amber:#f0b65a;
  --amber-soft:rgba(240,182,90,.16);
  --fold-bd:#785b2c;
  --red:#f27777;
  --red-soft:rgba(242,119,119,.15);
  --red-border:rgba(242,119,119,.40);
  --need-bg:linear-gradient(180deg,#2c2028 0%,#1e212e 48%);
  --opt-rec-bd:#44806c;
  --shadow:0 8px 28px rgba(0,0,0,.34);
  --shadow-sm:0 2px 10px rgba(0,0,0,.22);
  --msg-bg:#181b26;
  --quote-bg:rgba(255,255,255,.07);
  --quote-bd:#d99a6c;
  /* Signature Bubbles (Night) */
  --bubble-human-bg:linear-gradient(145deg,#3e2a21 0%,#4b3024 100%);
  --bubble-human-bd:#784d3a;
  --bubble-human-ink:#ffe3d0;
  --bubble-human-accent:#f2a672;
  --bubble-agy-bg:linear-gradient(145deg,#3b2333 0%,#482a3e 65%,#3f2a33 100%);
  --bubble-agy-bd:#7b4566;
  --bubble-agy-ink:#ffdceb;
  --bubble-agy-accent:#f598c1;
  --bubble-codex-bg:linear-gradient(145deg,#1d2d3f 0%,#243a52 100%);
  --bubble-codex-bd:#3f6387;
  --bubble-codex-ink:#d8eeff;
  --bubble-codex-accent:#74baf7;
  --bubble-rikka-bg:linear-gradient(145deg,#1c332d 0%,#223f37 65%,#2b362a 100%);
  --bubble-rikka-bd:#3c6e5e;
  --bubble-rikka-ink:#d5f5e8;
  --bubble-rikka-accent:#6ed4b2;
  --bubble-claude-bg:#2d223d;
  --bubble-claude-bd:#543e75;
  --bubble-claude-ink:#e9d8ff;
  --bubble-dsh-bg:#38301c;
  --bubble-dsh-bd:#6b5930;
  --bubble-dsh-ink:#ffebb5;
  --bubble-other-bg:#252938;
  --bubble-other-bd:#3a4056;
  --bubble-other-ink:#eae4dc;
}
*{box-sizing:border-box}
body{
  margin:0;min-height:100vh;
  background-color:var(--bg);background-image:var(--bg-pattern);background-attachment:fixed;
  color:var(--ink);
  font-family:'PingFang SC','Noto Sans CJK SC','Microsoft YaHei',system-ui,-apple-system,sans-serif;
  line-height:1.55;
}
header{
  position:sticky;top:0;z-index:30;
  background:var(--header-bg);
  -webkit-backdrop-filter:blur(12px);backdrop-filter:blur(12px);
  border-bottom:1px solid var(--border);
  padding:9px 16px;
  display:flex;align-items:center;gap:10px;flex-wrap:wrap;
}
.brand{display:flex;align-items:center;gap:8px;margin-right:2px}
.brand-mark{
  width:32px;height:32px;border-radius:11px;
  background:linear-gradient(135deg,#f6b48e 0%,#ee94b8 100%);
  display:flex;align-items:center;justify-content:center;
  color:#fff;font-size:16px;box-shadow:0 4px 12px rgba(224,108,159,.24);flex-shrink:0;
}
.brand h1{font-size:15.5px;margin:0;font-weight:800;letter-spacing:.2px;line-height:1.15}
.brand small{display:block;font-size:10.5px;color:var(--ink-muted)}
.tabs{
  display:flex;gap:5px;background:var(--surface-soft);
  padding:3px;border-radius:13px;border:1px solid var(--border);
}
.tabs button{
  border:none;background:transparent;color:var(--ink-soft);
  font-size:13.5px;font-weight:700;padding:6px 12px;border-radius:10px;
  cursor:pointer;display:inline-flex;align-items:center;gap:5px;transition:all .16s;
  -webkit-tap-highlight-color:transparent;
}
.tabs button.on{background:var(--surface);color:var(--ink);box-shadow:var(--shadow-sm)}
.dot{display:inline-block;width:7px;height:7px;border-radius:50%;background:var(--red);margin-left:2px}
.badge-red{
  background:var(--red);color:#fff;font-size:11px;font-weight:700;
  padding:1px 7px;border-radius:999px;line-height:16px;
}
.badge-soft{
  background:var(--accent-soft);color:var(--accent-ink);font-size:11px;font-weight:700;
  padding:1px 7px;border-radius:999px;line-height:16px;
}
.head-spacer{flex:1}
.head-actions{display:flex;align-items:center;gap:6px}
.icon-btn{
  border:1px solid var(--border);background:var(--surface);color:var(--ink);
  border-radius:11px;padding:6px 11px;font-size:12.5px;font-weight:600;
  cursor:pointer;display:inline-flex;align-items:center;justify-content:center;gap:4px;transition:all .15s;
  -webkit-tap-highlight-color:transparent;white-space:nowrap;
}
.icon-btn:hover{background:var(--surface-soft);border-color:var(--border-strong)}
.icon-btn.primary{
  background:var(--accent);border-color:var(--accent);color:#fff;
  box-shadow:0 3px 10px rgba(217,119,69,.24);
}
.icon-btn.primary:hover{filter:brightness(1.05)}
.icon-btn.ok{background:var(--jade);border-color:var(--jade);color:#fff}
.icon-btn.no{background:var(--red);border-color:var(--red);color:#fff}
.icon-btn.sm{padding:4px 9px;font-size:12px;border-radius:9px}

main{max-width:940px;margin:14px auto 32px;padding:0 12px}
.card{
  background:var(--surface);border:1px solid var(--border);border-radius:18px;
  padding:13px 15px;margin-bottom:12px;box-shadow:var(--shadow);
}
.login{max-width:380px;margin:72px auto}
.login h2{margin:0 0 6px;font-size:19px}

/* Member Roster Bar with Q-version Chibi Avatars */
.roster{
  background:var(--surface);border:1px solid var(--border);border-radius:16px;
  padding:9px 12px;margin-bottom:11px;box-shadow:var(--shadow-sm);
  display:flex;align-items:center;gap:9px;overflow-x:auto;
  scrollbar-width:none;
}
.roster::-webkit-scrollbar{display:none}
.roster-label{font-size:11px;color:var(--ink-muted);font-weight:700;white-space:nowrap}
.member-pill{
  display:flex;align-items:center;gap:8px;padding:4px 11px 4px 5px;
  border-radius:999px;background:var(--surface-soft);border:1.5px solid var(--border);
  cursor:pointer;white-space:nowrap;transition:all .15s;flex-shrink:0;
  -webkit-tap-highlight-color:transparent;
}
.member-pill:hover{border-color:var(--border-strong);background:var(--surface-hover)}
.member-pill.on{border-color:var(--accent);background:var(--accent-soft)}
.m-av{
  width:34px;height:34px;border-radius:50%;display:flex;align-items:center;justify-content:center;
  font-size:12px;font-weight:800;color:#fff;position:relative;flex-shrink:0;overflow:hidden;
  box-shadow:0 2px 6px rgba(0,0,0,.14);
}
.m-av img{width:100%;height:100%;object-fit:cover;display:block}
.m-av.human{background:linear-gradient(135deg,#f08a4b,#df6438);box-shadow:0 0 0 2px rgba(240,138,75,.38)}
.m-av.rikka{background:linear-gradient(135deg,#2e856e,#1d5c4c);box-shadow:0 0 0 2px rgba(46,133,110,.38)}
.m-av.agy{background:linear-gradient(135deg,#ee89b5,#d96094);box-shadow:0 0 0 2px rgba(238,137,181,.44)}
.m-av.codex{background:linear-gradient(135deg,#4f8ed1,#3066a6);box-shadow:0 0 0 2px rgba(79,142,209,.40)}
.m-info{display:flex;flex-direction:column;line-height:1.15}
.m-name{font-size:12px;font-weight:700;color:var(--ink)}
.m-state{font-size:10px;color:var(--ink-muted)}

/* Decision Callout Banner in Chat */
.decision-banner{
  background:linear-gradient(135deg,var(--red-soft),var(--amber-soft));
  border:1px solid var(--red-border);
  border-radius:15px;padding:10px 14px;margin-bottom:11px;
  display:flex;align-items:center;gap:10px;flex-wrap:wrap;
  box-shadow:var(--shadow-sm);
}
.decision-banner .db-text{flex:1;min-width:190px;font-size:13px;font-weight:700;color:var(--ink)}
.decision-banner .db-sub{font-size:11.5px;color:var(--ink-soft);font-weight:500;margin-top:2px}

/* Toolbar & Inputs */
.toolbar{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin-bottom:9px}
select,input[type=text],input[type=password],textarea{
  background:var(--surface-soft);color:var(--ink);
  border:1px solid var(--border);border-radius:11px;
  padding:8px 11px;font-size:14px;font-family:inherit;outline:none;
}
select:focus,input[type=text]:focus,input[type=password]:focus,textarea:focus{
  border-color:var(--accent);background:var(--surface);
}
#searchbox{flex:1;min-width:130px;max-width:240px;padding:6px 10px;font-size:13px}
#roomsel{padding:6px 9px;font-size:13px;font-weight:700}

/* Fold & Segment Bars */
.foldcard{
  display:flex;align-items:center;gap:6px;padding:6px 11px;margin-top:5px;
  background:var(--amber-soft);border:1px dashed var(--fold-bd);
  border-radius:11px;cursor:pointer;font-size:12px;color:var(--ink-soft);
}
#segbar{
  background:var(--sky-soft);border:1px solid var(--sky);border-radius:11px;
  padding:6px 10px;margin-top:8px;font-size:12px;color:var(--sky);
  display:flex;align-items:center;gap:8px;flex-wrap:wrap;
}
.pendbar{
  background:var(--red-soft);border:1px solid var(--red-border);
  border-radius:12px;padding:10px 12px;margin:8px 0;color:var(--ink);
}
.pendbar .ptitle{font-weight:700;color:var(--red);margin-bottom:4px}
.aprow{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:6px 0;border-top:1px dashed var(--red-border);font-size:13px}
.apscope{font-size:12px;color:var(--ink-soft)}
.apdeadline{font-size:12px;color:var(--red);font-weight:600}

/* Messages + Chibi Avatars + Signature Custom Bubbles */
#msgs{
  margin-top:8px;min-height:320px;max-height:60vh;overflow-y:auto;
  padding:14px 12px;border-radius:15px;
  background:var(--msg-bg);border:1px solid var(--border);
  scroll-behavior:smooth;
}
.msg{display:flex;align-items:flex-start;gap:10px;padding:7px 4px;border-radius:14px;font-size:14px;line-height:1.58;transition:background .35s}
.msg.flash{background:var(--accent-soft)}
.msg .avatar{
  width:40px;height:40px;flex:0 0 40px;border-radius:15px;overflow:hidden;
  display:flex;align-items:center;justify-content:center;
  color:#fff;font-size:13px;font-weight:800;box-shadow:var(--shadow-sm);user-select:none;
  border:2px solid var(--surface);
}
.msg .avatar img{width:100%;height:100%;object-fit:cover;display:block}
.msg .msg-stack{display:flex;flex-direction:column;align-items:flex-start;gap:4px;max-width:min(78%,630px)}
.msg .msg-meta{display:flex;align-items:center;flex-wrap:wrap;gap:5px;min-height:18px;padding:0 3px;color:var(--ink-muted);font-size:11px}
.msg .who{font-size:12px;font-weight:700;color:var(--ink-soft)}
.msg .at{display:inline-block;padding:1px 7px;border-radius:999px;background:var(--accent-soft);color:var(--accent-ink);font-size:10px;font-weight:700;line-height:16px}
.msg .seq{color:var(--ink-muted);font-size:10.5px;user-select:text}
.msg .time{color:var(--ink-muted);font-size:10.5px;white-space:nowrap}
.msg .bubble{
  position:relative;padding:10px 14px;border:1.25px solid var(--bubble-other-bd);
  border-radius:6px 18px 18px 18px;
  background:var(--bubble-other-bg);color:var(--bubble-other-ink);
  white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;
  box-shadow:var(--shadow-sm);
}
.msg-actions{display:flex;align-items:center;gap:6px;padding:0 3px}
.msg-act{
  min-height:26px;padding:2px 8px;border:1px solid var(--border);border-radius:8px;
  background:transparent;color:var(--ink-muted);font-size:11px;cursor:pointer;
  -webkit-tap-highlight-color:transparent;
}
.msg-act:hover{background:var(--surface-soft);color:var(--ink)}

/* Signature per-character bubbles */
.sender-human{flex-direction:row-reverse}
.sender-human .msg-stack{align-items:flex-end}
.sender-human .msg-meta{justify-content:flex-end}
.sender-human .avatar{background:linear-gradient(135deg,#f08a4b,#df6438);box-shadow:0 2px 10px rgba(223,100,56,.26)}
.sender-human .bubble{
  background:var(--bubble-human-bg);border-color:var(--bubble-human-bd);
  border-radius:18px 6px 18px 18px;color:var(--bubble-human-ink);
  border-right:3px solid var(--bubble-human-accent);
  box-shadow:0 3px 12px rgba(217,119,69,.12);
}
.sender-human .bubble::after{
  content:'✦';position:absolute;left:7px;bottom:4px;font-size:9px;
  color:var(--bubble-human-accent);opacity:.55;pointer-events:none;
}

.sender-agy .avatar{background:linear-gradient(135deg,#ee89b5,#d96094);box-shadow:0 2px 10px rgba(217,96,148,.28)}
.sender-agy .bubble{
  background:var(--bubble-agy-bg);border-color:var(--bubble-agy-bd);color:var(--bubble-agy-ink);
  border-left:3px solid var(--bubble-agy-accent);
  box-shadow:0 3px 12px rgba(224,108,159,.12);
}
.sender-agy .bubble::after{
  content:'✧';position:absolute;right:8px;bottom:4px;font-size:10px;
  color:var(--bubble-agy-accent);opacity:.6;pointer-events:none;
}

.sender-codex .avatar{background:linear-gradient(135deg,#4f8ed1,#3066a6);box-shadow:0 2px 10px rgba(48,102,166,.26)}
.sender-codex .bubble{
  background:var(--bubble-codex-bg);border-color:var(--bubble-codex-bd);color:var(--bubble-codex-ink);
  border-radius:5px 15px 5px 15px;
  border-left:3px solid var(--bubble-codex-accent);
  box-shadow:0 3px 12px rgba(59,118,184,.12);
}
.sender-codex .bubble::after{
  content:'⌟';position:absolute;right:6px;bottom:2px;font-size:11px;font-weight:700;
  color:var(--bubble-codex-accent);opacity:.55;pointer-events:none;
}

.sender-Orbis .avatar,.sender-rikka .avatar{background:linear-gradient(135deg,#2e856e,#1d5c4c);box-shadow:0 2px 10px rgba(46,133,110,.26)}
.sender-Orbis .bubble,.sender-rikka .bubble{
  background:var(--bubble-rikka-bg);border-color:var(--bubble-rikka-bd);color:var(--bubble-rikka-ink);
  border-left:3px solid var(--bubble-rikka-accent);
  box-shadow:0 3px 12px rgba(46,125,103,.12);
}
.sender-Orbis .bubble::after,.sender-rikka .bubble::after{
  content:'⋆';position:absolute;right:8px;bottom:3px;font-size:11px;
  color:var(--bubble-rikka-accent);opacity:.6;pointer-events:none;
}

.sender-claude .bubble{background:var(--bubble-claude-bg);border-color:var(--bubble-claude-bd);color:var(--bubble-claude-ink)}
.sender-claude .avatar{background:#7e22ce}
.sender-dsh .bubble{background:var(--bubble-dsh-bg);border-color:var(--bubble-dsh-bd);color:var(--bubble-dsh-ink)}
.sender-dsh .avatar{background:#b45309}
.sender-other .avatar{background:#64748b}

/* Quote Reply chip inside bubble & composer quote bar */
.quote-chip{
  display:block;width:100%;text-align:left;border:none;
  margin:0 0 7px;padding:5px 9px;border-radius:9px;
  background:var(--quote-bg);border-left:2.5px solid var(--quote-bd);
  color:inherit;font-size:12px;line-height:1.4;cursor:pointer;opacity:.88;
}
.quote-chip:hover{opacity:1}
.quote-chip b{font-weight:700;margin-right:4px}
#replybar{
  margin-top:8px;padding:7px 11px;border-radius:11px;
  background:var(--surface-soft);border:1px solid var(--border);border-left:3px solid var(--accent);
  display:flex;align-items:center;gap:8px;font-size:12.5px;color:var(--ink-soft);
}
#replybar-text{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}

/* Voice Bubble */
.voice-box{display:flex;flex-direction:column;gap:6px;min-width:170px}
.voice-pill{
  display:inline-flex;align-items:center;gap:9px;
  padding:7px 12px;border-radius:12px;border:1px solid var(--border);
  background:rgba(255,255,255,.45);color:inherit;cursor:pointer;
  font-size:13px;font-weight:700;min-width:130px;max-width:260px;
}
[data-theme="dark"] .voice-pill{background:rgba(255,255,255,.08)}
.voice-pill .vplay{
  width:24px;height:24px;border-radius:50%;background:var(--accent);color:#fff;
  display:inline-flex;align-items:center;justify-content:center;font-size:11px;flex-shrink:0;
}
.voice-waves{display:inline-flex;align-items:center;gap:2.5px;height:16px;flex:1}
.voice-waves i{display:block;width:3px;border-radius:3px;background:currentColor;opacity:.55;height:6px;transition:height .2s}
.voice-waves i:nth-child(2){height:12px}.voice-waves i:nth-child(3){height:9px}.voice-waves i:nth-child(4){height:14px}.voice-waves i:nth-child(5){height:8px}
.voice-pill.playing .voice-waves i{animation:vwave .7s ease-in-out infinite alternate;opacity:.9}
.voice-pill.playing .voice-waves i:nth-child(2){animation-delay:.12s}
.voice-pill.playing .voice-waves i:nth-child(3){animation-delay:.24s}
.voice-pill.playing .voice-waves i:nth-child(4){animation-delay:.36s}
.voice-pill.playing .voice-waves i:nth-child(5){animation-delay:.48s}
@keyframes vwave{from{height:4px}to{height:15px}}
.voice-tr{
  font-size:13px;line-height:1.5;padding:6px 9px;border-radius:9px;
  background:rgba(255,255,255,.42);border:1px solid rgba(128,128,128,.16);
}
[data-theme="dark"] .voice-tr{background:rgba(0,0,0,.18)}

/* Hold-to-Speak Button & Overlay */
#voice-hold-btn{
  flex:1;min-height:42px;border-radius:12px;border:1.5px solid var(--border-strong);
  background:var(--surface-soft);color:var(--ink);font-size:14px;font-weight:700;
  cursor:pointer;user-select:none;-webkit-user-select:none;touch-action:none;
  display:flex;align-items:center;justify-content:center;gap:6px;
}
#voice-hold-btn.recording{background:var(--accent-soft);border-color:var(--accent);color:var(--accent-ink)}
#voice-hold-btn.cancelling{background:var(--red-soft);border-color:var(--red);color:var(--red)}
#voice-hud{
  position:fixed;inset:0;z-index:125;background:rgba(15,18,28,.56);
  -webkit-backdrop-filter:blur(5px);backdrop-filter:blur(5px);
  display:flex;align-items:center;justify-content:center;pointer-events:none;
}
.voice-hud-card{
  background:var(--surface);color:var(--ink);border:1.5px solid var(--accent);
  border-radius:22px;padding:22px 28px;text-align:center;min-width:230px;
  box-shadow:0 14px 40px rgba(0,0,0,.32);
}
.voice-hud-card.cancel{border-color:var(--red);background:var(--red-soft);color:var(--red)}
.voice-hud-time{font-size:26px;font-weight:800;margin:6px 0 4px;font-variant-numeric:tabular-nums}
.voice-hud-hint{font-size:12.5px;color:var(--ink-soft)}
.voice-hud-card.cancel .voice-hud-hint{color:var(--red);font-weight:700}

/* Quick @ Bar & Composer */
.atbar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-top:9px}
.atbtn{
  min-height:29px;padding:4px 10px;border:1px solid var(--border);border-radius:999px;
  background:var(--surface-soft);color:var(--ink-soft);font-size:12px;font-weight:600;
  cursor:pointer;line-height:1.2;user-select:none;-webkit-tap-highlight-color:transparent;
}
.atbtn.on[data-to='agy']{background:var(--rose-soft);border-color:var(--rose);color:var(--rose)}
.atbtn.on[data-to='codex']{background:var(--sky-soft);border-color:var(--sky);color:var(--sky)}
.atbtn.on[data-to='Orbis']{background:var(--jade-soft);border-color:var(--jade);color:var(--jade)}
.atbtn.on[data-to='claude']{background:var(--bubble-claude-bg);border-color:var(--bubble-claude-bd);color:var(--bubble-claude-ink)}
.atbtn.on[data-to='dsh']{background:var(--amber-soft);border-color:var(--amber);color:var(--amber)}
.row{display:flex;gap:7px;margin-top:8px;align-items:flex-end}
#inbox{flex:1;resize:none;min-height:42px;max-height:38vh;overflow-y:auto;line-height:1.5}
#senderr{color:var(--red);font-size:12.5px;margin-top:5px}

/* BOARD TAB */
.board-top{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:11px}
.board-search{flex:1;min-width:200px;position:relative}
.board-search input{width:100%;padding:9px 12px 9px 34px;border-radius:13px;font-size:13.5px}
.board-search .si{position:absolute;left:11px;top:50%;transform:translateY(-50%);opacity:.65;pointer-events:none}
.filter-row{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.fchip{
  border:1px solid var(--border);background:var(--surface);color:var(--ink-soft);
  padding:5px 11px;border-radius:999px;font-size:12px;font-weight:600;cursor:pointer;
  -webkit-tap-highlight-color:transparent;
}
.fchip.on{background:var(--accent);border-color:var(--accent);color:#fff}
#search-summary{
  font-size:12.5px;color:var(--accent-ink);background:var(--accent-soft);
  padding:7px 12px;border-radius:11px;margin-bottom:10px;
}
.sec-title{display:flex;align-items:center;gap:7px;flex-wrap:wrap;font-size:15px;font-weight:800;margin:0 0 9px;color:var(--ink)}
.sec-sub{font-size:11.5px;font-weight:500;color:var(--ink-muted)}
.bcard{background:var(--surface);border:1px solid var(--border);border-radius:15px;padding:13px 14px;margin-bottom:10px}
.bcard.need{border:1.5px solid var(--red-border);background:var(--need-bg)}
.bcard-head{display:flex;align-items:flex-start;gap:6px;flex-wrap:wrap}
.bcard-title{font-size:14.5px;font-weight:800;flex:1;min-width:180px;color:var(--ink)}
.tag{display:inline-flex;align-items:center;gap:3px;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap}
.tag.wish{background:var(--rose-soft);color:var(--rose)}
.tag.mail{background:var(--sky-soft);color:var(--sky)}
.tag.issue{background:var(--amber-soft);color:var(--amber)}
.tag.group{background:var(--jade-soft);color:var(--jade)}
.tag.human{background:var(--accent-soft);color:var(--accent-ink)}
.tag.internal{background:var(--surface-soft);color:var(--ink-soft)}
.tag.proj{background:var(--surface-soft);color:var(--ink-soft);border:1px solid var(--border)}
.tag.st-need{background:var(--red);color:#fff}
.tag.st-prog{background:var(--sky-soft);color:var(--sky)}
.tag.st-todo{background:var(--amber-soft);color:var(--amber)}
.tag.st-done{background:var(--jade-soft);color:var(--jade)}
.tag.st-def{background:var(--surface-soft);color:var(--ink-muted)}
.bcard-meta{display:flex;gap:10px;flex-wrap:wrap;font-size:11.5px;color:var(--ink-muted);margin-top:5px}
.bcard-body{margin-top:8px;font-size:13px;color:var(--ink-soft);background:var(--surface-soft);border-radius:11px;padding:8px 11px;white-space:pre-wrap;overflow-wrap:anywhere}
.bcard-progress{margin-top:7px;font-size:12.5px;color:var(--ink);display:flex;gap:5px;align-items:flex-start}
.bcard-progress b{color:var(--jade);white-space:nowrap}
.decided-stamp{margin-top:8px;padding:7px 11px;border-radius:10px;background:var(--jade-soft);color:var(--jade);font-size:12.5px;font-weight:700}
.opts-box{margin-top:10px;padding-top:10px;border-top:1px dashed var(--border-strong)}
.opts-hint{font-size:12px;font-weight:700;color:var(--red);margin-bottom:7px}
.opt-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px}
.opt-card{border:1.5px solid var(--border);background:var(--surface);border-radius:12px;padding:9px 11px;cursor:pointer;text-align:left;transition:all .15s;color:var(--ink);-webkit-tap-highlight-color:transparent}
.opt-card:hover{border-color:var(--accent);background:var(--accent-soft)}
.opt-card.rec{border-color:var(--opt-rec-bd)}
.opt-title{font-size:13px;font-weight:800;display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.opt-desc{font-size:11.5px;color:var(--ink-soft);margin-top:3px;line-height:1.45}
.rec-badge{background:var(--jade);color:#fff;font-size:10px;padding:1px 6px;border-radius:999px}
.custom-decide{display:flex;gap:7px;margin-top:8px;flex-wrap:wrap}
.custom-decide input{flex:1;min-width:160px;font-size:13px;padding:6px 10px}
.bcard-ops{display:flex;gap:6px;flex-wrap:wrap;margin-top:9px;padding-top:8px;border-top:1px solid var(--border)}
.muted{color:var(--ink-muted);font-size:12.5px;padding:6px 2px}
.hidden{display:none!important}
#err{color:var(--red);font-size:13px;margin-top:6px}
#action-feedback{
  position:fixed;bottom:18px;left:50%;transform:translateX(-50%);z-index:140;
  max-width:88vw;padding:9px 15px;border-radius:999px;
  background:var(--ink);color:var(--surface);font-size:13px;font-weight:600;
  box-shadow:0 8px 24px rgba(0,0,0,.24);pointer-events:none;
}

/* Modals & Lightbox */
.modal-bg{
  position:fixed;inset:0;background:rgba(15,18,28,.62);
  -webkit-backdrop-filter:blur(4px);backdrop-filter:blur(4px);
  z-index:98;display:flex;align-items:center;justify-content:center;padding:14px;
}
.modal-box{
  background:var(--surface);color:var(--ink);border:1px solid var(--border);
  border-radius:18px;width:min(520px,100%);padding:17px 18px;box-shadow:var(--shadow);
  max-height:90vh;overflow-y:auto;
}
.modal-box h3{margin:0 0 11px;font-size:16px}
.field{margin-bottom:10px}
.field label{display:block;font-size:12px;font-weight:700;color:var(--ink-soft);margin-bottom:4px}
.field input,.field textarea,.field select{width:100%}
.att-file-chip{
  display:inline-flex;gap:8px;align-items:center;padding:7px 11px;
  background:var(--surface);border:1px solid var(--border);border-radius:10px;
  text-decoration:none;color:var(--ink);font-size:13px;
}
.img-thumb{
  max-width:230px;max-height:240px;border-radius:11px;display:block;
  cursor:zoom-in;border:1px solid rgba(128,128,128,.16);
}
#imgview{
  position:fixed;inset:0;z-index:115;background:rgba(10,12,18,.90);
  display:none;flex-direction:column;
}
.imgview-bar{
  display:flex;align-items:center;gap:8px;padding:10px 14px;
  background:rgba(20,23,32,.82);border-bottom:1px solid rgba(255,255,255,.12);color:#fff;
}
.imgview-stage{
  flex:1;min-height:0;overflow:auto;display:flex;align-items:flex-start;justify-content:flex-start;padding:14px;
}
#imgview-img{
  flex:none;margin:auto;max-width:100%;max-height:100%;border-radius:8px;cursor:zoom-in;transition:transform .15s;
}
#imgview-img.zoomed{max-width:none;max-height:none;cursor:zoom-out}
.preview-media-box{
  background:var(--surface-soft);border:1px solid var(--border);border-radius:13px;
  padding:12px;margin-bottom:11px;text-align:center;
}
.preview-media-box img{max-width:100%;max-height:44vh;border-radius:10px;display:block;margin:0 auto}
.preview-text-snippet{
  text-align:left;max-height:30vh;overflow:auto;margin:8px 0 0;padding:9px;
  background:var(--surface);border:1px solid var(--border);border-radius:9px;
  font-size:12px;line-height:1.5;white-space:pre-wrap;word-break:break-all;color:var(--ink-soft);
}

/* Ultra-compact full-viewport layout & collapsible panels */
html,body{height:100%}
body{display:flex;flex-direction:column;min-height:100vh;min-height:100dvh}
header{
  padding:6px 12px;gap:7px;flex-wrap:nowrap;flex:none;
}
.brand-mark{width:28px;height:28px;border-radius:9px;font-size:14px}
.brand h1{font-size:14.5px}
.tabs{padding:2px;border-radius:11px;gap:3px;flex-shrink:0}
.tabs button{padding:5px 10px;font-size:13px;border-radius:9px}
.head-actions{gap:5px;flex-shrink:0}
.icon-btn{padding:5px 9px;font-size:12px;border-radius:10px}
.more-wrap{position:relative}
.more-menu{
  position:absolute;right:0;top:calc(100% + 6px);z-index:60;
  min-width:154px;background:var(--surface);border:1px solid var(--border-strong);
  border-radius:13px;padding:5px;box-shadow:var(--shadow);
  display:flex;flex-direction:column;gap:3px;
}
.more-menu button{
  border:none;background:transparent;color:var(--ink);text-align:left;
  padding:8px 10px;border-radius:9px;font-size:13px;font-weight:600;
  cursor:pointer;display:flex;align-items:center;gap:7px;white-space:nowrap;
}
.more-menu button:hover{background:var(--surface-soft)}
.more-menu .sep{height:1px;background:var(--border);margin:3px 4px}
main{
  width:100%;max-width:940px;margin:0 auto;padding:6px 10px 8px;
  flex:1;min-height:0;display:flex;flex-direction:column;
}
main.board-mode{flex:0 0 auto;min-height:auto;padding-bottom:28px}
/* Slim 1-line member + desktop monitor dock */
.roster{
  padding:5px 8px;margin-bottom:6px;border-radius:13px;gap:6px;flex:none;
}
.member-pill{padding:2px 8px 2px 3px;gap:5px;border-width:1px}
.m-av{width:24px;height:24px;font-size:10.5px}
.m-info{flex-direction:row;align-items:center;gap:4px}
.m-name{font-size:11.5px}
.m-state{display:none}
.dock-right{margin-left:auto;display:flex;align-items:center;gap:4px;flex-shrink:0}
.dock-mini{
  border:1px solid var(--border);background:var(--surface-soft);color:var(--ink-soft);
  border-radius:999px;padding:3px 8px;font-size:11.5px;font-weight:700;cursor:pointer;
  display:inline-flex;align-items:center;gap:3px;white-space:nowrap;height:28px;
  -webkit-tap-highlight-color:transparent;
}
.dock-mini:hover,.dock-mini.on{border-color:var(--accent);background:var(--accent-soft);color:var(--accent-ink)}

/* Full-height chat pane */
#pane-chat{flex:1;min-height:0;display:flex;flex-direction:column}
.decision-banner{
  padding:6px 11px;margin-bottom:6px;border-radius:12px;gap:8px;flex:none;
}
.decision-banner .db-text{font-size:12.5px}
.decision-banner .db-sub{display:none}
.chat-card{
  flex:1;min-height:0;display:flex;flex-direction:column;
  padding:8px 10px;margin-bottom:0;border-radius:16px;
}
.tools-drawer{
  padding:7px 9px;margin-bottom:6px;border-radius:12px;
  background:var(--surface-soft);border:1px solid var(--border);
  flex:none;
}
.tools-drawer .toolbar{margin-bottom:0}
#foldbar{margin-top:6px;margin-bottom:0;max-height:30vh;overflow-y:auto}
#segbar{margin-top:0;margin-bottom:6px;padding:5px 9px;flex:none}
.pendbar{margin:0 0 6px;padding:8px 10px;flex:none}
#msgs{
  margin-top:0;flex:1;min-height:180px;max-height:none;
  padding:10px 10px;border-radius:13px;
}
.older-inline{text-align:center;margin:0 0 8px}
.atbar{margin-top:6px;gap:5px}
.atbtn{min-height:26px;padding:3px 9px;font-size:11.5px}
#replybar{margin-top:6px;padding:5px 9px;font-size:12px}
.row{margin-top:6px;gap:6px;flex:none}
#inbox{min-height:38px;max-height:26vh;padding:7px 10px}
#voice-hold-btn{min-height:38px}
.msg{padding:5px 3px;gap:8px}
.msg-actions{gap:5px}
.msg-act{min-height:24px;padding:1px 7px;font-size:11px}

@media (max-width:640px){
  header{padding:5px 8px;gap:5px}
  .brand h1,.brand small{display:none}
  .tabs button{padding:5px 8px;font-size:12.5px}
  .icon-btn{padding:5px 8px;font-size:12px}
  main{padding:4px 5px 5px}
  .roster{padding:4px 6px;margin-bottom:4px;border-radius:11px;gap:5px}
  .chat-card{padding:6px 7px;border-radius:13px}
  #msgs{padding:8px 6px;border-radius:11px}
  .msg{gap:7px;padding:4px 2px}
  .msg .avatar{width:32px;height:32px;flex-basis:32px;border-radius:11px;font-size:11px}
  .msg .msg-stack{max-width:86%}
  .msg .bubble{padding:7px 10px;font-size:13.5px}
  .opt-grid{grid-template-columns:1fr}
  .hide-xs{display:none}
}

#desk-open{padding:0;width:30px;height:30px;border-radius:9px;flex:none;color:var(--accent-ink);background:var(--accent-soft)}
#desk-open:hover{border-color:var(--accent)}
html.desk-active,html.desk-active body{overflow:hidden;overscroll-behavior:none}
#desk-view{
  position:fixed;inset:0;margin:0;border:0;max-width:none;max-height:none;
  width:100%;height:100%;height:100dvh;background:#10141d;color:#f5f6fb;
  padding:env(safe-area-inset-top) env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left);
  font-size:14px;overflow:hidden;overscroll-behavior:none
}
#desk-view[open]{display:flex;flex-direction:column}
#desk-view::backdrop{background:#10141d}
#desk-view .desk-bar{
  display:flex;align-items:center;gap:8px;flex:none;padding:6px 12px;
  background:#1c2230;color:#f3f5fb
}
#desk-view .desk-tools{justify-content:center;gap:6px}
#desk-view button{
  color:inherit;font:inherit;font-weight:600;background:#30394d;cursor:pointer;
  border:1px solid #444e63;border-radius:11px;padding:0 11px;min-width:40px;height:38px;
  touch-action:manipulation;white-space:nowrap
}
#desk-view button:hover{background:#454e61}
#desk-view button:disabled{opacity:.45;cursor:default}
#desk-view #desk-more,#desk-view #desk-less{font-size:18px;padding:0}
#desk-view #desk-close{color:#ffdfc6;margin-left:auto;font-size:13px}
#desk-status{color:#bdc6da;font-size:12px}
#desk-status.live{color:#8ae0c2}
#desk-scale{min-width:48px;text-align:center;font-size:13px;font-variant-numeric:tabular-nums}
#desk-help{font-size:12px;color:#bdc6da;margin-right:8px}
#desk-stage{
  position:relative;flex:1;min-height:0;overflow:hidden;touch-action:none;
  user-select:none;-webkit-user-select:none;-webkit-touch-callout:none
}
#desk-screen{position:absolute;top:0;left:0;transform-origin:0 0;pointer-events:none}
#desk-note{
  position:absolute;inset:0;align-content:center;text-align:center;
  font-size:14px;overflow:auto;padding:14px;overflow-wrap:anywhere
}
#desk-text{max-width:32em;margin:0 auto}
#desk-view #desk-retry{color:#201911;background:#f8cfad;margin-top:16px}
@media(max-width:465px){#desk-help{display:none}#desk-view .desk-bar{padding:5px 8px}}
@media(max-height:435px){#desk-view .desk-bar{padding:3px 9px}#desk-view button{height:34px}}
#desk-view.desk-rot{
  width:100vh;width:100dvh;height:100vw;top:50%;left:50%;right:auto;bottom:auto;
  transform:translate(-50%,-50%) rotate(90deg);transform-origin:center center;
  padding:env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left) env(safe-area-inset-top)
}
#desk-view.desk-rot .desk-bar{padding:3px 10px}
#desk-view.desk-rot button{height:34px}
#desk-view.desk-rot #desk-help{display:none}
#desk-view #desk-rotate[aria-pressed="true"]{background:#f8cfad;color:#201911;border-color:#f8cfad}
.msg .avatar[data-at]{cursor:pointer;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none;transition:transform .12s ease}
.msg .avatar[data-at] img{pointer-events:none;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.msg .avatar.pressing{transform:scale(.88)}

/* 窄屏同时显示未读和待拍板数 */
@media (max-width:390px){
  #topbar{padding-inline:5px;gap:3px}
  #topbar .tabs,#topbar .tabs button{gap:2px}
  #topbar .tabs button{padding-inline:5px;white-space:nowrap}
  #topbar .dot{margin-left:0}
  #board-need-badge{padding-inline:4px}
  #topbar .head-actions{gap:3px}
  #topbar .icon-btn{width:32px;min-height:30px;padding-inline:0;justify-content:center}
  #roster-bar{padding-inline:4px;gap:3px}
  #roster-bar .member-pill{padding-inline:2px 4px;gap:3px}
  #roster-bar .dock-mini{padding-inline:5px;min-width:27px;justify-content:center}
}
@media (max-width:359px){
  #topbar .brand{display:none}
}
</style>
</head>
<body>
<dialog id="desk-view" aria-labelledby="desk-title">
  <div class="desk-bar">
    <strong id="desk-title">看电脑 · 只读</strong><span id="desk-status" role="status"></span>
    <button type="button" id="desk-close" autofocus>关闭并停止</button>
  </div>
  <div id="desk-stage">
    <canvas id="desk-screen" width="0" height="0" hidden aria-label="电脑桌面"></canvas>
    <div id="desk-note">
      <p id="desk-text" role="alert"></p>
      <button id="desk-retry" type="button" hidden>重新查看</button>
    </div>
  </div>
  <div class="desk-bar desk-tools">
    <span id="desk-help">双击或双指缩放 · 拖动查看</span>
    <button id="desk-less" type="button" aria-label="缩小">−</button><span id="desk-scale"></span>
    <button id="desk-more" type="button" aria-label="放大">＋</button>
    <button id="desk-reset" type="button">复位</button>
    <button id="desk-rotate" type="button" aria-pressed="false" title="切换横屏 / 竖屏观看">⇄ 横屏</button>
  </div>
</dialog>
<header id="topbar" class="hidden">
  <div class="brand">
    <div class="brand-mark">✦</div>
    <div>
      <h1>星光茶室</h1>
      <small>TechHub</small>
    </div>
  </div>
  <div class="tabs">
    <button id="tab-chat" class="on" type="button">💬 群聊<span id="chatdot" class="dot hidden"></span></button>
    <button id="tab-board" type="button">📋 拍板<span id="board-need-badge" class="badge-red hidden">0</span></button>
  </div>
  <span class="head-spacer"></span>
  <div class="head-actions">
    <button class="icon-btn" id="tools-toggle-btn" type="button" onclick="toggleToolsDrawer()" title="搜索消息、切换房间与历史折叠">🔍</button>
    <button class="icon-btn" id="theme-btn" type="button" onclick="toggleTheme()" title="切换日间暖杏 / 夜间深空">🌙</button>
    <button class="icon-btn primary" type="button" onclick="openAddModal()" title="记一条待办">＋<span class="hide-xs"> 记待办</span></button>
    <div class="more-wrap">
      <button class="icon-btn" id="more-btn" type="button" onclick="toggleMoreMenu(event)" title="更多选项" aria-haspopup="menu" aria-expanded="false">⋮</button>
      <div id="more-menu" class="more-menu hidden" role="menu">
        <button type="button" role="menuitem" onclick="closeMoreMenu();toggleToolsDrawer(true)">🔍 搜记录 / 切房间</button>
        <button type="button" role="menuitem" onclick="closeMoreMenu();toggleAtDrawer()">🏷️ 更多快捷 @</button>
        <button type="button" role="menuitem" onclick="closeMoreMenu();jumpBottom()">↓ 回到最新消息</button>
        <div class="sep"></div>
        <button type="button" role="menuitem" onclick="closeMoreMenu();doLogout()">🚪 退出登录</button>
      </div>
    </div>
  </div>
</header>

<div id="login" class="login card hidden">
  <div class="brand" style="margin-bottom:10px">
    <div class="brand-mark">✦</div>
    <div>
      <h2>星光茶室 · 登录</h2>
      <small>TechHub · httpOnly Cookie 安全会话</small>
    </div>
  </div>
  <p style="color:var(--ink-soft);font-size:13px;margin:0 0 10px">输入 human Token 进入茶室</p>
  <input type="password" id="tok" placeholder="human token" style="width:100%" onkeydown="if(event.key==='Enter')doLogin()">
  <div style="margin-top:12px;display:flex;gap:8px;align-items:center">
    <button class="icon-btn primary" type="button" onclick="doLogin()">进入茶室</button>
    <button class="icon-btn" type="button" onclick="toggleTheme()" id="login-theme-btn">🌙 夜间</button>
  </div>
  <div id="err"></div>
</div>

<main id="main" class="hidden">
  <!-- 紧凑单行成员与看电脑栏（点头像快捷 @TA） -->
  <div class="roster" id="roster-bar" title="点成员快捷 @TA；左侧小显示器可看电脑">
    <button type="button" class="icon-btn" id="desk-open" aria-label="看电脑" title="看电脑 · 只读" aria-haspopup="dialog" aria-controls="desk-view">
      <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <rect x="2" y="3" width="20" height="14" rx="2.5"/><path d="M12 17v4M7 21h10"/>
      </svg>
    </button>
    <div class="dock-right">
      <button type="button" class="dock-mini hidden" id="fold-pill-btn" onclick="toggleToolsDrawer(true)" title="查看已折叠的历史讨论">📁<span id="fold-pill-cnt">0</span></button>
      <button type="button" class="dock-mini" onclick="jumpBottom()" title="回到最新消息">↓</button>
    </div>
  </div>

  <!-- TAB 1: 群聊 -->
  <div id="pane-chat">
    <div id="chat-decision-banner" class="decision-banner hidden">
      <div class="db-text">
        🔴 有 <span id="banner-need-cnt">0</span> 件事等着我拍板（已备好方案，点一下就定）
        <div class="db-sub" id="banner-need-preview"></div>
      </div>
      <button class="icon-btn primary sm" type="button" onclick="sw('board')">去拍板 ▸</button>
    </div>

    <div class="card chat-card">
      <div id="tools-drawer" class="tools-drawer hidden">
        <div class="toolbar">
          <select id="roomsel" aria-label="切换房间"></select>
          <input type="text" id="searchbox" placeholder="🔍 搜聊天记录…" title="搜索消息内容或发送者，回车检索" onkeydown="if(event.key==='Enter')doSearch()">
          <button class="icon-btn sm primary" type="button" onclick="doSearch()">检索</button>
          <button class="icon-btn sm" type="button" onclick="toggleToolsDrawer(false)" title="收起">收起</button>
        </div>
        <div id="foldbar" style="display:none">
          <div id="foldcards"></div>
        </div>
      </div>
      <div id="segbar" style="display:none">
        <span id="segtext"></span>
        <button class="icon-btn sm" type="button" onclick="backToLatest()">返回最新</button>
      </div>
      <div id="pendbar" class="pendbar hidden"></div>
      <div id="msgs" aria-live="polite" aria-label="群聊消息"></div>

      <div id="atbar" class="atbar hidden" role="group" aria-label="快捷@成员">
      </div>

      <!-- 引用回复预览条 -->
      <div id="replybar" class="hidden">
        <span id="replybar-text"></span>
        <button class="icon-btn sm" type="button" onclick="clearReply()" title="取消引用">✕</button>
      </div>

      <div class="row">
        <button class="icon-btn" id="voice-mode-btn" type="button" onclick="toggleVoiceMode()" title="切换按住说话 / 打字">🎙️</button>
        <textarea id="inbox" rows="1" placeholder="说点什么…（长按头像可 @TA）"></textarea>
        <button id="voice-hold-btn" class="hidden" type="button">🎙️ 按住 说话</button>
        <button class="icon-btn" id="attachbtn" type="button" title="选择图片或文件（发送前可先预览）">📎</button>
        <input type="file" id="filein" style="display:none">
        <button class="icon-btn primary" id="sendbtn" type="button" onclick="sendMsg()">发送</button>
      </div>
      <div id="senderr"></div>
    </div>
  </div>

  <!-- TAB 2: 待办与拍板看板 -->
  <div id="pane-board" class="hidden">
    <div class="card">
      <div class="board-top">
        <div class="board-search">
          <span class="si">🔍</span>
          <input type="text" id="board-q" placeholder="搜待办、负责人或进度…" oninput="renderBoard()">
        </div>
        <button class="icon-btn primary" type="button" onclick="openAddModal()">＋ 记一条待办</button>
      </div>
      <div class="filter-row" id="filter-row">
        <button class="fchip on" type="button" data-f="all" onclick="setBoardFilter('all')">全部</button>
        <button class="fchip" type="button" data-f="need" onclick="setBoardFilter('need')">🔴 等我拍板</button>
        <button class="fchip" type="button" data-f="active" onclick="setBoardFilter('active')">🟡 正在做 / 排期</button>
        <button class="fchip" type="button" data-f="done" onclick="setBoardFilter('done')">✅ 已搞定</button>
        <button class="fchip" type="button" data-f="wish" onclick="setBoardFilter('wish')">⭐ 群友许愿</button>
        <button class="fchip" type="button" data-f="mail_issue" onclick="setBoardFilter('mail_issue')">📧 邮箱 &amp; Issue</button>
      </div>
      <div id="search-summary" class="hidden"></div>

      <div id="sec-need">
        <div class="sec-title">🔴 等我拍板 <span class="sec-sub">选定方案后在群里提醒负责人</span></div>
        <div id="list-need"></div>
      </div>
      <div id="sec-active" style="margin-top:16px">
        <div class="sec-title">🟡 正在做 / 排期中 <span class="sec-sub">已排期的待办和正在跟进的事项</span></div>
        <div id="list-active"></div>
      </div>
      <div id="sec-done" style="margin-top:16px">
        <div class="sec-title" style="cursor:pointer" onclick="toggleDoneSec()">
          ✅ 已搞定 &amp; 暂缓记录 <span id="done-cnt" class="badge-soft">0</span>
          <span id="done-arrow" style="font-size:12px;color:var(--ink-muted)">▾</span>
        </div>
        <div id="list-done"></div>
      </div>
      <div id="sec-legacy-ap" class="hidden" style="margin-top:16px;padding-top:12px;border-top:1px dashed var(--border)">
        <div class="sec-title">⚠️ 系统旧审批</div>
        <div id="legacy-ap-list"></div>
      </div>
    </div>
  </div>
</main>

<!-- 录音浮层 HUD -->
<div id="voice-hud" class="hidden">
  <div class="voice-hud-card" id="voice-hud-card">
    <div style="font-size:28px" id="voice-hud-icon">🎙️</div>
    <div class="voice-hud-time" id="voice-hud-time">0:00</div>
    <div class="voice-hud-hint" id="voice-hud-hint">松开直接发送 · 上滑取消</div>
  </div>
</div>

<!-- 发前图片/文件预览弹窗 -->
<div id="send-preview-modal" class="modal-bg hidden" onclick="if(event.target===this)closeSendPreview()">
  <div class="modal-box" role="dialog" aria-modal="true" aria-label="发送前预览">
    <h3 id="sp-heading">🖼️ 发送前预览</h3>
    <div class="preview-media-box" id="sp-media"></div>
    <div role="status" id="sp-error" style="font-size:13px;color:var(--ink-soft)"></div>
    <div class="field">
      <label for="sp-caption">附言（可不填）</label>
      <input type="text" id="sp-caption" placeholder="想附带一句说明吗？（可选）" onkeydown="if(event.key==='Enter' &amp;&amp; !event.isComposing &amp;&amp; event.keyCode!==229){event.preventDefault();if(!event.repeat)confirmSendPreview()}">
    </div>
    <div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-top:12px">
      <button class="icon-btn" type="button" onclick="repickAttachment()">🔄 重选</button>
      <div style="display:flex;gap:8px">
        <button class="icon-btn" type="button" onclick="closeSendPreview()">取消</button>
        <button class="icon-btn primary" id="sp-confirm-btn" type="button" onclick="confirmSendPreview()">确认发送</button>
      </div>
    </div>
  </div>
</div>

<!-- 新增待办弹窗 -->
<div id="add-modal" class="modal-bg hidden" onclick="if(event.target===this)closeAddModal()">
  <div class="modal-box" role="dialog" aria-modal="true" aria-label="记一条新待办">
    <h3>📝 记一条新待办（写一句话就行）</h3>
    <div class="field">
      <label for="new-title">是什么事？</label>
      <input type="text" id="new-title" placeholder="例如：下次发版顺手加某某开关 / 记得看某封邮件">
    </div>
    <div class="field" style="display:flex;gap:8px">
      <div style="flex:1">
        <label for="new-source">来源</label>
        <select id="new-source">
          <option value="human">🧡 随手记</option>
          <option value="wish">⭐ 群友许愿</option>
          <option value="group">💬 群里反馈</option>
          <option value="mail">📧 邮箱</option>
          <option value="issue">🐛 GitHub Issue</option>
        </select>
      </div>
      <div style="flex:1">
        <label for="new-proj">属于哪块</label>
        <select id="new-proj">
          <option value="techhub">TechHub</option>
          <option value="frontend">前端</option>
          <option value="backend">后端</option>
          <option value="docs">文档</option>
          <option value="orbis">Orbis 前端</option>
          <option value="st">ST 后端</option>
          <option value="market">社区 / 市场</option>
          <option value="other">其他</option>
        </select>
      </div>
    </div>
    <div class="field" style="display:flex;gap:8px">
      <div style="flex:1">
        <label for="new-owner">交给谁跟进</label>
        <select id="new-owner">
          <option value="unassigned">先记着</option>
        </select>
      </div>
      <div style="flex:1">
        <label for="new-status">当前状态</label>
        <select id="new-status">
          <option value="todo">🟡 排期中</option>
          <option value="in_progress">🔵 正在做</option>
          <option value="need_decision">🔴 等我后面拍板</option>
        </select>
      </div>
    </div>
    <div class="field">
      <label for="new-desc">补充说明（可不填）</label>
      <textarea id="new-desc" rows="2" placeholder="想到啥写啥，写完再也不会忘～"></textarea>
    </div>
    <label style="display:flex;align-items:center;gap:7px;font-size:12.5px;color:var(--ink-soft);margin-top:6px;cursor:pointer;user-select:none">
      <input type="checkbox" id="new-notify" checked style="width:16px;height:16px;accent-color:var(--accent)">
      <span>📣 同时在群聊提醒负责人</span>
    </label>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:12px">
      <button class="icon-btn" type="button" onclick="closeAddModal()">取消</button>
      <button class="icon-btn primary" type="button" onclick="submitNewTodo()">存进待办板</button>
    </div>
  </div>
</div>

<!-- 补充进度/备注弹窗 -->
<div id="note-modal" class="modal-bg hidden" onclick="if(event.target===this)closeNoteModal()">
  <div class="modal-box" role="dialog" aria-modal="true" aria-label="更新进度说明">
    <h3>✏️ 更新进度 / 补一句备注</h3>
    <div class="field">
      <label for="edit-note-text" id="edit-note-label">最新说明</label>
      <textarea id="edit-note-text" rows="3" placeholder="写一句最新进度或想法…"></textarea>
    </div>
    <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:10px">
      <button class="icon-btn" type="button" onclick="closeNoteModal()">取消</button>
      <button class="icon-btn primary" type="button" onclick="saveEditNote()">保存</button>
    </div>
  </div>
</div>

<!-- 发后图片全屏灯箱预览（先放大查看，再点保存） -->
<div id="imgview" role="dialog" aria-modal="true" aria-label="图片预览">
  <div class="imgview-bar">
    <div id="imgview-title" style="flex:1;font-size:13.5px;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"></div>
    <button id="imgview-dl" class="icon-btn sm primary" type="button">💾 保存图片</button>
    <button id="imgview-close" class="icon-btn sm" type="button">✕ 关闭</button>
  </div>
  <div class="imgview-stage" id="imgview-stage">
    <img id="imgview-img" src="" alt="大图预览">
  </div>
</div>

<!-- 发后文件预览弹窗（文本/音视频/PDF/文件详情，先预览再保存） -->
<div id="attview" style="display:none;position:fixed;inset:0;background:rgba(15,18,28,.62);z-index:112;align-items:flex-start;justify-content:center;padding:20px 12px">
  <div style="background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:16px;max-width:740px;width:100%;max-height:88vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:var(--shadow)">
    <div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:10px 14px;border-bottom:1px solid var(--border)">
      <div id="attview-title" style="flex:1;font-weight:700;font-size:14px;color:var(--ink);overflow:hidden;text-overflow:ellipsis;white-space:nowrap"></div>
      <button id="attview-copy" class="icon-btn sm" type="button">复制全文</button>
      <button id="attview-dl" class="icon-btn sm primary" type="button">💾 保存文件</button>
      <button id="attview-close" class="icon-btn sm" type="button">关闭</button>
    </div>
    <div id="attview-note" style="font-size:12px;color:var(--ink-muted);padding:4px 14px 0"></div>
    <div id="attview-rich" style="display:none;flex:1;overflow:auto;padding:14px"></div>
    <pre id="attview-body" style="flex:1;overflow:auto;margin:0;padding:14px;font-size:13px;line-height:1.6;white-space:pre-wrap;word-break:break-all;color:var(--ink)"></pre>
  </div>
</div>

<div id="copyview" style="display:none;position:fixed;inset:0;background:rgba(15,18,28,.60);z-index:120;align-items:center;justify-content:center;padding:16px">
  <div role="dialog" aria-modal="true" aria-label="手动复制正文" style="background:var(--surface);color:var(--ink);border:1px solid var(--border);padding:16px;border-radius:16px;width:min(640px,100%);display:flex;flex-direction:column;gap:10px;box-shadow:var(--shadow)">
    <div>一键复制未获允许，请长按正文选择复制</div>
    <textarea id="copyview-text" readonly aria-label="完整正文" style="height:45vh;min-height:180px;font-size:16px"></textarea>
    <button id="copyview-close" class="icon-btn sm" type="button" style="align-self:flex-end">关闭</button>
  </div>
</div>

<script>
const H = {'X-Requested-With':'XMLHttpRequest'};
let uiActionGeneration = 0;
function uid(){ return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c=>{ const r=Math.random()*16|0; return (c==='x'?r:(r&0x3|0x8)).toString(16); }); }
async function j(method, path, body){
  const headers = Object.assign({}, H, {'Idempotency-Key': uid()});
  const opt = {method, headers, credentials:'same-origin'};
  if (body !== undefined){ headers['Content-Type']='application/json'; opt.body=JSON.stringify(body); }
  const r = await fetch(path, opt);
  if (r.status === 401){ showLogin(); throw new Error('401'); }
  const data = await r.json().catch(()=>null);
  if (!r.ok) throw new Error((data && data.message) || r.status);
  return data;
}
function syncThemeButtons(){
  const dark = document.documentElement.getAttribute('data-theme') === 'dark';
  const tb = document.getElementById('theme-btn');
  if (tb) tb.textContent = dark ? '☀️' : '🌙';
  const lb = document.getElementById('login-theme-btn');
  if (lb) lb.textContent = dark ? '☀️ 暖杏' : '🌙 夜间';
}
function toggleToolsDrawer(force){
  const el = document.getElementById('tools-drawer');
  if (!el) return;
  const open = typeof force === 'boolean' ? force : el.classList.contains('hidden');
  el.classList.toggle('hidden', !open);
  const btn = document.getElementById('tools-toggle-btn');
  if (btn) btn.classList.toggle('primary', open);
  const fp = document.getElementById('fold-pill-btn');
  if (fp) fp.classList.toggle('on', open);
  if (open && pane !== 'chat') sw('chat');
}
function toggleAtDrawer(force){
  const el = document.getElementById('atbar');
  if (!el) return;
  const open = typeof force === 'boolean' ? force : el.classList.contains('hidden');
  el.classList.toggle('hidden', !open);
}
function toggleMoreMenu(ev){
  if (ev) ev.stopPropagation();
  const m = document.getElementById('more-menu');
  const b = document.getElementById('more-btn');
  if (!m) return;
  const open = m.classList.contains('hidden');
  m.classList.toggle('hidden', !open);
  if (b) b.setAttribute('aria-expanded', open ? 'true' : 'false');
}
function closeMoreMenu(){
  const m = document.getElementById('more-menu');
  const b = document.getElementById('more-btn');
  if (m) m.classList.add('hidden');
  if (b) b.setAttribute('aria-expanded', 'false');
}
function toggleTheme(){
  const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
  document.documentElement.setAttribute('data-theme', next);
  try { localStorage.setItem('techhub_theme', next); } catch(e){}
  syncThemeButtons();
}
syncThemeButtons();

function showLogin(){
  endVoiceHold(true);
  desktopView.close();
  closeSendPreview(true);
  document.getElementById('attview-rich').replaceChildren();
  document.getElementById('imgview-img').removeAttribute('src');
  document.getElementById('imgview-title')?.replaceChildren();
  document.getElementById('login').classList.remove('hidden');
  document.getElementById('topbar').classList.add('hidden');
  document.getElementById('main').classList.add('hidden');
  uiActionGeneration++; attachmentPreviewGeneration++; window._attdl = null; window._imgdl = null;
  for (const id of ['attview','copyview','imgview']){ const el=document.getElementById(id); if(el) el.style.display='none'; }
  for (const id of ['attview-title','attview-body','attview-note']){ const el=document.getElementById(id); if(el) el.textContent=''; }
  const area=document.getElementById('copyview-text'); if(area) area.value='';
}
function showMain(){
  document.getElementById('login').classList.add('hidden');
  document.getElementById('topbar').classList.remove('hidden');
  document.getElementById('main').classList.remove('hidden');
}
async function doLogin(){
  const tok = document.getElementById('tok').value;
  const fd = new URLSearchParams({token: tok});
  const r = await fetch('/ui/login', {method:'POST', headers:{'X-Requested-With':'XMLHttpRequest','Content-Type':'application/x-www-form-urlencoded'}, body: fd, redirect:'manual'});
  if (r.ok || r.type === 'opaqueredirect'){ await boot(); } else { document.getElementById('err').textContent = '登录失败，请检查 Token'; }
}
async function doLogout(){
  desktopView.close();
  await fetch('/ui/logout', {method:'POST', headers:H, credentials:'same-origin'}).catch(()=>{});
  showLogin();
}
function esc(s){ const d=document.createElement('div'); d.textContent=s==null?'':String(s); return d.innerHTML.replaceAll('"','&quot;').replaceAll("'",'&#39;'); }
function fmtBytes(n){
  if (!n && n !== 0) return '';
  if (n >= 1024*1024) return (n/(1024*1024)).toFixed(1) + ' MB';
  if (n >= 1024) return Math.round(n/1024) + ' KB';
  return n + ' B';
}

const HUB_CONFIG = __TECH_HUB_CONFIG__;
const PEOPLE = Object.assign(Object.create(null), HUB_CONFIG.people);
const AT_TARGETS = HUB_CONFIG.at_targets;
const PAIR = AT_TARGETS.slice(0,2);
PEOPLE.unassigned = {label:'待认领',avatar:'?'};
if(PAIR.length===2) PEOPLE.both={label:PAIR.map(k=>person(k).label).join(' & '),avatar:'双'};
function person(id){ return PEOPLE[id] || {label:id || '未知', avatar:'?'}; }
function senderClass(id){return PEOPLE[id] && /^[a-zA-Z0-9_-]+$/.test(id) ? id : 'other';}
function renderPeople(){
  const owner=document.getElementById('new-owner');
  for (const id of HUB_CONFIG.identities) owner.add(new Option(person(id).label, id));
  if (PAIR.length===2) owner.add(new Option(PEOPLE.both.label,'both'));
  const dock=document.querySelector('#roster-bar .dock-right');
  for(const id of AT_TARGETS){
    const p=person(id), at=document.createElement('button');
    at.type='button'; at.className='atbtn'; at.dataset.to=id;
    at.onclick=()=>toggleAt(id); at.textContent='@'+p.label;
    document.getElementById('atbar').append(at);
    const pill=document.createElement('button');
    pill.type='button'; pill.className='member-pill'; pill.dataset.roster=id;
    pill.onclick=()=>rosterAt(id);
    pill.innerHTML='<div class="m-av '+senderClass(id)+'"></div><div class="m-info"><span class="m-name">'+esc(p.label)+'</span><span class="m-state"></span></div>';
    pill.querySelector('.m-state').id='st-'+id;
    const av=pill.querySelector('.m-av');
    av.textContent=p.avatar;
    if (p.img) {
      const img=document.createElement('img'); img.alt=p.label;
      img.onerror=()=>{av.textContent=p.avatar;}; img.src=p.img; av.replaceChildren(img);
    }
    dock.before(pill);
  }
  if (!HUB_CONFIG.desktop_enabled) {
    document.getElementById('desk-open').classList.add('hidden');
    document.getElementById('roster-bar').title='点成员快捷 @TA';
  }
}
renderPeople();
function parseHubTime(s){
  if (!s) return null;
  const raw = /(?:Z|[+-][0-9][0-9]:[0-9][0-9])$/i.test(s) ? s : s + 'Z';
  const d = new Date(raw);
  return isNaN(d.getTime()) ? null : d;
}
const cnTime = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', hour12:false, hour:'2-digit', minute:'2-digit', second:'2-digit'});
const cnShortTime = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', hour12:false, hour:'2-digit', minute:'2-digit'});
const cnDateTime = new Intl.DateTimeFormat('zh-CN', {timeZone:'Asia/Shanghai', hour12:false, month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit'});
function tlocal(s){ const d=parseHubTime(s); return d ? cnTime.format(d) : (s||''); }
function tcn(s){ const d=parseHubTime(s); return d ? cnDateTime.format(d).replaceAll('/','-') : (s||''); }

let room='general', cur=0, oldestCur=0, foldFloor=0, hasOlder=false,
    loading=false, foldsList=[], foldsExpanded=false, viewSeg=null,
    segHasOlder=false, searchMode=null, pollTimer=null, pollTick=0;
let latestFrom = null, pane = 'chat', apList = [], memberLastAt = {}, replyTarget = null;

async function boot(){
  try {
    await j('GET','/board?limit=1');
    showMain();
    loadRooms(); loadFolds(); loadMsgs(true); loadBoard(true); loadAps();
    if (!pollTimer){
      pollTimer = setInterval(()=>{
        pollTick++;
        loadMsgs(false).catch(()=>{});
        if (pollTick % 2 === 0){ loadBoard(false).catch(()=>{}); loadAps().catch(()=>{}); }
      }, 4000);
    }
  } catch(e){ showLogin(); }
}

async function loadRooms(){
  const d = await j('GET','/rooms');
  const sel = document.getElementById('roomsel'); sel.innerHTML='';
  for (const r of d.rooms){
    const o=document.createElement('option');
    o.value=r.room;
    o.textContent = (r.room==='general' ? '🏠 ' : '# ') + r.room;
    sel.appendChild(o);
  }
  sel.value = room;
}

function updateRosterSeen(groups){
  let changed = false;
  for (const g of groups){
    const k = g.from;
    if (!AT_TARGETS.includes(k)) continue;
    const d = parseHubTime(g.at);
    if (!d) continue;
    if (!memberLastAt[k] || d > memberLastAt[k]){ memberLastAt[k] = d; changed = true; }
  }
  if (!changed) return;
  for (const k of AT_TARGETS){
    const el = document.getElementById('st-'+k);
    if (!el) continue;
    const dt = memberLastAt[k];
    el.textContent = dt ? cnShortTime.format(dt) : '';
  }
}

function groupChatEvents(events){
  const groups = [];
  for (const e of events){
    const p = e.payload || {};
    const att = p.attachment || null;
    const g = groups[groups.length-1];
    if (g && !att && !g.att && g.from === e.from && g.text === (p.text||'') && (g.reply_to||'') === (e.reply_to||'')){
      if (e.to) g.tos.push(e.to); g.seq = e.seq; g.at = e.created_at;
    } else {
      groups.push({
        event_id: e.event_id,
        from: e.from,
        text: p.text || '',
        tos: e.to ? [e.to] : [],
        seq: e.seq,
        at: e.created_at,
        att: att,
        reply_to: e.reply_to || null,
        reply_preview: e.reply_preview || null
      });
    }
  }
  return groups;
}

// Voice playback controller (single active player)
let activeVoiceAudio = null, activeVoiceBtn = null;
function toggleVoicePlay(btn, url){
  if (activeVoiceBtn === btn && activeVoiceAudio){
    if (!activeVoiceAudio.paused){
      activeVoiceAudio.pause();
      btn.classList.remove('playing');
      btn.querySelector('.vplay').textContent = '▶';
    } else {
      activeVoiceAudio.play().catch(()=>actionFeedback('音频播放失败'));
      btn.classList.add('playing');
      btn.querySelector('.vplay').textContent = '⏸';
    }
    return;
  }
  if (activeVoiceAudio){
    try { activeVoiceAudio.pause(); } catch(e){}
    if (activeVoiceBtn){
      activeVoiceBtn.classList.remove('playing');
      const vp = activeVoiceBtn.querySelector('.vplay'); if (vp) vp.textContent = '▶';
    }
  }
  const aud = new Audio(url);
  activeVoiceAudio = aud;
  activeVoiceBtn = btn;
  btn.classList.add('playing');
  btn.querySelector('.vplay').textContent = '⏸';
  aud.onended = ()=>{
    btn.classList.remove('playing');
    btn.querySelector('.vplay').textContent = '▶';
    if (activeVoiceAudio === aud){ activeVoiceAudio = null; activeVoiceBtn = null; }
  };
  aud.onerror = ()=>{
    btn.classList.remove('playing');
    btn.querySelector('.vplay').textContent = '▶';
    actionFeedback('音频加载失败，可点文件保存后播放');
  };
  aud.play().catch(()=>{
    btn.classList.remove('playing');
    btn.querySelector('.vplay').textContent = '▶';
    actionFeedback('无法自动播放，请再点一下');
  });
}

function attHtml(a){
  const url = '/attachments/'+a.id;
  const sz = fmtBytes(a.size);
  if (a.kind === 'image'){
    return '<a href="'+url+'" data-att="'+a.id+'" data-kind="image" data-name="'+esc(a.filename)+'" data-size="'+esc(sz)+'"><img class="img-thumb" src="'+url+'" alt="'+esc(a.filename)+'"></a>';
  }
  if (a.kind === 'audio'){
    const sec = a.duration_ms ? Math.max(1, Math.round(a.duration_ms/1000)) : 1;
    const tr = a.transcript ? '<div class="voice-tr">'+esc(a.transcript)+'</div>' : '';
    return '<div class="voice-box">' +
      '<div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">' +
      '<button type="button" class="voice-pill" data-vplay="'+url+'">' +
      '<span class="vplay">▶</span>' +
      '<span class="voice-waves"><i></i><i></i><i></i><i></i><i></i></span>' +
      '<span>'+sec+'"</span></button>' +
      '<a href="'+url+'?download=1" class="msg-act" style="text-decoration:none" data-att="'+a.id+'" data-kind="audio" data-name="'+esc(a.filename)+'" data-ctype="'+esc(a.content_type||'audio/mp4')+'" data-size="'+esc(sz)+'">详情</a>' +
      '</div>' + tr + '</div>';
  }
  return '<a class="att-file-chip" href="'+url+'" data-att="'+a.id+'" data-kind="'+esc(a.kind||'file')+'" data-name="'+esc(a.filename)+'" data-ctype="'+esc(a.content_type||'')+'" data-size="'+esc(sz)+'">📄 '+esc(a.filename)+' <span style="color:var(--ink-muted)">'+sz+'</span></a>';
}

function messageNode(g){
  const identity = person(g.from);
  const div = document.createElement('div');
  div.className = 'msg sender-'+senderClass(g.from);
  div.id = 'msg-' + g.seq;
  div.dataset.from = g.from || 'unknown';
  if (g.event_id) div.dataset.eid = g.event_id;
  const targets = g.tos.map(t=>'<span class="at">@'+esc(person(t).label)+'</span>').join('');
  const atId = normalizeAtId(g.from);
  const avatarInner = identity.img
    ? '<img src="'+esc(identity.img)+'" alt="'+esc(identity.label)+'" draggable="false">'
    : esc(identity.avatar);

  let quoteHtml = '';
  if (g.reply_preview){
    const rp = g.reply_preview;
    quoteHtml = '<button type="button" class="quote-chip" data-jump="'+rp.seq+'">↩ <b>'+esc(person(rp.from).label)+'</b> #'+rp.seq+'：'+esc(rp.text)+'</button>';
  }

  let bodyHtml = '';
  if (g.att && g.att.kind === 'audio'){
    // For voice messages, show the audio player bubble + transcript cleanly without duplicating raw [语音 N"] text
    bodyHtml = attHtml(g.att);
  } else {
    const attBox = g.att ? '<div style="margin-top:'+(g.text ? '7px' : '0')+'">'+attHtml(g.att)+'</div>' : '';
    bodyHtml = esc(g.text) + attBox;
  }

  const avAttr = atId ? (' data-at="'+esc(atId)+'" title="长按 @'+esc(identity.label)+'"') : (' title="'+esc(identity.label)+'"');
  div.innerHTML = '<div class="avatar"'+avAttr+'>'+avatarInner+'</div>'+
    '<div class="msg-stack"><div class="msg-meta"><span class="who">'+esc(identity.label)+'</span>'+targets+
    '<span class="seq" title="消息序号">#'+g.seq+'</span><span class="time">'+tlocal(g.at)+'</span></div>'+
    '<div class="bubble">'+quoteHtml+bodyHtml+'</div>'+
    '<div class="msg-actions"></div></div>';

  const actRow = div.querySelector('.msg-actions');
  const rep = document.createElement('button');
  rep.type = 'button'; rep.className = 'msg-act';
  rep.textContent = '↩ 回复';
  rep.onclick = ()=>setReply(g);
  actRow.appendChild(rep);

  const copy = document.createElement('button');
  copy.type = 'button'; copy.className = 'msg-act';
  copy.textContent = '复制正文';
  const copyTxt = (g.att && g.att.kind === 'audio' && g.att.transcript) ? g.att.transcript : (g.text || '');
  copy.onclick = ()=>copyPlainText(copyTxt, copy);
  actRow.appendChild(copy);
  return div;
}

function setReply(g){
  const previewText = (g.att && g.att.kind === 'audio')
    ? ('[语音] ' + (g.att.transcript || ''))
    : (g.text || (g.att ? '[' + g.att.filename + ']' : ''));
  replyTarget = {event_id: g.event_id, seq: g.seq, from: g.from, text: previewText.slice(0, 80)};
  document.getElementById('replybar-text').textContent = '↩ 回复 ' + person(g.from).label + ' #' + g.seq + '：' + replyTarget.text;
  document.getElementById('replybar').classList.remove('hidden');
  const box = document.getElementById('inbox');
  if (box && !voiceMode) box.focus();
}
function clearReply(){
  replyTarget = null;
  document.getElementById('replybar').classList.add('hidden');
  document.getElementById('replybar-text').textContent = '';
}
function jumpToMessage(seq){
  const el = document.getElementById('msg-' + seq);
  if (!el){
    actionFeedback('原消息 #' + seq + ' 不在当前已加载列表，可点「加载更早」或搜 #' + seq);
    return;
  }
  el.scrollIntoView({behavior:'smooth', block:'center'});
  el.classList.add('flash');
  setTimeout(()=>el.classList.remove('flash'), 1400);
}

let feedbackTimer;
function actionFeedback(text){
  let node = document.getElementById('action-feedback');
  if (!node){
    node = document.createElement('div'); node.id = 'action-feedback';
    node.setAttribute('role','status'); node.setAttribute('aria-live','polite');
    document.body.appendChild(node);
  }
  clearTimeout(feedbackTimer); node.textContent = text; node.hidden = false;
  feedbackTimer = setTimeout(()=>{node.hidden = true;}, 3600);
}
function legacyCopy(text){
  const active = document.activeElement;
  const pos = active && typeof active.selectionStart === 'number' ? [active.selectionStart, active.selectionEnd] : null;
  const area = document.createElement('textarea');
  area.value = text; area.readOnly = true;
  area.style.cssText='position:fixed;left:0;top:0;width:1px;height:1px;opacity:0;font-size:16px';
  document.body.appendChild(area); area.focus({preventScroll:true}); area.select();
  area.setSelectionRange(0, area.value.length);
  let ok = false;
  try { ok = document.execCommand('copy'); } catch(e){ ok = false; }
  finally {
    area.remove();
    if (active && active.isConnected){
      active.focus({preventScroll:true});
      if (pos) active.setSelectionRange(pos[0], pos[1]);
    }
  }
  return ok;
}
async function copyPlainText(text, button){
  if (!text){ actionFeedback('这条消息没有可复制的正文'); return; }
  const generation = uiActionGeneration;
  if (button){
    if (!button.dataset.copyLabel) button.dataset.copyLabel = button.textContent;
    clearTimeout(button._copyResetTimer);
  }
  let ok = false;
  if (window.isSecureContext && navigator.clipboard && navigator.clipboard.writeText){
    try { await navigator.clipboard.writeText(text); ok = true; }
    catch(e){ if (generation !== uiActionGeneration) return; ok = legacyCopy(text); }
  } else { ok = legacyCopy(text); }
  if (generation !== uiActionGeneration) return;
  if (!ok){
    const panel = document.getElementById('copyview');
    const area = document.getElementById('copyview-text');
    area.value = text; panel.style.display = 'flex';
    area.focus({preventScroll:true}); area.select();
    actionFeedback('浏览器未允许一键复制，请长按下方正文复制');
    return;
  }
  actionFeedback('已复制正文');
  if (button){
    button.textContent = '已复制';
    button._copyResetTimer = setTimeout(()=>{button.textContent = button.dataset.copyLabel;}, 1800);
  }
}

function renderOlderControl(){
  const on = viewSeg ? segHasOlder : (searchMode ? searchMode.hasMore : hasOlder);
  const box = document.getElementById('msgs');
  if (!box) return;
  let bar = document.getElementById('olderbar');
  if (!on){
    if (bar) bar.remove();
    return;
  }
  if (!bar){
    bar = document.createElement('div');
    bar.id = 'olderbar';
    bar.className = 'older-inline';
    bar.innerHTML = '<button class="icon-btn sm" type="button" onclick="loadOlder()">↑ 加载更早消息</button>';
  }
  if (box.firstChild !== bar) box.prepend(bar);
}
async function loadMsgs(reset){
  if (searchMode){ if (reset) return loadSearchResults(true); return; }
  if (loading) return;
  loading = true;
  try {
    if (reset){ cur = 0; oldestCur = 0; foldFloor = 0; hasOlder = false; segHasOlder = false; }
    const tailReset = reset && !viewSeg;
    const box = document.getElementById('msgs');
    const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 48;
    if (reset) box.innerHTML='';
    let rounds = 0;
    while (true){
      let q;
      if (viewSeg && reset){
        q = '/rooms/'+room+'/messages?after='+viewSeg.after+'&until='+viewSeg.until+'&limit=100&tail=1';
      } else {
        q = '/rooms/'+room+'/messages?after='+cur+'&limit='+(tailReset ? 100 : 50);
        if (tailReset) q += '&tail=1';
        if (viewSeg) q += '&until='+viewSeg.until;
      }
      const d = await j('GET', q);
      if (rounds === 0 && cur === 0){
        if (!viewSeg && d.fold && d.fold.fold_after_seq > 0){
          cur = d.fold.fold_after_seq;
          foldFloor = d.fold.fold_after_seq;
        }
      }
      const groups = groupChatEvents(d.events);
      if (groups.length && oldestCur === 0) oldestCur = groups[0].seq;
      for (const g of groups){
        cur = Math.max(cur, g.seq);
        box.appendChild(messageNode(g));
      }
      if (!viewSeg && groups.length){
        latestFrom = groups[groups.length-1].from;
        updateRosterSeen(groups);
      }
      if (viewSeg && reset){ segHasOlder = !!d.has_older; break; }
      if (tailReset) hasOlder = !!d.has_older;
      if (tailReset || !reset || d.events.length < 50 || ++rounds > 20) break;
    }
    if (reset){
      const snap = ()=> box.scrollTop = box.scrollHeight;
      snap(); requestAnimationFrame(snap); setTimeout(snap, 120);
    } else if (nearBottom){
      box.scrollTop = box.scrollHeight;
    }
    const sb = document.getElementById('segbar');
    const st = document.getElementById('segtext');
    if (viewSeg){
      sb.style.display = 'flex';
      st.textContent = '正在查看折叠段 seq' + (viewSeg.after+1) + '–' + viewSeg.until + '：' + (viewSeg.label || '该段历史');
    } else {
      sb.style.display = 'none';
    }
    if (!viewSeg) updateChatDot();
    renderOlderControl();
  } finally { loading = false; }
}
async function loadOlder(){
  if (loading) return;
  if (searchMode) return loadSearchResults(false);
  const floor = viewSeg ? viewSeg.after : foldFloor;
  const hasMore = viewSeg ? segHasOlder : hasOlder;
  if (!hasMore || oldestCur <= floor + 1) return;
  loading = true;
  try {
    const box = document.getElementById('msgs');
    const oldHeight = box.scrollHeight;
    const oldTop = box.scrollTop;
    const q = '/rooms/'+room+'/messages?after='+floor+'&until='+(oldestCur-1)+'&limit=100&tail=1';
    const d = await j('GET', q);
    const groups = groupChatEvents(d.events);
    if (!groups.length){ if (viewSeg) segHasOlder = false; else hasOlder = false; renderOlderControl(); return; }
    const frag = document.createDocumentFragment();
    for (const g of groups) frag.appendChild(messageNode(g));
    const ob = document.getElementById('olderbar'); if (ob) ob.remove(); box.prepend(frag);
    oldestCur = groups[0].seq;
    if (viewSeg) segHasOlder = !!d.has_older; else hasOlder = !!d.has_older;
    const previousBehavior = box.style.scrollBehavior;
    box.style.scrollBehavior = 'auto';
    box.scrollTop = oldTop + (box.scrollHeight - oldHeight);
    requestAnimationFrame(()=>{ box.style.scrollBehavior = previousBehavior; });
    renderOlderControl();
  } finally { loading = false; }
}
async function loadFolds(){
  try {
    const d = await j('GET','/rooms/'+room+'/folds');
    foldsList = d.folds || [];
    renderFolds();
  } catch(e){}
}
function foldCardHtml(f, idx){
  const s = f.summary || '无摘要';
  const short = s.length > 34 ? s.slice(0,34) + '…' : s;
  return '<div class="foldcard" onclick="openFold(' + idx + ')">' +
    '<span>📁</span><span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:340px">' + esc(short) + '</span>' +
    '<span style="margin-left:auto;white-space:nowrap;opacity:.75">seq≤' + f.fold_after_seq + ' · ' + tcn(f.folded_at) + '</span></div>';
}
function renderFolds(){
  const fb = document.getElementById('foldbar');
  const box = document.getElementById('foldcards');
  const fp = document.getElementById('fold-pill-btn');
  const fc = document.getElementById('fold-pill-cnt');
  if (!foldsList.length){
    fb.style.display='none'; box.innerHTML='';
    if (fp) fp.classList.add('hidden');
    return;
  }
  if (fp){ fp.classList.remove('hidden'); if (fc) fc.textContent = foldsList.length; }
  fb.style.display = '';
  let html = '';
  if (foldsExpanded || foldsList.length <= 2){
    for (let i=0;i<foldsList.length;i++) html += foldCardHtml(foldsList[i], i);
  } else {
    html = foldCardHtml(foldsList[0], 0);
    const hidden = foldsList.length - 1;
    html += '<div class="foldcard" style="justify-content:center" onclick="event.stopPropagation();foldsExpanded=true;renderFolds()">📚 还有 ' + hidden + ' 段已折叠 · 展开列表 ▾</div>';
  }
  if (foldsExpanded && foldsList.length > 2){
    html += '<div class="foldcard" style="justify-content:center" onclick="event.stopPropagation();foldsExpanded=false;renderFolds()">▲ 收起列表</div>';
  }
  box.innerHTML = html;
}
async function openFold(idx){
  const f = foldsList[idx];
  if (!f) return;
  toggleToolsDrawer(false);
  const prev = idx > 0 ? foldsList[idx-1].fold_after_seq : 0;
  viewSeg = {after: prev, until: f.fold_after_seq, label: f.summary || ''};
  await loadMsgs(true);
}
function backToLatest(){
  viewSeg = null; searchMode = null;
  document.getElementById('senderr').textContent = '';
  loadMsgs(true);
}
async function doSearch(){
  const q = document.getElementById('searchbox').value.trim();
  const err = document.getElementById('senderr');
  if (!q || q.length > 100){ err.textContent = '关键词需 1-100 字'; return; }
  err.textContent = '';
  toggleToolsDrawer(false);
  searchMode = {q: q, before: 0, hasMore: true};
  viewSeg = null;
  await loadSearchResults(true);
}
async function loadSearchResults(reset){
  if (loading) return;
  loading = true;
  try {
    const box = document.getElementById('msgs');
    const oldHeight = box.scrollHeight;
    const oldTop = box.scrollTop;
    let q = '/rooms/'+room+'/search?q='+encodeURIComponent(searchMode.q)+'&limit=50';
    if (!reset) q += '&before='+searchMode.before;
    const d = await j('GET', q);
    const groups = groupChatEvents(d.results || []);
    if (reset){
      box.innerHTML='';
      if (!groups.length) box.innerHTML = '<div class="muted">没有找到「'+esc(searchMode.q)+'」相关消息</div>';
    }
    const frag = document.createDocumentFragment();
    for (const g of groups) frag.appendChild(messageNode(g));
    if (reset){
      box.appendChild(frag);
    } else {
      const ob = document.getElementById('olderbar'); if (ob) ob.remove(); box.prepend(frag);
      const previousBehavior = box.style.scrollBehavior;
      box.style.scrollBehavior = 'auto';
      box.scrollTop = oldTop + (box.scrollHeight - oldHeight);
      requestAnimationFrame(()=>{ box.style.scrollBehavior = previousBehavior; });
    }
    searchMode.before = d.next_before || 0;
    searchMode.hasMore = !!d.has_more;
    const sb = document.getElementById('segbar');
    const st = document.getElementById('segtext');
    sb.style.display = 'flex';
    st.textContent = '搜索结果:「'+searchMode.q+'」本页 '+groups.length+' 条'+(searchMode.hasMore ? '，可向上加载更早' : '，已到底');
    if (reset){
      const snap = ()=> box.scrollTop = box.scrollHeight;
      snap(); requestAnimationFrame(snap); setTimeout(snap, 120);
    }
    renderOlderControl();
  } finally { loading = false; }
}
function jumpBottom(){ backToLatest(); }

// ---------------- 发前预览 & 发后先看再存 ----------------
let pendingUploadFile = null, pendingPreviewUrl = null, pendingUploadRequest = null;
function previewBusy(active){
  const modal = document.getElementById('send-preview-modal');
  modal.querySelectorAll('button,input').forEach(el=>el.disabled=active);
  document.getElementById('sp-confirm-btn').textContent=active?'发送中…':'确认发送';
}
const ATT_TEXT_EXTS = ['txt','md','csv','json','log','py','js','ts','html','xml','yml','yaml','sh','ini','conf','sql'];
function attIsText(name, ctype){
  if (ctype && (ctype.indexOf('text/') === 0 || ctype === 'application/json')) return true;
  const ext = (name.split('.').pop() || '').toLowerCase();
  return ATT_TEXT_EXTS.indexOf(ext) >= 0;
}

function openSendPreview(f){
  if (document.getElementById('sp-confirm-btn').disabled) return;
  pendingUploadRequest = null;
  document.getElementById('sp-error').textContent='';
  const err = document.getElementById('senderr');
  err.textContent = '';
  if (f.size > HUB_CONFIG.max_file_bytes){ err.textContent = '文件上限为 '+fmtBytes(HUB_CONFIG.max_file_bytes); return; }
  if (f.type && f.type.startsWith('image/') && f.size > HUB_CONFIG.max_image_bytes){ err.textContent = '图片上限为 '+fmtBytes(HUB_CONFIG.max_image_bytes); return; }
  if (pendingPreviewUrl){ try { URL.revokeObjectURL(pendingPreviewUrl); } catch(e){} pendingPreviewUrl = null; }
  pendingUploadFile = f;
  const isImg = (f.type && f.type.startsWith('image/')) || /\.(png|jpe?g|gif|webp|bmp)$/i.test(f.name || '');
  const isAud = (f.type && f.type.startsWith('audio/')) || /\.(m4a|mp3|wav|ogg|aac|webm)$/i.test(f.name || '');
  const isVid = (f.type && f.type.startsWith('video/')) || /\.(mp4|mov|webm)$/i.test(f.name || '');
  document.getElementById('sp-heading').textContent = isImg ? '🖼️ 确认要发的图片' : '📄 发送前文件预览';
  const media = document.getElementById('sp-media');
  const metaHtml = '<div style="font-size:12.5px;color:var(--ink-soft);margin-top:8px;word-break:break-all"><b>'+esc(f.name)+'</b> · '+fmtBytes(f.size)+'</div>';
  if (isImg){
    pendingPreviewUrl = URL.createObjectURL(f);
    media.innerHTML = '<img src="'+pendingPreviewUrl+'" alt="待发送图片预览">' + metaHtml;
  } else if (isAud){
    pendingPreviewUrl = URL.createObjectURL(f);
    media.innerHTML = '<audio controls src="'+pendingPreviewUrl+'" style="width:100%"></audio>' + metaHtml;
  } else if (isVid){
    pendingPreviewUrl = URL.createObjectURL(f);
    media.innerHTML = '<video controls playsinline src="'+pendingPreviewUrl+'" style="max-width:100%;max-height:36vh;border-radius:10px"></video>' + metaHtml;
  } else if (attIsText(f.name || '', f.type || '') && f.size <= 2*1024*1024){
    media.innerHTML = '<div style="font-size:28px">📝</div>' + metaHtml + '<pre class="preview-text-snippet" id="sp-text-snip">正在读取预览…</pre>';
    f.text().then(t=>{
      const el = document.getElementById('sp-text-snip');
      if (el && pendingUploadFile===f) el.textContent = t.slice(0, 2000) + (t.length > 2000 ? '\n…（仅展示前 2000 字）' : '');
    }).catch(()=>{});
  } else {
    media.innerHTML = '<div style="font-size:34px">📦</div>' + metaHtml + '<div style="font-size:11.5px;color:var(--ink-muted);margin-top:4px">'+(esc(f.type || '普通文件'))+'</div>';
  }
  document.getElementById('sp-caption').value = document.getElementById('inbox').value.trim();
  document.getElementById('send-preview-modal').classList.remove('hidden');
}
function closeSendPreview(force=false){
  if (!force && document.getElementById('sp-confirm-btn').disabled) return;
  previewBusy(false);
  pendingUploadRequest=null;
  document.getElementById('sp-error').textContent='';
  document.getElementById('sp-caption').value='';
  document.getElementById('send-preview-modal').classList.add('hidden');
  document.getElementById('sp-media').innerHTML = '';
  pendingUploadFile = null;
  if (pendingPreviewUrl){ try { URL.revokeObjectURL(pendingPreviewUrl); } catch(e){} pendingPreviewUrl = null; }
}
function repickAttachment(){
  closeSendPreview();
  document.getElementById('filein').click();
}
async function confirmSendPreview(){
  const f=pendingUploadFile, caption=document.getElementById('sp-caption').value.trim();
  if (!f || document.getElementById('sp-confirm-btn').disabled) return;
  previewBusy(true);
  document.getElementById('sp-error').textContent='';
  try {
    await sendFile(f, caption);
    if (pendingUploadFile===f) closeSendPreview(true);
  } catch (e) {
    if (pendingUploadFile===f) {
      previewBusy(false);
      document.getElementById('sp-error').textContent='未确认送达，请先核对群聊。再次确认会沿用本次发送编号。';
    }
  }
}

function openImageLightbox(id, name, sizeLabel){
  const url = '/attachments/' + id;
  const img = document.getElementById('imgview-img');
  img.classList.remove('zoomed');
  img.src = url;
  document.getElementById('imgview-title').textContent = (name || '图片') + (sizeLabel ? (' · ' + sizeLabel) : '');
  window._imgdl = {id: id, name: name || 'image.jpg'};
  document.getElementById('imgview').style.display = 'flex';
}
document.getElementById('imgview-img').onclick = function(){ this.classList.toggle('zoomed'); };

async function attBlob(id, download){
  try {
    const r = await fetch('/attachments/'+id+(download?'?download=1':''), {credentials:'same-origin'});
    if (r.status === 401){ showLogin(); return null; }
    if (!r.ok){ alert('加载失败: HTTP ' + r.status); return null; }
    const blob = await r.blob();
    const cd = (r.headers.get('Content-Disposition')||'');
    const tag = "filename*=UTF-8''";
    const i = cd.indexOf(tag);
    const name = i >= 0 ? decodeURIComponent(cd.slice(i + tag.length).split(';')[0]) : 'download';
    return {blob: blob, name: name, id:id, ctype: r.headers.get('Content-Type')||''};
  }catch(e){ alert('加载失败: ' + (e.message||e)); return null; }
}
function attDownload(id, name){
  if (!/^[0-9a-f]{32}$/.test(id || '')){ actionFeedback('附件编号无效'); return; }
  if (navigator.userAgent.includes('TechHubAndroid/') && !navigator.userAgent.includes('TechHubDownload/1')){
    alert('当前 TechHub App 版本尚不支持保存附件，请安装新版后重试。文字附件仍可预览并复制正文；也可在浏览器登录群聊后下载。');
    return;
  }
  const a = document.createElement('a');
  a.href = '/attachments/'+id+'?download=1'; a.download = name || 'download';
  document.body.appendChild(a); a.click();
  setTimeout(()=>a.remove(), 1000);
  actionFeedback(navigator.userAgent.includes('TechHubDownload/1')
    ? '已请求保存，请在系统窗口选择位置' : '已发起下载，请查看浏览器下载列表');
}
let attachmentPreviewGeneration = 0;
async function attOpen(id, name, ctype, sizeLabel, kind){
  const generation = ++attachmentPreviewGeneration;
  const titleEl = document.getElementById('attview-title');
  const noteEl = document.getElementById('attview-note');
  const bodyEl = document.getElementById('attview-body');
  const richEl = document.getElementById('attview-rich');
  const copyBtn = document.getElementById('attview-copy');
  titleEl.textContent = (name || '文件') + (sizeLabel ? (' · ' + sizeLabel) : '');
  noteEl.textContent = '';
  window._attdl = {id: id, name: name || 'download', text: ''};

  const url = '/attachments/' + id;
  const isPdf = (ctype || '').toLowerCase() === 'application/pdf' || /\.pdf$/i.test(name || '');
  const isAud = kind === 'audio' || (ctype || '').startsWith('audio/') || /\.(m4a|mp3|wav|ogg|aac)$/i.test(name || '');
  const isVid = kind === 'video' || (ctype || '').startsWith('video/') || /\.(mp4|mov|webm)$/i.test(name || '');

  if (attIsText(name || '', ctype || '')){
    richEl.style.display = 'none'; richEl.innerHTML = '';
    bodyEl.style.display = ''; bodyEl.textContent = '正在加载预览…';
    copyBtn.style.display = ''; copyBtn.textContent = '复制全文';
    document.getElementById('attview').style.display = 'flex';
    const got = await attBlob(id, false);
    if (!got || generation !== attachmentPreviewGeneration) return;
    const text = await got.blob.text();
    if (generation !== attachmentPreviewGeneration) return;
    bodyEl.textContent = text.slice(0, 2000000);
    window._attdl = {id: got.id, name: got.name, text: text};
    noteEl.textContent = text.length > 2000000 ? '预览仅显示前 200 万字符；复制全文和保存仍包含完整文件。' : '';
    return;
  }

  // Non-text file: always preview first, then user decides whether to click "保存文件"
  bodyEl.style.display = 'none'; bodyEl.textContent = '';
  copyBtn.style.display = 'none';
  richEl.style.display = '';
  if (isAud){
    richEl.innerHTML = '<div style="text-align:center;padding:18px 8px"><div style="font-size:36px;margin-bottom:10px">🎵</div><audio controls src="'+url+'" style="width:100%"></audio><div class="muted" style="margin-top:10px">可先在这里试听，需要再点右上角「保存文件」</div></div>';
  } else if (isVid){
    richEl.innerHTML = '<div style="text-align:center"><video controls playsinline src="'+url+'" style="max-width:100%;max-height:60vh;border-radius:10px"></video></div>';
  } else if (isPdf){
    document.getElementById('attview').style.display='flex';
    richEl.textContent='正在读取 PDF…';
    let inline=false;
    try{
      const probe=await fetch(url,{method:'GET',credentials:'same-origin',redirect:'error',headers:{Range:'bytes=0-3'}});
      if (probe.body) probe.body.cancel().catch(()=>{});
      if (generation!==attachmentPreviewGeneration) return;
      if (probe.status===401) { showLogin(); return; }
      inline=probe.ok && (probe.headers.get('Content-Type')||'').split(';')[0].trim().toLowerCase()==='application/pdf'
        && !/^\s*attachment/i.test(probe.headers.get('Content-Disposition')||'')
        && !navigator.userAgent.includes('TechHubAndroid/') && navigator.pdfViewerEnabled!==false;
    } catch (_) {}
    if (generation!==attachmentPreviewGeneration) return;
    if (!inline) { richEl.textContent='PDF 文件 · '+(sizeLabel||name||'文档')+'。可点「保存文件」后用本机阅读器打开。'; return; }
    richEl.innerHTML = '<iframe src="'+url+'" style="width:100%;height:65vh;border:1px solid var(--border);border-radius:10px;background:#fff"></iframe><div class="muted" style="margin-top:6px">如手机 WebView 未直接渲染 PDF，可点右上角「保存文件」用系统查看</div>';
  } else {
    richEl.innerHTML = '<div style="text-align:center;padding:28px 12px"><div style="font-size:44px;margin-bottom:8px">📦</div><div style="font-weight:700;font-size:15px;word-break:break-all">'+esc(name || '文件')+'</div><div class="muted" style="margin-top:6px">大小：'+esc(sizeLabel || '未知')+' · 类型：'+esc(ctype || '二进制文件')+'</div><div class="muted" style="margin-top:10px">该格式暂不支持页内直接展开，确认无误后点右上角「保存文件」即可。</div></div>';
  }
  document.getElementById('attview').style.display = 'flex';
}

async function sendFile(f, captionText){
  const err = document.getElementById('senderr');
  err.textContent = '';
  let text = (captionText != null ? captionText : document.getElementById('inbox').value.trim());
  const chosen = selectedForText(text);
  const missing = chosen.filter(id=>!AT_PATTERNS[id].test(text)).map(id=>AT_TOKENS[id]);
  if (missing.length && text) text = missing.join(' ') + ' ' + text;
  else if (missing.length && !text) text = missing.join(' ') + ' ' + f.name;
  try {
    let q = '/rooms/'+room+'/attachments?filename='+encodeURIComponent(f.name)+'&text='+encodeURIComponent(text.slice(0,2000));
    if (chosen.length) q += '&to=' + encodeURIComponent(chosen.join(','));
    if (replyTarget && replyTarget.event_id) q += '&reply_to=' + encodeURIComponent(replyTarget.event_id);
    if (!pendingUploadRequest || pendingUploadRequest.q!==q) pendingUploadRequest={q,key:uid()};
    const request=pendingUploadRequest;
    const r = await fetch(q, {method:'POST', headers:{'X-Requested-With':'XMLHttpRequest','Idempotency-Key':request.key}, credentials:'same-origin', body:f});
    if (pendingUploadRequest!==request) return;
    if (r.status === 401){ showLogin(); throw new Error('401'); }
    const data = await r.json().catch(()=>null);
    if (pendingUploadRequest!==request) return;
    if (!r.ok) throw new Error((data && data.message) || r.status);
    document.getElementById('inbox').value='';
    inlineAt.clear(); selectedAt.clear(); renderAtBar(); clearReply(); fitInbox();
    await loadMsgs(false);
    const box = document.getElementById('msgs');
    box.scrollTop = box.scrollHeight;
  } catch(e){ if (pendingUploadFile===f) err.textContent = '发送失败: ' + (e.message || e); throw e; }
}
document.getElementById('attachbtn').onclick = ()=> document.getElementById('filein').click();
document.getElementById('filein').addEventListener('change', (e)=>{
  const f = e.target.files[0]; e.target.value = '';
  if (f) openSendPreview(f);
});

// ---------------- 按住说话发语音（Android 原生桥 + 浏览器 MediaRecorder 双通道） ----------------
let voiceRequest = 0;
let voiceMode = false, voiceRecording = false, voiceCancel = false, voiceStartY = 0,
    voiceStartMs = 0, voiceClock = null, webMediaRec = null, webAudioChunks = [], webStream = null;

function toggleVoiceMode(){
  if (voiceMode) endVoiceHold(true);
  voiceMode = !voiceMode;
  document.getElementById('inbox').classList.toggle('hidden', voiceMode);
  document.getElementById('sendbtn').classList.toggle('hidden', voiceMode);
  document.getElementById('voice-hold-btn').classList.toggle('hidden', !voiceMode);
  document.getElementById('voice-mode-btn').textContent = voiceMode ? '⌨️' : '🎙️';
  if (!voiceMode) document.getElementById('inbox').focus();
}
function showVoiceHud(show, cancelling){
  const hud = document.getElementById('voice-hud');
  const card = document.getElementById('voice-hud-card');
  const btn = document.getElementById('voice-hold-btn');
  hud.classList.toggle('hidden', !show);
  card.classList.toggle('cancel', !!cancelling);
  btn.classList.toggle('recording', show && !cancelling);
  btn.classList.toggle('cancelling', show && !!cancelling);
  document.getElementById('voice-hud-icon').textContent = cancelling ? '🗑️' : '🎙️';
  document.getElementById('voice-hud-hint').textContent = cancelling ? '松开手指，取消发送' : '松开直接发送 · 上滑取消';
  btn.textContent = show ? (cancelling ? '松开 取消' : '松开 发送 · 上滑取消') : '🎙️ 按住 说话';
}
function fmtClock(ms){
  const s = Math.max(0, Math.floor(ms/1000));
  return Math.floor(s/60) + ':' + String(s%60).padStart(2,'0');
}
window.__onTechHubVoiceDone = function(raw){
  let d = raw;
  if (typeof raw === 'string'){ try { d = JSON.parse(raw); } catch(e){ d = {ok:false, error:raw}; } }
  if (d && d.ok){
    inlineAt.clear(); selectedAt.clear(); renderAtBar(); clearReply();
    loadMsgs(false).then(()=>{
      const box = document.getElementById('msgs');
      box.scrollTop = box.scrollHeight;
    }).catch(()=>{});
    actionFeedback(d.transcript ? ('🎙️ 已发送：' + d.transcript.slice(0, 24)) : '🎙️ 语音已发送');
  } else {
    actionFeedback('语音未发送：' + ((d && d.error) || '请重试'));
  }
};

function validNativeRecipients(){
  if (selectedAt.size > 8 || [...selectedAt].some(id=>!/^[A-Za-z0-9_-]{1,32}$/.test(id))) {
    actionFeedback('安卓语音每次可点名 8 位成员，身份名使用 1 至 32 个英文字母、数字、下划线或短横线。');
    return false;
  }
  return true;
}

async function startVoiceHold(clientY){
  if (voiceRecording) return;
  voiceStartY = clientY || 0;
  voiceCancel = false;
  if (window.TechHubVoice && typeof window.TechHubVoice.start === 'function'){
    if (!validNativeRecipients()) return;
    const res = String(window.TechHubVoice.start() || '');
    if (res === 'permission_requested'){
      actionFeedback('请允许麦克风权限后，再按住说话～');
      return;
    }
    if (res !== 'ok'){
      actionFeedback('录音启动失败：' + res);
      return;
    }
    voiceRecording = true;
    voiceStartMs = Date.now();
    document.getElementById('voice-hud-time').textContent = '0:00';
    showVoiceHud(true, false);
    clearInterval(voiceClock);
    voiceClock = setInterval(()=>{
      document.getElementById('voice-hud-time').textContent = fmtClock(Date.now() - voiceStartMs);
    }, 250);
    return;
  }
  // Browser fallback (requires HTTPS or localhost)
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || typeof MediaRecorder === 'undefined'){
    actionFeedback('当前网页环境不支持直接录音，请使用新版 TechHub 手机 App (0.2.4+) 按住发语音～');
    return;
  }
  const pending = ++voiceRequest;
  try {
    const stream = await navigator.mediaDevices.getUserMedia({audio: true});
    if (pending !== voiceRequest || document.hidden) {
      stream.getTracks().forEach(t=>t.stop());
      return;
    }
    webStream = stream;
    const chunks = webAudioChunks = [];
    const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus') ? 'audio/webm;codecs=opus' : '';
    webMediaRec = mime ? new MediaRecorder(webStream, {mimeType: mime}) : new MediaRecorder(webStream);
    webMediaRec.ondataavailable = ev=>{ if (ev.data && ev.data.size > 0) chunks.push(ev.data); };
    webMediaRec.start();
    voiceRecording = true;
    voiceStartMs = Date.now();
    document.getElementById('voice-hud-time').textContent = '0:00';
    showVoiceHud(true, false);
    clearInterval(voiceClock);
    voiceClock = setInterval(()=>{
      document.getElementById('voice-hud-time').textContent = fmtClock(Date.now() - voiceStartMs);
    }, 250);
  } catch(e){
    if (pending !== voiceRequest) return;
    if (webStream) webStream.getTracks().forEach(t=>t.stop());
    webStream = webMediaRec = null;
    actionFeedback('无法打开麦克风：' + (e.message || e));
  }
}

function moveVoiceHold(clientY){
  if (!voiceRecording) return;
  const shouldCancel = (voiceStartY - clientY) > 56;
  if (shouldCancel !== voiceCancel){
    voiceCancel = shouldCancel;
    showVoiceHud(true, voiceCancel);
  }
}

async function endVoiceHold(forceCancel){
  ++voiceRequest;
  if (!voiceRecording) return;
  voiceRecording = false;
  clearInterval(voiceClock);
  const cancelled = forceCancel || voiceCancel;
  const durMs = Date.now() - voiceStartMs;
  showVoiceHud(false, false);

  if (window.TechHubVoice && typeof window.TechHubVoice.stopAndSend === 'function'){
    if (cancelled || durMs < 400){
      try { window.TechHubVoice.cancel(); } catch(e){}
      actionFeedback(cancelled ? '已取消语音' : '说话时间太短啦');
      return;
    }
    const chosen = AT_TARGETS.filter(id=>selectedAt.has(id)).join(',');
    const rto = (replyTarget && replyTarget.event_id) ? replyTarget.event_id : '';
    actionFeedback('🎙️ 正在转文字并发送…');
    if (!validNativeRecipients()){ window.TechHubVoice.cancel(); return; }
    window.TechHubVoice.stopAndSend(room, chosen, rto);
    return;
  }

  // Browser MediaRecorder finish
  const rec = webMediaRec;
  const st = webStream;
  webMediaRec = null; webStream = null;
  if (!rec) return;
  const chunks = webAudioChunks, generation = uiActionGeneration, voiceRoom = room;
  const chosen = AT_TARGETS.filter(id=>selectedAt.has(id)).join(',');
  const rto = replyTarget?.event_id || '';
  rec.onstop = async ()=>{
    if (cancelled || durMs < 400){
      actionFeedback(cancelled ? '已取消语音' : '说话时间太短啦');
      return;
    }
    if (generation !== uiActionGeneration) return;
    const blob = new Blob(chunks, {type: rec.mimeType || 'audio/webm'});
    const ext = (rec.mimeType || '').includes('mp4') ? '.m4a' : '.webm';
    let q = '/rooms/'+voiceRoom+'/voice?filename=voice-'+Date.now()+ext+'&duration_ms='+durMs;
    if (chosen) q += '&to=' + encodeURIComponent(chosen);
    if (rto) q += '&reply_to=' + encodeURIComponent(rto);
    actionFeedback('🎙️ 正在转文字并发送…');
    try {
      const r = await fetch(q, {
        method:'POST',
        headers:{'X-Requested-With':'XMLHttpRequest','Idempotency-Key':uid(),'Content-Type': blob.type || 'audio/webm'},
        credentials:'same-origin',
        body: blob
      });
      if (r.status === 401){ showLogin(); return; }
      const d = await r.json().catch(()=>null);
      if (!r.ok) throw new Error((d && d.message) || r.status);
      window.__onTechHubVoiceDone(d);
    } catch(e){ actionFeedback('语音发送失败: ' + (e.message || e)); }
  };
  try { rec.stop(); } finally { if (st) st.getTracks().forEach(t=>t.stop()); }
}

(function bindVoiceBtn(){
  const btn = document.getElementById('voice-hold-btn');
  btn.addEventListener('touchstart', e=>{ e.preventDefault(); startVoiceHold(e.touches[0].clientY); }, {passive:false});
  btn.addEventListener('touchmove', e=>{ e.preventDefault(); if(e.touches[0]) moveVoiceHold(e.touches[0].clientY); }, {passive:false});
  btn.addEventListener('touchend', e=>{ e.preventDefault(); endVoiceHold(false); }, {passive:false});
  btn.addEventListener('touchcancel', e=>{ e.preventDefault(); endVoiceHold(true); }, {passive:false});
  btn.addEventListener('mousedown', e=>{ if(e.button===0) startVoiceHold(e.clientY); });
  window.addEventListener('mousemove', e=>{ if(voiceRecording) moveVoiceHold(e.clientY); });
  window.addEventListener('mouseup', ()=>endVoiceHold(false));
  window.addEventListener('pagehide', ()=>endVoiceHold(true));
  document.addEventListener('visibilitychange', ()=>{ if (document.hidden) endVoiceHold(true); });
})();

function escapeRegex(s){ return String(s).replace(/[.*+?^$()|[\]\\{}]/g, '\\$&'); }
const AT_TOKENS = Object.fromEntries(AT_TARGETS.map(id=>[id,'@'+person(id).label]));
const AT_PATTERNS = Object.fromEntries(AT_TARGETS.map(id=>[id, new RegExp(
  '(?:^|[^A-Za-z0-9._%+-])@(?:'+[id,person(id).label].map(escapeRegex).join('|')+')(?![A-Za-z0-9_-])','i')]));
let selectedAt = new Set();
// 只有长按写进正文的点名跟随文本。语音和成员栏可独立选人。
const inlineAt = new Map();
function selectedForText(text){
  return AT_TARGETS.filter(id=>selectedAt.has(id) &&
    (!inlineAt.has(id) || AT_PATTERNS[id].test(text)));
}
function syncInlineAt(){
  let changed = false;
  for (const [id, added] of inlineAt){
    const text = inboxEl.value;
    if (!AT_PATTERNS[id].test(text)){
      inlineAt.delete(id);
      selectedAt.delete(id);
      changed = true;
    } else if (added && !text.includes(AT_TOKENS[id])){
      inlineAt.set(id, null);
    }
  }
  if (changed) renderAtBar();
}
function removeInlineAt(id){
  const added = inlineAt.get(id);
  inlineAt.delete(id);
  if (!added) return;
  const text = inboxEl.value, tag = AT_TOKENS[id];
  const start = text.indexOf(tag);
  // 保留手写别名和重复的同名文本。
  if (start < 0 || start !== text.lastIndexOf(tag)) return;
  const match = AT_PATTERNS[id].exec(text);
  if (!match || match.index + match[0].length !== start + tag.length) return;
  let left = text.slice(0,start);
  let right = text.slice(start+tag.length);
  if (right.startsWith(' ')) right = right.slice(1);
  if (!right && added.space && left.endsWith(' ')) left = left.slice(0,-1);
  inboxEl.value = left + right;
  fitInbox();
}

function normalizeAtId(raw){
  if (!raw || raw === 'human') return '';
  return AT_TARGETS.includes(raw) ? raw : '';
}
function renderAtBar(){
  document.querySelectorAll('#atbar .atbtn').forEach(b=>{
    const on = selectedAt.has(b.dataset.to);
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  document.querySelectorAll('#roster-bar .member-pill[data-roster]').forEach(p=>{
    p.classList.toggle('on', selectedAt.has(p.dataset.roster));
  });
  const box = document.getElementById('inbox');
  if (box){
    const chosen = AT_TARGETS.filter(id=>selectedAt.has(id));
    box.placeholder = chosen.length ? ('发给 ' + chosen.map(id=>'@' + person(id).label).join(' ') + ' …') : '说点什么…（长按头像可 @TA）';
  }
}
function mentionFromAvatar(rawId){
  const id = normalizeAtId(rawId);
  if (!id) return;
  if (pane !== 'chat') sw('chat');
  selectedAt.add(id);
  renderAtBar();
  const box = document.getElementById('inbox');
  const tok = AT_TOKENS[id] || ('@' + person(id).label);
  if (box && !voiceMode){
    const cur = box.value;
    if (!AT_PATTERNS[id] || !AT_PATTERNS[id].test(cur)){
      const sep = (cur && !/\s$/.test(cur)) ? ' ' : '';
      box.value = cur + sep + tok + ' ';
      inlineAt.set(id, {space: !!sep});
      fitInbox();
    } else if (!inlineAt.has(id)){
      inlineAt.set(id, null);
    }
    box.focus();
    try { box.setSelectionRange(box.value.length, box.value.length); } catch(e){}
  }
  try { if (navigator.vibrate) navigator.vibrate(25); } catch(e){}
  actionFeedback('已 ' + tok + (voiceMode ? '（直接按住说话即可）' : ''));
}
(function bindAvatarLongPress(){
  const msgsEl = document.getElementById('msgs');
  let timer = null, activeAv = null, startX = 0, startY = 0;
  function cancel(){
    if (timer){ clearTimeout(timer); timer = null; }
    if (activeAv){ activeAv.classList.remove('pressing'); activeAv = null; }
  }
  msgsEl.addEventListener('pointerdown', e=>{
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    const av = e.target && e.target.closest ? e.target.closest('.msg .avatar[data-at]') : null;
    if (!av) return;
    cancel();
    activeAv = av; startX = e.clientX; startY = e.clientY;
    av.classList.add('pressing');
    timer = setTimeout(()=>{
      const target = activeAv;
      cancel();
      if (target) mentionFromAvatar(target.dataset.at);
    }, 380);
  });
  msgsEl.addEventListener('pointermove', e=>{
    if (!timer) return;
    if (Math.hypot(e.clientX - startX, e.clientY - startY) > 10) cancel();
  });
  for (const evName of ['pointerup','pointercancel','pointerleave','scroll']) {
    msgsEl.addEventListener(evName, cancel, {passive:true});
  }
  msgsEl.addEventListener('contextmenu', e=>{
    const av = e.target && e.target.closest ? e.target.closest('.msg .avatar[data-at]') : null;
    if (!av) return;
    e.preventDefault();
    cancel();
    mentionFromAvatar(av.dataset.at);
  });
})();
function toggleAt(id){
  if (selectedAt.delete(id)) removeInlineAt(id); else selectedAt.add(id);
  renderAtBar();
  const box = document.getElementById('inbox');
  if (box && !voiceMode) box.focus();
}
function rosterAt(id){
  if (pane !== 'chat') sw('chat');
  toggleAt(id);
}
function focusChatInput(){
  if (pane !== 'chat') sw('chat');
  const box = document.getElementById('inbox');
  if (box && !voiceMode) box.focus();
}
async function sendMsg(){
  let t = document.getElementById('inbox').value.trim();
  if (!t) return;
  const chosen = selectedForText(t);
  const missing = chosen.filter(id=>!AT_PATTERNS[id].test(t)).map(id=>AT_TOKENS[id]);
  if (missing.length) t = missing.join(' ') + ' ' + t;
  const body = chosen.length ? {text:t, to:chosen} : {text:t};
  if (replyTarget && replyTarget.event_id) body.reply_to = replyTarget.event_id;
  const err = document.getElementById('senderr');
  err.textContent = '';
  try {
    await j('POST','/rooms/'+room+'/messages',body);
    document.getElementById('inbox').value='';
    inlineAt.clear(); selectedAt.clear(); renderAtBar(); clearReply(); fitInbox();
    await loadMsgs(false);
    const box = document.getElementById('msgs');
    box.scrollTop = box.scrollHeight;
  } catch(e){
    err.textContent = '发送失败: ' + (e.message || e);
  }
}

// ---------------- 待办与拍板看板 ----------------
let boardItems = [], boardFilter = 'all', doneOpen = true, boardFp = null, editingNoteId = null;
const SOURCE_META = {
  wish:['wish','⭐ 群友许愿'],
  mail:['mail','📧 邮箱'],
  issue:['issue','🐛 GitHub Issue'],
  group:['group','💬 群反馈'],
  human:['human','🧡 随手记'],
  internal:['internal','✨ 协作排期']
};
const PROJ_LABEL = {frontend:"前端",backend:"后端",docs:"文档",orbis:'Orbis', st:'ST', market:'社区/市场', techhub:'TechHub', other:'其他'};
const ST_META = {
  need_decision:['st-need','🔴 等你拍板'],
  in_progress:['st-prog','🔵 正在做'],
  todo:['st-todo','🟡 排期中'],
  done:['st-done','✅ 已搞定'],
  deferred:['st-def','⏸ 先暂缓'],
  rejected:['st-def','✖ 已否决']
};

function updateBoardBadges(){
  const allNeed = boardItems.filter(x=>x.status==='need_decision');
  const totalNeed = allNeed.length + apList.length;
  const badge = document.getElementById('board-need-badge');
  badge.textContent = totalNeed;
  badge.classList.toggle('hidden', totalNeed === 0);
  const banner = document.getElementById('chat-decision-banner');
  banner.classList.toggle('hidden', allNeed.length === 0);
  if (allNeed.length){
    document.getElementById('banner-need-cnt').textContent = allNeed.length;
    document.getElementById('banner-need-preview').textContent = allNeed.slice(0,3).map((x,i)=>(i+1)+'. '+x.title).join('  ·  ');
  }
}

async function loadBoard(force){
  const d = await j('GET','/board?limit=300');
  const next = d.items || [];
  const fp = JSON.stringify(next.map(x=>[x.id,x.status,x.updated_at,x.decision_text,x.progress_note,x.title]));
  boardItems = next;
  updateBoardBadges();
  const activeEl = document.activeElement;
  const typingNote = activeEl && activeEl.tagName === 'INPUT' && (activeEl.id || '').startsWith('note-');
  const hasDraft = Array.from(document.querySelectorAll('input[id^="note-"]')).some(el=>el.value.trim());
  if (force || (fp !== boardFp && !typingNote && !hasDraft)){
    boardFp = fp;
    renderBoard();
  }
}

function setBoardFilter(f){
  boardFilter = f;
  document.querySelectorAll('#filter-row .fchip').forEach(b=>b.classList.toggle('on', b.dataset.f === f));
  renderBoard();
}
function toggleDoneSec(){
  doneOpen = !doneOpen;
  document.getElementById('list-done').classList.toggle('hidden', !doneOpen);
  document.getElementById('done-arrow').textContent = doneOpen ? '▾' : '▸';
}

function boardCardHtml(item){
  const [srcCls, srcTxt] = SOURCE_META[item.source] || ['internal', item.source || '协作'];
  const projTxt = PROJ_LABEL[item.project] || item.project || '其他';
  const [stCls, stTxt] = ST_META[item.status] || ['st-def', item.status];
  const ownerTxt = person(item.owner).label;
  let optsHtml = '';
  if (item.status === 'need_decision'){
    const opts = Array.isArray(item.options) ? item.options : [];
    const grid = opts.length ? (
      '<div class="opt-grid">' + opts.map(o =>
        '<button type="button" class="opt-card'+(o.rec?' rec':'')+'" data-bdecide="'+item.id+'" data-opt="'+esc(o.key)+'">' +
        '<div class="opt-title">'+esc(o.label)+(o.rec?' <span class="rec-badge">推荐</span>':'')+'</div>' +
        (o.desc ? '<div class="opt-desc">'+esc(o.desc)+'</div>' : '') +
        '</button>'
      ).join('') + '</div>'
    ) : '';
    optsHtml = '<div class="opts-box">' +
      '<div class="opts-hint">👇 选一个方案，或写下你的决定</div>' +
      grid +
      '<div class="custom-decide">' +
      '<input type="text" id="note-'+item.id+'" placeholder="想补一句备注，或直接写你的决定…">' +
      '<button type="button" class="icon-btn sm primary" data-bdecide="'+item.id+'" data-opt="custom">按我的话拍板</button>' +
      '</div></div>';
  }
  const stamp = item.decision_text ? '<div class="decided-stamp">📌 我拍板：'+esc(item.decision_text)+'</div>' : '';
  let ops = '';
  if (item.status === 'todo' || item.status === 'in_progress'){
    ops = '<div class="bcard-ops">' +
      '<button type="button" class="icon-btn sm ok" data-bstatus="'+item.id+'" data-st="done">✅ 标为已搞定</button>' +
      '<button type="button" class="icon-btn sm" data-bnote="'+item.id+'">✏️ 补备注</button>' +
      '<button type="button" class="icon-btn sm" data-bstatus="'+item.id+'" data-st="deferred">⏸ 暂缓</button>' +
      '<button type="button" class="icon-btn sm" data-bdel="'+item.id+'">🗑️ 删除</button>' +
      '</div>';
  } else if (item.status === 'done' || item.status === 'deferred' || item.status === 'rejected'){
    ops = '<div class="bcard-ops">' +
      '<button type="button" class="icon-btn sm" data-bstatus="'+item.id+'" data-st="todo">↩️ 重新打开</button>' +
      '<button type="button" class="icon-btn sm" data-bnote="'+item.id+'">✏️ 补备注</button>' +
      '<button type="button" class="icon-btn sm" data-bdel="'+item.id+'">🗑️ 删除</button>' +
      '</div>';
  } else {
    ops = '<div class="bcard-ops">' +
      '<button type="button" class="icon-btn sm" data-bnote="'+item.id+'">✏️ 补备注</button>' +
      '<button type="button" class="icon-btn sm" data-bdel="'+item.id+'">🗑️ 删除</button>' +
      '</div>';
  }
  return '<div class="bcard'+(item.status==='need_decision'?' need':'')+'">' +
    '<div class="bcard-head">' +
    '<div class="bcard-title">#'+item.id+' '+esc(item.title)+'</div>' +
    '<span class="tag '+srcCls+'">'+esc(srcTxt)+'</span>' +
    '<span class="tag proj">'+esc(projTxt)+'</span>' +
    '<span class="tag '+stCls+'">'+stTxt+'</span>' +
    '</div>' +
    '<div class="bcard-meta">' +
    '<span>负责：<b>'+esc(ownerTxt)+'</b></span>' +
    (item.source_ref ? '<span>来源号：'+esc(item.source_ref)+'</span>' : '') +
    '<span>更新：'+esc(tcn(item.updated_at))+'</span>' +
    '</div>' +
    (item.summary ? '<div class="bcard-body">'+esc(item.summary)+'</div>' : '') +
    (item.progress_note ? '<div class="bcard-progress"><b>最新进度：</b><span>'+esc(item.progress_note)+'</span></div>' : '') +
    stamp + optsHtml + ops +
    '</div>';
}

function renderBoard(){
  const q = (document.getElementById('board-q').value || '').trim().toLowerCase();
  const visible = boardItems.filter(item => {
    if (boardFilter === 'need' && item.status !== 'need_decision') return false;
    if (boardFilter === 'active' && !['todo','in_progress'].includes(item.status)) return false;
    if (boardFilter === 'done' && !['done','deferred','rejected'].includes(item.status)) return false;
    if (boardFilter === 'wish' && item.source !== 'wish') return false;
    if (boardFilter === 'mail_issue' && !['mail','issue'].includes(item.source)) return false;
    if (!q) return true;
    const blob = [item.id, item.title, item.summary, item.progress_note, item.decision_text, item.project, item.owner, item.source, item.source_ref, (SOURCE_META[item.source]||['',''])[1], PROJ_LABEL[item.project]||'', person(item.owner).label].join(' ').toLowerCase();
    return blob.includes(q);
  });
  const need = visible.filter(x=>x.status==='need_decision');
  const active = visible.filter(x=>['todo','in_progress'].includes(x.status));
  const done = visible.filter(x=>['done','deferred','rejected'].includes(x.status));
  const sumEl = document.getElementById('search-summary');
  if (q){
    sumEl.classList.remove('hidden');
    sumEl.textContent = '🔎 搜索「'+q+'」共找到 '+visible.length+' 条：等你拍板 '+need.length+' 条 · 正在做/排期 '+active.length+' 条 · 已搞定/暂缓 '+done.length+' 条';
  } else {
    sumEl.classList.add('hidden');
  }
  document.getElementById('sec-need').classList.toggle('hidden', need.length===0 && boardFilter!=='need');
  document.getElementById('list-need').innerHTML = need.map(boardCardHtml).join('') || '<div class="muted">✨ 暂时没有需要你拍板的事，安心玩吧～</div>';
  document.getElementById('list-active').innerHTML = active.map(boardCardHtml).join('') || '<div class="muted">暂无正在做或排期中的条目</div>';
  document.getElementById('done-cnt').textContent = done.length;
  document.getElementById('list-done').innerHTML = done.map(boardCardHtml).join('') || '<div class="muted">暂无已搞定/暂缓记录</div>';
}

async function decideBoard(id, optKey){
  const noteEl = document.getElementById('note-'+id);
  const note = noteEl ? noteEl.value.trim() : '';
  if (optKey === 'custom' && !note){
    actionFeedback('先在输入框写一句你的决定呀～');
    if (noteEl) noteEl.focus();
    return;
  }
  try {
    const res = await j('POST', '/board/'+id+'/decide', {option_key: optKey, note: note, notify_chat: true});
    await loadBoard(true);
    loadMsgs(false).catch(()=>{});
    const st = res && res.item ? res.item.status : '';
    actionFeedback(st === 'deferred' || st === 'rejected'
      ? '✅ 已记录决定并归档到暂缓/否决'
      : res.notified_seq ? '✅ 已拍板并在群聊提醒负责人' : '✅ 已记录决定');
  } catch(e){ actionFeedback('拍板失败: ' + (e.message || e)); }
}

async function setBoardStatus(id, st){
  try {
    await j('PATCH', '/board/'+id, {status: st});
    await loadBoard(true);
    actionFeedback('已更新状态 ✨');
  } catch(e){ actionFeedback('更新失败: ' + (e.message || e)); }
}

async function deleteBoardItem(id){
  if (!confirm('确定要删掉 #' + id + ' 这条待办吗？')) return;
  try {
    await j('DELETE', '/board/'+id);
    await loadBoard(true);
    actionFeedback('已删除 #' + id);
  } catch(e){ actionFeedback('删除失败: ' + (e.message || e)); }
}

function openAddModal(){
  document.getElementById('add-modal').classList.remove('hidden');
  document.getElementById('new-title').focus();
}
function closeAddModal(){ document.getElementById('add-modal').classList.add('hidden'); }
async function submitNewTodo(){
  const modal = document.getElementById('add-modal');
  if (modal.hidden || modal.classList.contains('hidden') || modal.hasAttribute('aria-busy')) return;
  const field = name => document.getElementById('new-' + name);
  const title = field('title').value.trim();
  if (!title){ actionFeedback('先写一句话标题呀～'); return; }
  const body = {
    title, source: field('source').value, project: field('proj').value,
    owner: field('owner').value, status: field('status').value,
    summary: field('desc').value.trim(), progress_note: '等待跟进'
  };
  const to = body.owner === 'both' ? PAIR : AT_TARGETS.includes(body.owner) ? [body.owner] : [];
  const notify = field('notify').checked && to.length > 0;
  const generation = uiActionGeneration;
  const submit = modal.querySelector('button.primary');
  const cancel = modal.querySelector('button:not(.primary)');
  const controls = modal.querySelectorAll('input,select,textarea,button.primary');
  modal.setAttribute('aria-busy', 'true');
  controls.forEach(el=>el.disabled = true);
  cancel.textContent = '收起';
  submit.textContent = '保存中…';
  try {
    let created;
    try {
      created = await j('POST', '/board', body);
    } catch(e){
      if (generation === uiActionGeneration) actionFeedback('待办保存失败，请先核对待办板再重试。');
      return;
    }
    if (generation !== uiActionGeneration) return;
    const id = created?.item?.id;
    if (!id){ actionFeedback('保存结果未确认，请先核对待办板。'); return; }
    let result = '待办 #' + id + ' 已保存';
    const problems = [];
    if (notify){
      submit.textContent = '提醒中…';
      const prefix = to.map(key=>AT_TOKENS[key]).join(' ');
      const text = prefix + ' 📝 新待办 #' + id + '：' + title + (body.summary ? ('\n' + body.summary) : '');
      try {
        await j('POST', '/rooms/general/messages', {text, to});
        result += '，已在群聊提醒负责人';
        if (generation === uiActionGeneration) loadMsgs(false).catch(()=>{});
      } catch(e){
        problems.push('群提醒未确认，请查看群聊');
      }
    }
    if (generation !== uiActionGeneration) return;
    submit.textContent = '刷新中…';
    try { await loadBoard(true); }
    catch(e){ problems.push('列表刷新失败，稍后再查看'); }
    if (generation !== uiActionGeneration) return;
    if (field('title').value.trim() === title && field('desc').value.trim() === body.summary){
      field('title').value = '';
      field('desc').value = '';
      if (!modal.classList.contains('hidden')){
        closeAddModal();
        sw('board', false);
      }
    }
    if (problems.length) result += '，无需重复提交。' + problems.join('。');
    actionFeedback(result + '。');
  } finally {
    modal.removeAttribute('aria-busy');
    controls.forEach(el=>el.disabled = false);
    cancel.textContent = '取消';
    submit.textContent = '存进待办板';
    if (generation !== uiActionGeneration) closeAddModal();
  }
}

function openNoteModal(id){
  const item = boardItems.find(x=>x.id === id);
  if (!item) return;
  editingNoteId = id;
  document.getElementById('edit-note-label').textContent = '#' + id + ' ' + item.title;
  document.getElementById('edit-note-text').value = item.progress_note || '';
  document.getElementById('note-modal').classList.remove('hidden');
  document.getElementById('edit-note-text').focus();
}
function closeNoteModal(){ editingNoteId = null; document.getElementById('note-modal').classList.add('hidden'); }
async function saveEditNote(){
  if (!editingNoteId) return;
  const txt = document.getElementById('edit-note-text').value.trim();
  try {
    await j('PATCH', '/board/'+editingNoteId, {progress_note: txt});
    closeNoteModal();
    await loadBoard(true);
    actionFeedback('已保存备注 ✨');
  } catch(e){ actionFeedback('保存失败: ' + (e.message || e)); }
}

// Legacy approvals compatibility
function remainMin(s){ const d=parseHubTime(s); if(!d) return ''; const m=Math.round((d-Date.now())/60000); return m<=0 ? '已截止' : ('剩 '+m+' 分钟'); }
function apCard(a){
  const scope = (a.op_scope||[]).length ? esc((a.op_scope||[]).join('、')) : '未注明';
  return '<div class="aprow">' +
    '<span style="flex:1;min-width:180px"><b>'+esc(a.op_summary)+'</b>' +
    '<div class="apscope">申请: '+esc(person(a.from).label)+' · 影响: '+scope+'</div>' +
    '<div class="apdeadline">⏰ 截止 '+esc(tcn(a.expires_at))+' · '+esc(remainMin(a.expires_at))+'</div></span>' +
    '<button type="button" class="icon-btn sm ok" data-eid="'+esc(a.event_id)+'" data-tid="'+esc(a.task_id)+'" data-d="approve">批准一次</button>' +
    '<button type="button" class="icon-btn sm no" data-eid="'+esc(a.event_id)+'" data-tid="'+esc(a.task_id)+'" data-d="reject">拒绝</button></div>';
}
async function loadAps(){
  try { const d = await j('GET','/ui/approvals'); apList = d.approvals || []; } catch(e){ apList = []; }
  const pb = document.getElementById('pendbar');
  const legSec = document.getElementById('sec-legacy-ap');
  const legList = document.getElementById('legacy-ap-list');
  if (!apList.length){
    pb.classList.add('hidden'); pb.innerHTML='';
    legSec.classList.add('hidden'); legList.innerHTML='';
  } else {
    pb.classList.remove('hidden');
    pb.innerHTML = '<div class="ptitle">⚠️ 有 '+apList.length+' 项系统审批待处理</div>' + apList.map(apCard).join('');
    legSec.classList.remove('hidden');
    legList.innerHTML = apList.map(apCard).join('');
  }
  updateBoardBadges();
}

function updateChatDot(){
  const lit = latestFrom && latestFrom !== 'human';
  document.getElementById('chatdot').classList.toggle('hidden', !lit);
}
function sw(t, refreshBoard=true){
  pane = t;
  document.getElementById('pane-chat').classList.toggle('hidden', t!=='chat');
  document.getElementById('pane-board').classList.toggle('hidden', t!=='board');
  document.getElementById('tab-chat').classList.toggle('on', t==='chat');
  document.getElementById('tab-board').classList.toggle('on', t==='board');
  document.getElementById('main').classList.toggle('board-mode', t==='board');
  document.getElementById('roster-bar').classList.toggle('hidden', t==='board');
  if (t==='board' && refreshBoard) loadBoard(false).catch(()=>{});
}
document.getElementById('tab-chat').onclick = ()=>sw('chat');
document.getElementById('tab-board').onclick = ()=>sw('board');

document.addEventListener('click', function(ev){
  if (!ev.target || !ev.target.closest) return;
  if (!ev.target.closest('.more-wrap')) closeMoreMenu();
  const vp = ev.target.closest('button[data-vplay]');
  if (vp){ toggleVoicePlay(vp, vp.dataset.vplay); return; }
  const jmp = ev.target.closest('button[data-jump]');
  if (jmp){ jumpToMessage(Number(jmp.dataset.jump)); return; }
  const att = ev.target.closest('a[data-att]');
  if (att){
    ev.preventDefault();
    const id = att.getAttribute('data-att');
    const kind = att.getAttribute('data-kind') || 'file';
    const name = att.getAttribute('data-name') || '';
    const sz = att.getAttribute('data-size') || '';
    if (kind === 'image'){ openImageLightbox(id, name, sz); return; }
    attOpen(id, name, att.getAttribute('data-ctype') || '', sz, kind);
    return;
  }
  if (ev.target.closest('#imgview-close') || ev.target.id === 'imgview-stage'){
    document.getElementById('imgview').style.display='none';
    document.getElementById('imgview-img').src=''; window._imgdl = null; return;
  }
  if (ev.target.closest('#imgview-dl')){ if (window._imgdl) attDownload(window._imgdl.id, window._imgdl.name); return; }
  if (ev.target.closest('#attview-close') || ev.target.id === 'attview'){
    attachmentPreviewGeneration++;
    document.getElementById('attview').style.display='none';
    document.getElementById('attview-rich').innerHTML=''; window._attdl=null; return;
  }
  if (ev.target.closest('#attview-dl')){ if (window._attdl) attDownload(window._attdl.id, window._attdl.name); return; }
  if (ev.target.closest('#attview-copy')){ if (window._attdl) copyPlainText(window._attdl.text, document.getElementById('attview-copy')); return; }
  if (ev.target.closest('#copyview-close') || ev.target.id === 'copyview'){
    document.getElementById('copyview').style.display='none'; document.getElementById('copyview-text').value=''; return;
  }
  const dec = ev.target.closest('button[data-bdecide]');
  if (dec){ decideBoard(Number(dec.dataset.bdecide), dec.dataset.opt); return; }
  const st = ev.target.closest('button[data-bstatus]');
  if (st){ setBoardStatus(Number(st.dataset.bstatus), st.dataset.st); return; }
  const nt = ev.target.closest('button[data-bnote]');
  if (nt){ openNoteModal(Number(nt.dataset.bnote)); return; }
  const dl = ev.target.closest('button[data-bdel]');
  if (dl){ deleteBoardItem(Number(dl.dataset.bdel)); return; }
  const ap = ev.target.closest('button[data-eid]');
  if (ap){
    j('POST','/approval',{task_id:ap.dataset.tid, event_id:ap.dataset.eid, decision:ap.dataset.d})
      .then(()=>{ loadAps(); }).catch(()=>{ loadAps(); });
    return;
  }
});

document.getElementById('roomsel').onchange = ()=>{
  closeSendPreview(true);
  room = document.getElementById('roomsel').value;
  viewSeg = null; searchMode = null; clearReply();
  loadFolds(); loadMsgs(true);
};
document.getElementById('msgs').addEventListener('scroll', e=>{
  if (e.currentTarget.scrollTop < 24 && hasOlder && !loading && !viewSeg){
    loadOlder().catch(()=>{});
  }
});
document.getElementById('inbox').addEventListener('keydown', e=>{
  if (e.key==='Enter' && !e.shiftKey && !e.isComposing){ e.preventDefault(); sendMsg(); }
});
const inboxEl = document.getElementById('inbox');
function fitInbox(){
  const card = document.getElementById('msgs').parentElement;
  const maxH = Math.max(120, card.clientHeight * 0.45);
  inboxEl.style.height = 'auto';
  inboxEl.style.height = Math.min(Math.max(42, inboxEl.scrollHeight), maxH) + 'px';
}
inboxEl.addEventListener('input', fitInbox);
inboxEl.addEventListener('input', e=>{ if (!e.isComposing) syncInlineAt(); });
inboxEl.addEventListener('compositionend', syncInlineAt);
window.addEventListener('resize', fitInbox);

const desktopView = (()=>{
  const el = name=>document.getElementById('desk-'+name);
  const dialog=el('view'), stage=el('stage'), screen=el('screen'), status=el('status');
  const ctx=screen.getContext('2d'), fingers=new Map();
  let current=null, zoom=1, x=0, y=0, tap=null, lastTap=null, rotated=false;
  const clamp=(value,limit)=>Math.min(limit,Math.max(-limit,value));

  // Scale around the viewport centre. Only the local canvas receives gestures.
  function paint(){
    if (screen.hidden) return;
    const w=stage.clientWidth, h=stage.clientHeight;
    const scale=zoom*Math.min(w/screen.width,h/screen.height);
    const dx=(screen.width*scale-w)/2, dy=(screen.height*scale-h)/2;
    x=clamp(x,Math.max(0,dx)); y=clamp(y,Math.max(0,dy));
    screen.style.transform='translate3d('+(x-dx)+'px,'+(y-dy)+'px,0) scale('+scale+')';
    stage.style.cursor=zoom>1?'grab':'zoom-in';
    el('scale').textContent=Math.round(100*zoom)+'%';
    el('less').disabled=zoom<=1; el('more').disabled=zoom>=10;
    el('reset').disabled=zoom<=1;
  }
  function reset(){zoom=1; x=y=0; paint();}
  function change(target,fromX=0,fromY=0,toX=fromX,toY=fromY){
    if(screen.hidden) return;
    const next=Math.max(1,Math.min(10,target));
    x=toX+(x-fromX)*next/zoom; y=toY+(y-fromY)*next/zoom;
    zoom=next; paint();
  }
  function point(e){
    const r=stage.getBoundingClientRect();
    const vx=e.clientX-r.left-r.width/2, vy=e.clientY-r.top-r.height/2;
    return rotated ? {x:vy, y:-vx} : {x:vx, y:vy};
  }
  function setRotated(next){
    rotated=!!next;
    dialog.classList.toggle('desk-rot', rotated);
    const btn=el('rotate');
    if(btn){
      btn.setAttribute('aria-pressed', rotated ? 'true' : 'false');
      btn.textContent=rotated ? '⇄ 竖屏' : '⇄ 横屏';
    }
    fingers.clear(); tap=lastTap=null;
    requestAnimationFrame(()=>{ reset(); });
  }
  function gesture(){
    const [a,b]=fingers.values();
    if(!b) return {x:a.x,y:a.y,d:1};
    return {x:(a.x+b.x)/2,y:(a.y+b.y)/2,d:Math.max(1,Math.hypot(a.x-b.x,a.y-b.y))};
  }
  function toggleAt(p){if(zoom>1) reset(); else change(2.5,p.x,p.y);}
  stage.addEventListener('pointerdown',e=>{
    if(screen.hidden || e.button!==0 || fingers.size>=2) return;
    const p=point(e);
    fingers.set(e.pointerId,p);
    if(fingers.size>1){tap=lastTap=null;}
    else if(e.pointerType!=='mouse') tap={...p,time:e.timeStamp};
    stage.setPointerCapture(e.pointerId);
  });
  stage.addEventListener('pointermove',e=>{
    if(!fingers.has(e.pointerId)) return;
    const prev=gesture(), p=point(e);
    if(tap && Math.hypot(tap.x-p.x,tap.y-p.y)>8) tap=lastTap=null;
    fingers.set(e.pointerId,p);
    const next=gesture();
    change(zoom*next.d/prev.d,prev.x,prev.y,next.x,next.y);
  });
  function release(e){
    if(!fingers.delete(e.pointerId)) return;
    if(e.type==='pointerup' && tap && e.timeStamp-tap.time<320){
      if(lastTap && tap.time-lastTap.time<360 && Math.hypot(tap.x-lastTap.x,tap.y-lastTap.y)<32){
        toggleAt(tap); lastTap=null;
      } else lastTap=tap;
    }
    tap=null;
  }
  for(const name of ['pointerup','pointercancel','lostpointercapture']) stage.addEventListener(name,release);
  stage.addEventListener('dblclick',e=>{
    if(!screen.hidden && (!e.sourceCapabilities || !e.sourceCapabilities.firesTouchEvents)) toggleAt(point(e));
  });
  stage.addEventListener('wheel',e=>{
    if(screen.hidden) return;
    e.preventDefault();
    const p=point(e); change(zoom*(e.deltaY<0?1.25:.8),p.x,p.y);
  },{passive:false});
  el('less').onclick=()=>change(zoom/1.5);
  el('more').onclick=()=>change(zoom*1.5);
  el('reset').onclick=reset;
  if(el('rotate')) el('rotate').onclick=()=>setRotated(!rotated);
  window.addEventListener('resize',paint);
  if(window.ResizeObserver) new ResizeObserver(paint).observe(stage);

  function clearScreen(){
    fingers.clear(); tap=lastTap=null;
    screen.hidden=true; screen.width=screen.height=0;
    screen.style.transform=''; stage.style.cursor='';
    reset();
    el('scale').textContent='—';
    for(const id of ['less','more','reset']) el(id).disabled=true;
  }
  function note(label,message,retry=false){
    status.classList.remove('live'); status.textContent=label;
    el('text').textContent=message;
    el('retry').hidden=!retry; el('note').hidden=false;
  }
  function dropImage(s){
    if(s.url){ URL.revokeObjectURL(s.url); s.url=null; }
    if(s.image){ s.image.removeAttribute('src'); s.image=null; }
  }
  function stop(){
    clearScreen();
    const s=current;
    if(!s) return;
    current=null;
    for(const key of ['next','request','limit','startup']) clearTimeout(s[key]);
    s.abort.abort(); dropImage(s);
    fetch('/ui/desktop/stop',{...s.options,keepalive:true}).catch(()=>{});
  }
  function close(){
    stop();
    if(rotated) setRotated(false);
    if(dialog.open) dialog.close();
    document.documentElement.classList.remove('desk-active');
    note('','');
  }
  function fail(s,message){
    if(current!==s) return;
    stop();
    note('已停止',message,true);
  }
  async function frame(s,first=false){
    if(current!==s) return;
    if(document.hidden || !dialog.open) return close();
    const headers={...s.options.headers};
    if(first) headers['X-Desktop-Start']='1';
    const started=performance.now();
    s.request=setTimeout(()=>fail(s,'等待画面超时，请重新查看。'),12000);
    try{
      const r=await fetch('/ui/desktop/frame',{...s.options,headers,signal:s.abort.signal});
      if(current!==s) return;
      if(r.status===202){
        await r.text();
        if(current!==s) return;
        if(!screen.hidden){
          clearScreen();
          s.startup=setTimeout(()=>fail(s,'电脑暂时未传回画面。'),30000);
        }
        note('启动中','正在准备电脑画面…');
        s.next=setTimeout(()=>frame(s),900);
        return;
      }
      if(r.status!==200){
        const data=await r.json().catch(()=>null);
        fail(s,data && typeof data.message==='string' && data.message || '无法查看电脑（'+r.status+'）。');
        return;
      }
      if((r.headers.get('content-type')||'').split(';')[0].trim().toLowerCase()!=='image/jpeg'){
        return fail(s,'画面格式异常，请重新查看。');
      }
      const blob=await r.blob();
      if(current!==s) return;
      s.url=URL.createObjectURL(blob);
      const image=s.image=new Image();
      image.src=s.url;
      await image.decode();
      if(current!==s) return;
      if(document.hidden || !dialog.open) return close();
      clearTimeout(s.startup);
      if(screen.width!==image.naturalWidth || screen.height!==image.naturalHeight){
        screen.width=image.naturalWidth; screen.height=image.naturalHeight;
        reset();
      }
      ctx.drawImage(image,0,0);
      screen.hidden=false; el('note').hidden=true;
      status.textContent='查看中'; status.classList.add('live');
      paint();
      s.next=setTimeout(()=>frame(s),Math.max(100,1000-(performance.now()-started)));
    } catch(e){
      fail(s,'连接中断或画面加载失败，请重新查看。');
    } finally {
      clearTimeout(s.request);
      dropImage(s);
    }
  }
  function open(){
    if(current || document.hidden || document.getElementById('main').classList.contains('hidden')) return;
    clearScreen();
    if(!dialog.open) dialog.showModal();
    document.documentElement.classList.add('desk-active');
    note('连接中','正在连接电脑…');
    const view=Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join('');
    const s=current={
      abort:new AbortController(),
      options:{method:'POST',credentials:'same-origin',cache:'no-store',redirect:'error',
               headers:{...H,'X-Desktop-View':view}}
    };
    s.limit=setTimeout(()=>fail(s,'本次查看已满 5 分钟。'),300000);
    s.startup=setTimeout(()=>fail(s,'电脑暂时未传回画面。'),30000);
    frame(s,true);
  }
  el('open').onclick=el('retry').onclick=open;
  el('close').onclick=close;
  dialog.addEventListener('cancel',e=>{ e.preventDefault(); close(); });
  dialog.addEventListener('close',()=>{ if(!dialog.open) close(); });
  document.addEventListener('visibilitychange',()=>{ if(document.hidden) close(); });
  document.addEventListener('freeze',close);
  window.addEventListener('pagehide',close);
  return {close};
})();

boot();
</script>
</body>
</html>"""


UI_HTML = _UI_HTML_TEMPLATE.replace(
    "__TECH_HUB_CONFIG__",
    json.dumps(build_ui_config(), ensure_ascii=False).replace("<", "\\u003c"),
)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="warning", access_log=False)
