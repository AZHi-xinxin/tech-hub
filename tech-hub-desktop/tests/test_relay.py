"""Desktop API in a private temporary application with a synthetic database."""
import asyncio
import importlib.util
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

SOURCE = Path(__file__).resolve().parents[2] / "hub.py"
HUB_IP = "100.64.0.10"
IP = "100.64.0.11"
ORIGIN = "http://" + HUB_IP + ":8791"
USER = "a" * 64
OTHER = "b" * 64
EXPIRED = "d" * 64
TOKEN = "0" * 32
IMAGE = b"\xff\xd8\xff\xe0synthetic\xff\xd9"
H = {"Origin": ORIGIN, "X-Requested-With":"XMLHttpRequest", "X-Desktop-View":TOKEN,
     "Cookie":"techhub_session="+USER, "Sec-Fetch-Site":"same-origin"}


def build(case, address=HUB_IP, port=8791):
    sandbox = tempfile.TemporaryDirectory()
    case.addCleanup(sandbox.cleanup)
    tmp = Path(sandbox.name)
    env = {"HOME": str(tmp), "TECH_HUB_DB": str(tmp / "test.db"),
           "TECH_HUB_ATTACH_DIR": str(tmp / "files"), "TECH_HUB_PORT": str(port),
           "HUMAN_TOKEN": "synthetic-human", "CODEX_TOKEN": "synthetic-codex",
           "CLAUDE_TOKEN": "synthetic-claude", "DSH_TOKEN": "synthetic-dsh"}
    if address is not None:
        env["TECH_HUB_DESKTOP_HUB_IP"] = address
    spec = importlib.util.spec_from_file_location("test_desktop_app", SOURCE)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, env, clear=True):
        spec.loader.exec_module(mod)
        mod.init_db()
    case.addCleanup(mod._desktop_relay.pool.shutdown)
    db = mod.conn()
    case.addCleanup(db.close)
    db.executemany("INSERT INTO sessions(token, identity, created_at, expires_at) VALUES(?,?,?,?)", [
        (USER, "human", "2000", "2099"), (OTHER, "human", "2000", "2099"),
        ("c"*64, "codex", "2000", "2099"), (EXPIRED, "human", "1999", "2000")])
    db.commit()
    return mod.app, mod._desktop_relay, db


class ConfigTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled(self):
        for address in (None, "127.0.0.1", "bad-ip"):
            app, relay, _ = build(self, address=address)
            transport = httpx.ASGITransport(app=app, client=(IP, 12345))
            async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as c:
                with patch.object(relay, "_send") as send:
                    response = await c.post("/ui/desktop/frame", headers={**H, "X-Desktop-Start": "1"})
                    self.assertIn(response.status_code, {403, 404})
                    send.assert_not_called()

    async def test_configured_port(self):
        app, relay, _ = build(self, port=12345)
        transport = httpx.ASGITransport(app=app, client=(IP, 12345))
        origin = "http://" + HUB_IP + ":12345"
        async with httpx.AsyncClient(transport=transport, base_url=origin) as c:
            response = await c.post("/ui/desktop/frame", headers={**H, "Origin": origin})
            self.assertEqual(response.status_code, 410)
class RelayTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app, self.relay, self.db = build(self)
        self.calls = []
        self.reply = (200, IMAGE)
        self.block = threading.Event()
        self.block.set()
        self.ready = threading.Event()
        self.stopped = threading.Event()
        def send(action,view,start=False):
            self.calls.append((action,view['id'],start))
            if action == "stop":
                self.stopped.set()
                return (204, None)
            self.ready.set()
            if not self.block.wait(3):
                raise TimeoutError
            return self.reply
        self.relay._send = send

    async def asyncTearDown(self):
        self.block.set()
        self.relay._close(self.relay.active)

    async def req(self, code=200, start=False, stop=False, method="POST", headers=None,
                  base=ORIGIN, client=IP, body=b"", path=None, extra=()):
        h=dict(H)
        if start:
            h["X-Desktop-Start"]="1"
        for k,v in (headers or {}).items():
            if v is None: h.pop(k)
            else: h[k]=v
        transport=httpx.ASGITransport(app=self.app,client=(client,42143))
        async with httpx.AsyncClient(transport=transport,base_url=base) as c:
            r=await c.request(method,path or ("/ui/desktop/stop" if stop else "/ui/desktop/frame"),
                              content=body, headers=list(h.items())+list(extra))
        self.assertEqual(r.status_code,code, f"{r.status_code!r} {r.content!r}")
        if path!="/ui/logout":
            self.assertEqual(r.headers["cache-control"],"no-store")
            self.assertEqual(r.headers["x-content-type-options"],"nosniff")
            self.assertEqual(r.headers["cross-origin-resource-policy"],"same-origin")
            if code==200:
                self.assertEqual(r.headers["content-type"],"image/jpeg")
                self.assertEqual(r.content,IMAGE)
            elif code==204:
                self.assertEqual(r.content,b"")
            else:
                self.assertEqual(set(r.json()), {"message"})
                self.assertRegex(r.json()["message"],"[\u4e00-\u9fa5]")
        return r

    async def test_roundtrip(self):
        self.reply=(202,None)
        await self.req(202,start=True)
        self.reply=(200,IMAGE)
        await self.req()
        await self.req(204,stop=True)
        await self.req(204,stop=True)
        await self.req(410)
        await self.req(410,start=True)
        self.assertRegex(self.calls[0][1],"^[0-9a-f]{32}$")
        self.assertNotEqual(self.calls[0][1],TOKEN)
        self.assertEqual(len(set(i for _,i,_ in self.calls)),1)
        self.assertEqual([x[::2] for x in self.calls],[("frame",True),("frame",False),("stop",False)])

    async def test_gate(self):
        for kwargs in (
            dict(method="GET"),dict(method="PUT"),dict(method="OPTIONS"),dict(body=b"x"),
            dict(path="/ui/desktop/frame?a=b"),dict(client="127.0.0.1"),dict(client="192.0.2.2"),
            dict(path="/ui/desktop/frame/"),dict(path="/ui/desktop/stop/"),
            dict(base="http://100.64.0.10:9080",headers={"Host":"100.64.0.10:8791"}),
            dict(client="100.128.1.1"),dict(client="100.63.0.1"),dict(client="::1"),dict(client="test"),
            dict(base="http://127.0.0.1:8791",headers={"Host":"100.64.0.10:8791"}),
            dict(extra=[("Origin",ORIGIN)]),dict(extra=[("Host","100.64.0.10:8791")]*2),
            dict(extra=[("X-Desktop-Start","1")]),dict(extra=[("Cookie","techhub_session="+USER)]),
            dict(extra=[("X-Desktop-View",TOKEN)]),dict(extra=[("Sec-Fetch-Site","same-origin")]),
            dict(extra=[("X-Requested-With","XMLHttpRequest")])):
            with self.subTest(kwargs=kwargs):
                await self.req(403, start=True, **kwargs)
        for k,v in (("Authorization","Bearer mock"),("Authorization",""),("Origin","http://100.64.0.10"),
                    ("Origin",None),("Origin","null"),("Origin","https://100.64.0.10:8791"),
                    ("Host","100.64.0.10:8080"),("X-Requested-With",None),
                    ("X-Desktop-View","A"*32),("X-Desktop-View","a"*33),("X-Desktop-View",None),
                    ("X-Desktop-Start","0"),("X-Desktop-Start",""),("Cookie","techhub_session="+"c"*64),
                    ("Sec-Fetch-Site","cross-site"),("Sec-Fetch-Site","same-site"),
                    ("X-Forwarded-For",IP),("Forwarded","for="+IP),("X-Real-IP",IP),("Via","server"),
                    ("X-Forwarded-Proto","https"),("X-Original-URI","anything")):
            with self.subTest(header=k,value=v):
                await self.req(403,start=True,headers={k:v})
        for cookie in (None,"techhub_session=bad","techhub_session="+EXPIRED,
                       "techhub_session="+USER+"; techhub_session="+USER):
            await self.req(401,start=True,headers={"Cookie":cookie})
        self.assertFalse(self.calls)

    async def test_proxy_rewrite(self):
        from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware
        self.app=ProxyHeadersMiddleware(self.app, trusted_hosts="*")
        await self.req(403,start=True,client="127.0.0.1",headers={"X-Forwarded-For":IP})
        await self.req(403,start=True,client="192.0.2.42",
                       headers={"X-Forwarded-For":IP,"X-Forwarded-Proto":"https",
                                "Origin":"https://100.64.0.10:8791"})
        self.assertFalse(self.calls)

    async def test_https(self):
        for i, host in enumerate(("https://100.64.0.10:8791", "https://100.64.0.10")):
            h={"Origin":host, "X-Desktop-View":str(i)*32}
            await self.req(200,start=True,base=host,headers=h)
            await self.req(204,stop=True,base=host,headers=h)

    async def test_binding_and_duplicate(self):
        await self.req(410)
        await self.req(200,start=True)
        await self.req(410,start=True)
        await self.req(410,client="100.64.0.12")
        await self.req(410,headers={"Cookie":"techhub_session="+OTHER})
        await self.req(204,stop=True,client="100.64.0.12")
        await self.req(200)
        await self.req(409,start=True,headers={"X-Desktop-View":"e"*32})
        await self.req(204,stop=True)
        await self.req(410,start=True,headers={"X-Desktop-View":"e"*32})
        await self.req(200,start=True,headers={"X-Desktop-View":"f"*32})
        self.assertNotEqual(self.calls[0][1],self.calls[-1][1])

    async def test_stop_before_start(self):
        await self.req(204,stop=True)
        await self.req(410,start=True)
        self.assertFalse(self.calls)

    async def test_idle(self):
        self.relay.idle=.15
        await self.req(200,start=True)
        await asyncio.sleep(.25)
        self.assertIsNone(self.relay.active)
        self.assertTrue(self.stopped.is_set())
        await self.req(410)
        await self.req(410,start=True)

    async def test_hard_timeout(self):
        self.assertEqual((self.relay.idle,self.relay.lifetime),(12,300))
        self.relay.lifetime=.45
        await self.req(200,start=True)
        for i in range(3):
            await asyncio.sleep(.09)
            await self.req(200)
        await asyncio.sleep(.22)
        await self.req(410)
        self.assertTrue(self.stopped.is_set())

    async def _blocking(self):
        self.block.clear()
        task=asyncio.create_task(self.req(410,start=True))
        self.assertTrue(await asyncio.to_thread(self.ready.wait,1))
        return task

    async def test_stop_during_frame(self):
        task=await self._blocking()
        await self.req(429)
        await self.req(204,stop=True)
        self.assertTrue(self.stopped.is_set())
        self.block.set()
        await task
        await self.req(410,start=True)

    async def test_logout(self):
        await self.req(200,start=True)
        await self.req(303,path="/ui/logout")
        self.assertTrue(await asyncio.to_thread(self.stopped.wait,1))
        await self.req(401)

    async def test_cookie_expired_during_frame(self):
        self.block.clear()
        task=asyncio.create_task(self.req(401,start=True))
        self.assertTrue(await asyncio.to_thread(self.ready.wait,1))
        self.db.execute("UPDATE sessions SET expires_at='2000'")
        self.db.commit()
        self.block.set()
        await task
        self.assertIsNone(self.relay.active)

    async def test_cancel_during_frame(self):
        task=await self._blocking()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await asyncio.to_thread(self.stopped.wait,1))
        self.assertIsNone(self.relay.active)

    async def test_disconnect_during_frame(self):
        queue=asyncio.Queue()
        queue.put_nowait({"type":"http.request", "body":b"", "more_body":False})
        queue.put_nowait({"type":"http.disconnect"})
        self.block.clear()
        sent=[]
        async def send(msg):sent.append(msg)
        h=dict(H,Host="100.64.0.10:8791")
        h["X-Desktop-Start"]="1"
        scope={"type":"http","scheme":"http","path":"/ui/desktop/frame",
               "server":("100.64.0.10",8791),"method":"POST","client":(IP,1234),
               "headers":[(k.lower().encode(),v.encode()) for k,v in h.items()]}
        await self.relay(scope,queue.get,send)
        self.assertEqual(sent[0]["status"],410)
        self.assertIsNone(self.relay.active)

    async def test_local_timeout(self):
        self.relay.timeout=.08
        self.block.clear()
        await self.req(503,start=True)
        self.assertTrue(await asyncio.to_thread(self.stopped.wait,1))
        self.assertIsNone(self.relay.active)

    async def test_upstream(self):
        for n,code in enumerate((401,403,409,410,423,502,503,429)):
            self.reply=(code,None)
            await self.req(code,start=True,headers={"X-Desktop-View":str(n)*32})
            if code!=429:self.assertIsNone(self.relay.active)


if __name__=="__main__":
    unittest.main()
