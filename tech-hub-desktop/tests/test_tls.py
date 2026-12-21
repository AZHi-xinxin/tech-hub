"""合成证书与本地 socketpair，不打开网络监听。"""
import socket
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_relay import IMAGE, build

HOST = "100.64.0.20"


class RelayTLSTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.config = Path(cls.work.name)
        for role, purpose in (("client", "clientAuth"), ("server", "serverAuth"),
                              ("other", "clientAuth")):
            subprocess.run(["openssl","req","-x509","-newkey","ec","-pkeyopt","ec_paramgen_curve:prime256v1",
                            "-nodes","-days","1","-subj",f"/CN=test-{role}",
                            "-addext",f"subjectAltName=IP:{HOST}","-addext","extendedKeyUsage="+purpose,
                            "-keyout",role+".key","-out",role+".crt"], cwd=cls.config,
                           stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,check=True)

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def setUp(self):
        _, self.relay, self.db = build(self)
        self.relay.config=self.config
        (self.config/"host").write_text(HOST+"\n")
        self.view={"id":"8"*32}
        self.relay.active=self.view
        self.request=None
        self.certs=None
        self.error=None

    def _roundtrip(self, data, action="frame", start=False, trust="client", peer=HOST):
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.verify_mode=ssl.CERT_REQUIRED
        context.load_verify_locations(cafile=str(self.config/(trust+".crt")))
        context.load_cert_chain(self.config/"server.crt", self.config/"server.key")
        a,b=socket.socketpair()
        a.settimeout(3)
        b.settimeout(3)
        def service():
            try:
                with context.wrap_socket(b,server_side=True) as s:
                    self.certs=s.getpeercert()
                    h=b""
                    while b"\r\n\r\n" not in h:
                        piece=s.recv(4096)
                        if not piece:return
                        h+=piece
                    self.request=h
                    s.sendall(data)
                    try:s.unwrap().close()
                    except OSError:pass
            except OSError as e:self.error=type(e).__name__
        t=threading.Thread(target=service)
        # AF_UNIX socketpair 没有 TCP_NODELAY，保留原生 TLS 握手和读写。
        raw_setopt=socket.socket.setsockopt
        def setopt(sock,level,name,value):
            if sock is a and level==socket.IPPROTO_TCP and name==socket.TCP_NODELAY:
                return
            return raw_setopt(sock,level,name,value)
        with a,b,patch("socket.create_connection",return_value=a) as dial,patch.object(socket.socket,"setsockopt",setopt):
            t.start()
            result=self.relay._send(action,self.view,start)
            t.join(4)
        self.assertFalse(t.is_alive())
        dial.assert_called_once_with((peer,17443),6,None)
        return result

    def _jpeg(self, data, mime="image/jpeg", length=None, extra=b""):
        size = str(len(data) if length is None else length)
        return (b"HTTP/1.1 200 OK\r\nContent-Type: "+mime.encode()+b"\r\nContent-Length: "
                +size.encode()+b"\r\n"+extra+b"\r\n"+data)

    def test_handshake_and_headers(self):
        self.assertEqual(self._roundtrip(self._jpeg(IMAGE),start=True),(200,IMAGE))
        self.assertIn(("commonName","test-client"),self.certs["subject"][0])
        lines=self.request.split(b"\r\n")
        self.assertEqual(lines[0],b"POST /frame HTTP/1.1")
        self.assertIn(b"X-Desktop-Start: 1",lines)
        self.assertIn(b"X-Desktop-View: "+self.view["id"].encode(),lines)
        self.assertTrue(self.request.endswith(b"\r\n\r\n"))
        self.assertIn(b"Content-Length: 0",lines)
        self.assertNotIn(b"Cookie",self.request)
        self.assertNotIn(b"Authorization",self.request)
        self.assertEqual(self._roundtrip(b"HTTP/1.1 204 No Content\r\n\r\n",action="stop"),(204,None))
        self.assertTrue(self.request.startswith(b"POST /stop HTTP/1.1\r\n"))
        self.assertNotIn(b"X-Desktop-Start",self.request)

    def test_reject_non_tailnet(self):
        for host in ("localhost","127.0.0.1","192.0.2.3","192.0.2.2",HOST+"\n100.64.0.22",
                     "100.63.255.255","100.128.0.0","http://"+HOST,HOST+":443","::1"):
            (self.config/"host").write_text(host)
            with patch("socket.create_connection",side_effect=AssertionError) as dial:
                self.assertEqual(self.relay._send("frame",self.view),(503,None))
            dial.assert_not_called()

    def test_san_mismatch(self):
        wrong = "100.64.0.21"
        (self.config/"host").write_text(wrong)
        self.assertEqual(self._roundtrip(self._jpeg(IMAGE),peer=wrong),(503,None))
        self.assertIsNone(self.request)

    def test_client_mismatch(self):
        self.assertEqual(self._roundtrip(self._jpeg(IMAGE),trust="other"),(503,None))
        self.assertIsNone(self.request)

    def test_status_passthrough_and_sanitization(self):
        for code in (202,401,403,409,410,423,429,502,503,204,301,308,400,404,500):
            with self.subTest(status=code):
                r=self._roundtrip(f"HTTP/1.1 {code} upstream\r\nLocation: https://invalid.example/\r\nContent-Length: 4\r\n\r\ntext".encode())
                self.assertEqual(r,(code if code in self.relay.messages else 502,None))

    def test_reject_framing(self):
        for frame in (self._jpeg(IMAGE,"image/png"),self._jpeg(b"broken"),
                      self._jpeg(IMAGE,length=len(IMAGE)+1),self._jpeg(IMAGE,length="invalid"),
                      self._jpeg(IMAGE,length=self.relay.limit+1),
                      self._jpeg(IMAGE,extra=b"Content-Encoding: gzip\r\n")):
            self.assertEqual(self._roundtrip(frame),(502,None))

    def test_image_limit(self):
        self.assertEqual(self.relay.limit,6291456)
        exact=IMAGE[:-2]+b'0'*(self.relay.limit-len(IMAGE))+IMAGE[-2:]
        self.assertEqual(self._roundtrip(self._jpeg(exact)),(200,exact))
        self.assertEqual(self._roundtrip(b"HTTP/1.1 200 OK\r\nContent-Type: image/jpeg\r\n\r\n"+exact+b"x"),(502,None))


if __name__=="__main__":
    unittest.main()
