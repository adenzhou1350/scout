from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from scout_comparison_transport import ComparisonNetworkGuard


class NetworkGuardTests(unittest.TestCase):
    def guard(self):
        guard = ComparisonNetworkGuard()
        guard.allow_loopback(("127.0.0.1", 49001))
        return guard

    def test_http_client_host_representations(self):
        guard = self.guard()
        for host in ("127.0.0.1", b"127.0.0.1"):
            guard("socket.getaddrinfo", (host, 49001, 0, 0, 0))
            guard("socket.connect", (None, (host, 49001)))
        self.assertEqual(guard.stats, {"connections": 2, "denied": 0})

    def test_normalization(self):
        self.assertEqual(ComparisonNetworkGuard.host(b"Example.COM."), "example.com")
        self.assertEqual(ComparisonNetworkGuard.host("::0001"), "::1")
        self.assertEqual(ComparisonNetworkGuard.host("münich.example"), "xn--mnich-kva.example")

    def test_invalid_or_unconfigured_dns(self):
        for host in (b"\xff", "", None, "not-permitted.example", "127.0.0.1\0"):
            with self.subTest(host=host):
                guard = self.guard()
                with self.assertRaises(RuntimeError):
                    guard("socket.getaddrinfo", (host, 49001))
                self.assertEqual(guard.stats["denied"], 1)

    def test_no_wildcard_port(self):
        guard = self.guard()
        with self.assertRaises(RuntimeError):
            guard("socket.connect", (None, ("127.0.0.1", 49002)))
        self.assertEqual(guard.stats["connections"], 0)

    def test_loopback_registration_is_explicit(self):
        for address in (("192.0.2.1", 80), ("localhost", 80), ("127.0.0.1", 0),
                        ("127.0.0.1", True)):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.guard().allow_loopback(address)

    def test_closed_listener_is_revoked_without_removing_other_ports(self):
        guard = self.guard()
        guard.allow_loopback(("127.0.0.1", 49002))
        guard.discard_loopback((b"127.0.0.1", 49001))
        guard.discard_loopback(("127.0.0.1", 49001))
        with self.assertRaises(RuntimeError):
            guard("socket.connect", (None, ("127.0.0.1", 49001)))
        guard("socket.connect", (None, (b"127.0.0.1", 49002)))
        self.assertEqual(guard.stats["connections"], 1)
        self.assertEqual(guard.stats["denied"], 1)

    def test_revoke_does_not_accept_nonloopback_or_wildcard_ports(self):
        for address in (("192.0.2.1", 80), ("localhost", 80), ("127.0.0.1", 0),
                        ("127.0.0.1", True)):
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.guard().discard_loopback(address)

    def test_unrelated_audit_events_do_not_change_counters(self):
        guard = self.guard()
        guard("open", ("private-config", "r", 0))
        self.assertEqual(guard.stats, {"connections": 0, "denied": 0})

    @unittest.skipUnless(importlib.util.find_spec("httpx"), "optional real HTTP dependency unavailable")
    def test_actual_httpx_and_urllib_in_disposable_audit_process(self):
        observed = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                observed.append(self.path)
                body = b'{"fixture":true}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        code = r'''
import asyncio,json,socket,sys,urllib.request
sys.path.insert(0,sys.argv[1])
from scout_comparison_transport import ComparisonNetworkGuard
import httpx
port=int(sys.argv[2]);mode=sys.argv[3]
url='http://localhost:'+str(port)
# Windows uses a TCP self-pipe during loop creation. Prepare controller IPC
# before the hook; do not permit arbitrary loopback ports to hide that issue.
loop=asyncio.new_event_loop()
async def async_call(path):
 async with httpx.AsyncClient(trust_env=False,timeout=3) as client:
  return (await client.get(url+path)).json()
if mode=='legacy':
 stats={'denied':0,'connections':0}
 allowed={(item[4][0],port) for item in socket.getaddrinfo('localhost',port,type=socket.SOCK_STREAM)}
 def legacy(event,args):
  if event=='socket.getaddrinfo' and args[0] not in {'localhost',*[pair[0] for pair in allowed]}:
   stats['denied']+=1;raise RuntimeError('Unconfigured DNS')
  if event=='socket.connect' and isinstance(args[1],tuple):
   if args[1][:2] not in allowed:raise RuntimeError('Unconfigured connection')
   stats['connections']+=1
 sys.addaudithook(legacy)
 try:loop.run_until_complete(async_call('/legacy-must-not-arrive'))
 except RuntimeError as error:assert str(error)=='Unconfigured DNS'
 else:raise AssertionError('Legacy countercontrol did not reproduce')
 assert stats=={'denied':1,'connections':0}
 loop.close();print(json.dumps(stats));raise SystemExit(0)
guard=ComparisonNetworkGuard([('localhost',port)])
sys.addaudithook(guard)
assert httpx.get(url+'/httpx',trust_env=False,timeout=3).json()=={'fixture':True}
assert loop.run_until_complete(async_call('/async-httpx'))=={'fixture':True}
opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
with opener.open(url+'/urllib',timeout=3) as response:assert json.load(response)=={'fixture':True}
assert guard.stats['connections']>=3 and guard.stats['denied']==0
try:guard('socket.connect',(None,('127.0.0.1',port+1)))
except RuntimeError:pass
else:raise AssertionError('wrong port accepted')
loop.close();print(json.dumps(guard.stats))
'''
        try:
            for mode in ("legacy", "normalized"):
                done = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                                       str(Path(__file__).resolve().parents[1] / "scripts"),
                                       str(server.server_port), mode], capture_output=True, text=True, timeout=12)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)["denied"], 1)
                if mode == "legacy":
                    self.assertEqual(observed, [])
            self.assertEqual(observed, ["/httpx", "/async-httpx", "/urllib"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(3)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
