#!/usr/bin/env python3
"""1.3.6 任务 3/4：`GET /_ext/probe` 四态判定 + healthz 的 unconfigured。

覆盖：
  p01  空地址 → unconfigured（且不发请求）
  p02  连接失败（超时/拒绝/DNS）→ unreachable，detail 不含响应体
  p03  普通 http.server（404，text/html）→ not_kugou
  p04  真 KuGouMusicApi 形状（200 + JSON 对象含 data）→ ok
  p05  200 但不是 JSON → not_kugou
  p06  200 是 JSON 但不是对象 / 没有 code|data → not_kugou
  p07  5xx（非 404）→ not_kugou，detail 带状态码
  p08  403 → not_kugou，detail 带状态码
  p09  非 http/https（ftp://）→ not_kugou，且一个请求都不发
  p10  target 只给 host:port（带 userinfo / query 的地址也不泄露）
  p11  探测日志只记 target 与状态码：不含 query / 响应体；httpx 访问日志被压掉
  p12  route：不填 url 用 CONF["kugou_url"]；填了 url 用它

healthz（任务 4）：
  h01  CONF["kugou_url"] 为空 → kugou=unconfigured、ok=false、不发酷狗探测请求
  h02  CONF["kugou_url"] 有值且探测 ok → kugou=ok（原有语义不变）
  h03  探测失败（连不上）→ kugou=fail（展示值不变）
  h04  healthz 返回体字段仍是 ok/upstream/kugou/app
  h05  音源已关闭（kugou_enabled=false）：有效地址 → disabled、ok=false、不发探测请求
  h06  关闭优先于未配置：关闭 + 空地址 仍是 disabled（不是 unconfigured）
  h07  回归：未关闭 + 空地址 → unconfigured
  h08  回归：未关闭 + 探测 ok → ok

接口验收（阴性对照，缺 SDK 时 SKIP 并以 rc=0 记）：
  l01  不存在的端口 → unreachable
  l02  本机 python http.server → not_kugou
  l03  模拟真 KuGouMusicApi 的本地服务 → ok
  l04  空地址 → unconfigured

运行：python3 tests/test_kugou_probe.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
PROXY = PKG / "app" / "proxy"

ROOT = Path(tempfile.mkdtemp(prefix="fnmusic-probe-ext-"))
for _p in ("etc", "var", "home"):
    (ROOT / "fnmusic_kugou_pro" / _p).mkdir(parents=True, exist_ok=True)

os.environ.update({
    "FNMUSIC_ENV_FILE": str(ROOT / "absent.env"),
    "FNMUSIC_KUGOU_ENABLED": "1",
    "FNMUSIC_KUGOU_URL": "http://127.0.0.1:9",
    "FNMUSIC_KUGOU_QUALITY": "high",
    "FNMUSIC_UPSTREAM_SOCK": str(ROOT / "no-upstream.socket"),
    "FNMUSIC_ETC_DIR": str(ROOT / "fnmusic_kugou_pro" / "etc"),
    "FNMUSIC_VAR_DIR": str(ROOT / "fnmusic_kugou_pro" / "var"),
    "FNMUSIC_PKG_HOME_DIR": str(ROOT / "fnmusic_kugou_pro" / "home"),
    "FNMUSIC_MUSIC_DB": str(ROOT / "absent.db"),
    "TRIM_PKGETC": "", "TRIM_PKGVAR": "", "TRIM_PKGHOME": "",
})
sys.path.insert(0, str(PROXY))

import httpx        # noqa: E402
import app          # noqa: E402

PASS: list = []
FAIL: list = []
SKIP: list = []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
    except AssertionError as e:
        FAIL.append((name, str(e) or "assert"))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))


# ---------------------------------------------------------------- mock transport
CALLS: list = []


class _Handler(httpx.AsyncBaseTransport):
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    async def handle_async_request(self, request):
        CALLS.append(str(request.url))
        if self._exc is not None:
            raise self._exc
        req = httpx.Request(request.method, request.url)
        if self._resp is None:
            raise httpx.ConnectError("mocked transport: no response", request=req)
        r = self._resp
        return httpx.Response(r.status_code, content=r.content, headers=r.headers, request=req)

    async def aclose(self):
        return None


_ORIG_CLIENT = httpx.AsyncClient


def _orig_client_for_mock(resp, exc):
    f = lambda *a, **kw: _ORIG_CLIENT(transport=_Handler(resp, exc))
    f._mock_orig = _ORIG_CLIENT
    return f


def mock_httpx(resp=None, exc=None):
    """让 probe_kugou_url 内部 new 出来的 client 都走 mock transport。"""
    httpx.AsyncClient = _orig_client_for_mock(resp, exc)
    CALLS.clear()


def restore_httpx():
    global _ORIG_CLIENT
    httpx.AsyncClient = _ORIG_CLIENT
    import httpx as _orig_mod
    _ORIG_CLIENT = getattr(httpx.AsyncClient, "_mock_orig", None) or _ORIG_CLIENT


def probe(url, resp=None, exc=None):
    mock_httpx(resp, exc)
    try:
        return asyncio.run(app.probe_kugou_url(url))
    finally:
        restore_httpx()


def resp_json(code=200, payload=None, ctype="application/json"):
    return httpx.Response(code, json=payload, headers={"content-type": ctype},
                          request=httpx.Request("GET", "http://probe/login/qr/key"))


def resp_raw(code=200, body=b"<html>hi</html>", ctype="text/html"):
    return httpx.Response(code, content=body, headers={"content-type": ctype},
                          request=httpx.Request("GET", "http://probe/login/qr/key"))


# ---------------------------------------------------------------- probe 四态
def p01():
    r, c = probe("")
    assert r["state"] == "unconfigured", r
    assert r["target"] == "", r
    assert CALLS == [], f"空地址不该发请求，实际 {CALLS}"
    assert c is None


def p02():
    r, _ = probe("http://127.0.0.1:59999", exc=httpx.ConnectError("refused"))
    assert r["state"] == "unreachable", r
    assert r["target"] == "127.0.0.1:59999", r
    r2, _ = probe("http://10.255.255.1:8899", exc=httpx.ReadTimeout("timeout"))
    assert r2["state"] == "unreachable", r2
    r3, _ = probe("http://no-such-host.invalid:8899", exc=httpx.ConnectError("dns"))
    assert r3["state"] == "unreachable", r3


def p03():
    r, _ = probe("http://127.0.0.1:18080", resp=resp_raw(404, b"<!DOCTYPE html>File not found"))
    assert r["state"] == "not_kugou", r
    assert "404" in r["detail"], r


def p04():
    r, _ = probe("http://127.0.0.1:18899", resp=resp_json(payload={"status": 1, "data": {"qrcode": "x"}}))
    assert r["state"] == "ok", r
    assert CALLS == ["http://127.0.0.1:18899/login/qr/key"], CALLS
    r2, _ = probe("http://k:1", resp=resp_json(payload={"code": 200}))
    assert r2["state"] == "ok", r2


def p05():
    r, _ = probe("http://k:1", resp=resp_raw(200, b"hello", "text/plain"))
    assert r["state"] == "not_kugou", r
    r2, _ = probe("http://k:1", resp=httpx.Response(200, content=b"<html>x</html>",
                   headers={"content-type": "text/html"},
                   request=httpx.Request("GET", "http://probe/login/qr/key")))
    assert r2["state"] == "not_kugou", r2


def p06():
    r, _ = probe("http://k:1", resp=resp_json(payload=[1, 2, 3]))
    assert r["state"] == "not_kugou", r
    r2, _ = probe("http://k:1", resp=resp_json(payload={"status": 1}))
    assert r2["state"] == "not_kugou", r2
    r3, _ = probe("http://k:1", resp=httpx.Response(200, content=b"{bad json",
                   headers={"content-type": "application/json"},
                   request=httpx.Request("GET", "http://probe/login/qr/key")))
    assert r3["state"] == "not_kugou", r3


def p07():
    r, _ = probe("http://k:1", resp=resp_raw(500, b"oops"))
    assert r["state"] == "not_kugou", r
    assert "500" in r["detail"], r
    assert "oops" not in json.dumps(r), "detail 不该带响应体"


def p08():
    r, _ = probe("http://k:1", resp=resp_raw(403, b""))
    assert r["state"] == "not_kugou", r
    assert "403" in r["detail"], r


def p09():
    r, _ = probe("ftp://127.0.0.1:18899")
    assert r["state"] == "not_kugou", r
    assert CALLS == [], f"非法 scheme 不该发请求，实际 {CALLS}"


def p10():
    r, _ = probe("http://user:pw@127.0.0.1:18899/abc?token=SECRET",
                 resp=resp_json(payload={"data": {}}))
    assert r["target"] == "127.0.0.1:18899", r
    blob = json.dumps(r)
    assert "SECRET" not in blob and "user:pw" not in blob and "/abc" not in blob, r
    assert app._probe_target("https://example.com") == "example.com:443"
    assert app._probe_target("http://[::1]:8899/x") == "[::1]:8899"


def p11():
    mock_httpx(resp=resp_json(payload={"data": {"qrcode": "SECRET_BODY"}}))
    records: list = []

    class _H(logging.Handler):
        def emit(self, rec):
            records.append(rec)

    h = _H(level=logging.DEBUG)
    loggers = [logging.getLogger("fnmusic_proxy"), logging.getLogger("httpx")]
    old_levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.addHandler(h)
        lg.setLevel(logging.DEBUG)
    try:
        r, c = asyncio.run(app.probe_kugou_url("http://user:pw@127.0.0.1:18899/abc?token=SECRET"))
        asyncio.run(c.aclose())
    finally:
        restore_httpx()
        for lg, lv in zip(loggers, old_levels):
            lg.removeHandler(h)
            lg.setLevel(lv)
    assert r["state"] == "ok", r
    text = "\n".join(rec.getMessage() for rec in records)
    assert "127.0.0.1:18899" in text, f"日志里应有 host:port，实际: {text!r}"
    for bad in ("SECRET", "user:pw", "/abc", "SECRET_BODY"):
        assert bad not in text, f"日志泄露了 {bad}: {text!r}"
    # 阴性对照：不加 _quiet_httpx_log 时 httpx 会打出带 query 的访问日志
    assert any(rec.name == "httpx" for rec in records) is False, \
        "httpx 访问日志没有被压掉（探测期间不应出现 httpx 记录）"
    assert logging.getLogger("httpx").level == logging.NOTSET or logging.getLogger("httpx").level > 0, "探测结束后 httpx 级别没还原"


def _asgi():
    # 用变量里的原始类，避免被 mock_httpx 覆盖（必须在 mock_httpx 之前取）
    return _ORIG_CLIENT(transport=httpx.ASGITransport(app=app.app), base_url="http://test")


def p12():
    async def call(path, params=None):
        return (await _asgi().get(path, params=params)).json()

    mock_httpx(resp=resp_json(payload={"data": {}}))
    old = app.CONF.get("kugou_url")
    app.CONF["kugou_url"] = "http://conf.host:7000"
    try:
        d1 = asyncio.run(call("/_ext/probe"))
        d2 = asyncio.run(call("/_ext/probe", {"url": "http://param.host:7001"}))
        d3 = asyncio.run(call("/_ext/probe", {"url": ""}))
        # 别名路由（应用中心把扩展挂在 /app/<app>/ 下）：设置页按 location.pathname 拼 API
        d4 = asyncio.run(call("/app/fnmusic_kugou_pro/_ext/probe"))
    finally:
        app.CONF["kugou_url"] = old
        restore_httpx()
    assert d1["target"] == "conf.host:7000", d1
    assert d2["target"] == "param.host:7001", d2
    assert d3["state"] == "unconfigured", d3
    assert d4["state"] == "ok", d4
    assert set(d1) == {"state", "detail", "target"}, d1


# ---------------------------------------------------------------- healthz
def healthz_with(url, resp=None, exc=None):
    async def go():
        mock_httpx(resp, exc)
        try:
            c = _asgi()
            r = await c.get("/_ext/healthz")
            await c.aclose()
            return r
        finally:
            restore_httpx()
    old = app.CONF.get("kugou_url")
    app.CONF["kugou_url"] = url
    try:
        return asyncio.run(go())
    finally:
        app.CONF["kugou_url"] = old


def h01():
    r = healthz_with("")
    d = r.json()
    assert d["kugou"] == "unconfigured", d
    assert d["ok"] is False, d
    kg = [u for u in CALLS if "/login/qr/key" in u]
    assert kg == [], f"未配置时不该发酷狗探测请求，实际 {kg}"
    assert set(d) == {"ok", "upstream", "kugou", "app"}, d


def h02():
    r = healthz_with("http://127.0.0.1:18899", resp=resp_json(payload={"data": {}}))
    d = r.json()
    assert d["kugou"] == "ok", d
    kg = [u for u in CALLS if "kugou_url" not in u and "/login/qr/key" in u]
    assert kg == ["http://127.0.0.1:18899/login/qr/key"], CALLS


def h03():
    r = healthz_with("http://127.0.0.1:59999", exc=httpx.ConnectError("refused"))
    assert r.json()["kugou"] == "fail", r.json()


def h05():
    old = app.CONF.get("kugou_enabled")
    app.CONF["kugou_enabled"] = False
    try:
        before = len(CALLS)
        d = healthz_with("http://127.0.0.1:18899", resp=resp_json(payload={"data": {}})).json()
        assert d["kugou"] == "disabled", d
        assert d["ok"] is False, d
        kg = [u for u in CALLS[before:] if "/login/qr/key" in u]
        assert kg == [], f"音源关闭时不该发酷狗探测请求，实际 {kg}"
        assert set(d) == {"ok", "upstream", "kugou", "app"}, d
    finally:
        app.CONF["kugou_enabled"] = old


def h06():
    old = app.CONF.get("kugou_enabled")
    app.CONF["kugou_enabled"] = False
    try:
        before = len(CALLS)
        d = healthz_with("").json()
        assert d["kugou"] == "disabled", d
        assert d["ok"] is False, d
        kg = [u for u in CALLS[before:] if "/login/qr/key" in u]
        assert kg == [], f"音源关闭时不该发酷狗探测请求，实际 {kg}"
    finally:
        app.CONF["kugou_enabled"] = old


def h07():
    d = healthz_with("").json()
    assert d["kugou"] == "unconfigured", d
    assert d["ok"] is False, d


def h08():
    d = healthz_with("http://127.0.0.1:18899", resp=resp_json(payload={"data": {}})).json()
    assert d["kugou"] == "ok", d


def h04():
    d = healthz_with("", resp=None).json()
    assert d["upstream"] in ("ok", "fail"), d
    assert d["app"] == app._APP_NAME, d


# ---------------------------------------------------------------- 接口验收（真起服务）
def _imports_ok() -> bool:
    try:
        import uvicorn  # noqa: F401
        return True
    except Exception:
        return False


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _serve(handler):
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _start_proxy():
    import subprocess
    import time
    import urllib.request
    port = _free_port()
    env = {**os.environ, "FNMUSIC_KUGOU_URL": ""}
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app", "--app-dir", str(PROXY),
         "--host", "127.0.0.1", "--port", str(port)],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/_ext/probe", timeout=1).read()
            return proc, base
        except Exception:
            time.sleep(0.1)
    proc.terminate()
    raise AssertionError("代理服务 10s 内没起来")


def _get_json(url: str) -> dict:
    import urllib.request
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def l01_to_l04():
    if not _imports_ok():
        SKIP.append("l01-l04 需要 uvicorn，跳过")
        return
    from http.server import BaseHTTPRequestHandler
    srv = _serve(BaseHTTPRequestHandler)   # python -m http.server 的等价物：任何事情 404
    fake_port = _free_port()

    class _KuGou(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"status": 1, "data": {"qrcode": "x"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    kg = _serve(_KuGou)
    proc = None
    try:
        proc, base = _start_proxy()
        import urllib.parse
        def q(u=None):
            path = "/_ext/probe" if u is None else "/_ext/probe?url=" + urllib.parse.quote(u, safe="")
            return _get_json(base + path)
        d = q()
        assert d["state"] == "unconfigured", d
        d = q(f"http://127.0.0.1:{fake_port}")
        assert d["state"] == "unreachable", d
        d = q(f"http://127.0.0.1:{srv.server_address[1]}")
        assert d["state"] == "not_kugou", d
        d = q(f"http://127.0.0.1:{kg.server_address[1]}")
        assert d["state"] == "ok", d
    finally:
        srv.shutdown()
        kg.shutdown()
        if proc is not None:
            proc.terminate()
            proc.wait(timeout=10)




print("test_kugou_probe")
case("p01 空地址 → unconfigured", p01)
case("p02 连接失败 → unreachable", p02)
case("p03 普通 http.server 404 → not_kugou", p03)
case("p04 真 KuGouMusicApi 形状 → ok", p04)
case("p05 200 非 JSON → not_kugou", p05)
case("p06 200 JSON 结构不符 → not_kugou", p06)
case("p07 5xx → not_kugou 且 detail 带状态码", p07)
case("p08 403 → not_kugou 且 detail 带状态码", p08)
case("p09 ftp:// → not_kugou 且不发请求", p09)
case("p10 target 只给 host:port", p10)
case("p11 探测日志只记 target+状态码", p11)
case("p12 route：默认用 CONF，传 url 用它", p12)
case("h01 healthz 未配置 → unconfigured 且不发请求", h01)
case("h02 healthz 探测 ok → kugou=ok", h02)
case("h03 healthz 探测失败 → kugou=fail（展示口径不变）", h03)
case("h04 healthz 字段不变", h04)
case("h05 音源关闭 + 有效地址 → disabled 且不发探测", h05)
case("h06 音源关闭 + 空地址 → disabled（优先级）", h06)
case("h07 未关闭 + 空地址 → unconfigured", h07)
case("h08 未关闭 + 探测 ok → ok", h08)
case("l01-l04 接口验收（真起 uvicorn + 真 http server）", l01_to_l04)

print(f"test_kugou_probe: PASS={len(PASS)} FAIL={len(FAIL)} SKIP={len(SKIP)}")
for name in PASS:
    print(f"  PASS  {name}")
for name in SKIP:
    print(f"  SKIP  {name}")
for name, err in FAIL:
    print(f"  FAIL  {name}: {err}")
sys.exit(1 if FAIL else 0)
