#!/usr/bin/env python3
"""1.3.8：transcode POST 的在线 guid 兜底（不再透传）。

背景（真机日志，2026-12-22）：
  · 转码开：55 次 POST /track/transcode 透传给 trim-music 均 200，客户端不认 → 每首跳。
  · 转码关：POST /track/transcode 透传得 401 {"code":99999,"msg":"INVALID TOKEN"}，
    是飞牛本体鉴权错误；随后客户端 GET /track/stream → 206 正常播放。
  · 可见客户端只需要一个"转码就绪"的应答，真正播放走 GET /track/stream（已有本地接管）。

要守住的事：
  A. 在线 guid 的 POST /track/transcode → 200 + {"code":0,"msg":"ok","status":"success",
     "data":{"guid":...,"status":"ready"}}，且**上游计数为 0**；
  B. 在线 guid 的 POST /track/transcode/heartbeat、/quit → 200 +
     {"code":0,"msg":"ok","data":{"guid":...}}，且上游计数为 0；
  C. 本地 / 未知 guid 的 POST 仍透传上游恰好一次，响应原样；
  D. GET 分支行为不变（在线 → 本地应答不发上游；本地 → 透传）；
  E. 兜底命中打 WARNING（带 guid 前 28 字符 + 路由名），同 guid 每进程最多 50 条；
  F. body 里没有 guid 时仍透传（与现状一致，不猜）；
  G. 1.3.8 撤除临时响应体诊断后，在线 POST 兜底仍不回上游。

运行：
  env -u PYTHONPATH TMPDIR=/dev/shm \
      /vol1/@appcenter/fnmusic_kugou_pro/.venv-proxy/bin/python3.12 \
      tests/test_transcode_online_fallback.py
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
PROXY = PKG / "app" / "proxy"
APP_PY = PROXY / "app.py"

ROOT = Path(tempfile.mkdtemp(prefix="fnmusic-tfallback-")) / "fnmusic_kugou_pro"
os.environ.update({
    "FNMUSIC_MUSIC_DB": str(ROOT / "music.db"),
    "FNMUSIC_LIBRARY_DIR": "",
    "FNMUSIC_SAVE_ENABLED": "0",
    "FNMUSIC_CACHE_DIR": str(ROOT / "cache"),
    "FNMUSIC_HOME_DIR": str(ROOT / "home"),
    "FNMUSIC_KUGOU_ENABLED": "0",
    "FNMUSIC_ETC_DIR": str(ROOT / "etc"),
    "FNMUSIC_VAR_DIR": str(ROOT / "var"),
    "FNMUSIC_PKG_HOME_DIR": str(ROOT / "home"),
    "FNMUSIC_ENV_FILE": str(ROOT / "absent.env"),
    "TRIM_PKGETC": "", "TRIM_PKGVAR": "", "TRIM_PKGHOME": "",
})
for _p in ("etc", "var", "home"):
    (ROOT / _p).mkdir(parents=True, exist_ok=True)

sys.path.insert(0, str(PROXY))
import app  # noqa: E402
import httpx  # noqa: E402

PASS, FAIL = [], []


def check(name: str, cond: bool, detail: str = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"   [{detail}]" if detail and not cond else ""))


class LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.records.append(record.getMessage())
        except Exception:
            pass

    def clear(self) -> None:
        self.records.clear()

    def joined(self) -> str:
        return "\n".join(self.records)


_cap = LogCapture()
_log = logging.getLogger("fnmusic_proxy")
_log.addHandler(_cap)
_log.setLevel(logging.DEBUG)

ONLINE_GUID = "online:kugou:" + "C" * 32
LOCAL_GUID = "7A1B2C3D4E5F60718293A4B5C6D7E8F9"
UPSTREAM_401 = json.dumps({"code": 99999, "msg": "INVALID TOKEN", "data": None}).encode()
CALLS: list[dict] = []


def _make_upstream(status: int = 401, body: bytes = UPSTREAM_401):
    def handler(request: httpx.Request) -> httpx.Response:
        CALLS.append({"method": request.method, "path": request.url.path})
        return httpx.Response(status, content=body,
                              headers={"content-type": "application/json"})

    return httpx.MockTransport(handler)


def _client(status: int = 401, body: bytes = UPSTREAM_401):
    app.app.state.upstream_client = httpx.AsyncClient(
        transport=_make_upstream(status, body), base_url="http://unix")
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                             base_url="http://test")


def _reset_fallback_log() -> None:
    app._ONLINE_FALLBACK_LOGGED.clear()
    _cap.clear()


# ===========================================================================
print("\n[1] 静态：兜底接线就位，临时诊断已撤除")
SRC = APP_PY.read_text(encoding="utf-8")
check("定义了兜底限频记录（每进程上限 50）",
      "_ONLINE_FALLBACK_LOGGED" in SRC and "_ONLINE_FALLBACK_LOG_MAX = 50" in SRC)
check("兜底日志用 WARNING、带 guid 前 28 字符与路由名",
      re.search(r'logger\.warning\(\s*\n?\s*"online transcode fallback', SRC) is not None
      and "guid[:28]" in SRC)
check("app.py 不再引用 transcode_diag（诊断已撤除）", "transcode_diag" not in SRC)

# ===========================================================================
print("\n[2] 在线 guid POST /track/transcode → 本地兜底，不上游")


async def t_post_online():
    _reset_fallback_log()
    CALLS.clear()
    async with _client() as cli:
        r = await cli.post("/music/api/v1/track/transcode", json={"guid": ONLINE_GUID},
                           headers={"cookie": "token=x"})
    print(f"    客户端看到: {r.status_code} {r.content[:120]!r}")
    print(f"    上游计数  : {len(CALLS)}")
    check("状态码 200", r.status_code == 200, str(r.status_code))
    check("body 形状 = GET 分支同款",
          r.json() == {"code": 0, "msg": "ok", "status": "success",
                       "data": {"guid": ONLINE_GUID, "status": "ready"}},
          repr(r.content[:200]))
    check("没有调用上游（计数 0）", len(CALLS) == 0, str(CALLS))
    log = _cap.joined()
    check("打了 WARNING 且带路由名 transcode",
          f"guid={ONLINE_GUID[:28]}" in log and "route=transcode" in log, log[-400:])


asyncio.run(t_post_online())

# ===========================================================================
print("\n[3] 在线 guid POST /transcode/heartbeat、/quit → 本地应答，不上游")


async def t_session_online():
    for path in ("/music/api/v1/track/transcode/heartbeat",
                 "/music/api/v1/track/transcode/quit"):
        _reset_fallback_log()
        CALLS.clear()
        async with _client() as cli:
            r = await cli.post(path, json={"guid": ONLINE_GUID})
        print(f"    {path}: {r.status_code} {r.content[:100]!r} 上游={len(CALLS)}")
        check(f"{path} 状态码 200", r.status_code == 200, str(r.status_code))
        check(f"{path} body 形状",
              r.json() == {"code": 0, "msg": "ok", "data": {"guid": ONLINE_GUID}},
              repr(r.content[:200]))
        check(f"{path} 没有调用上游", len(CALLS) == 0, str(CALLS))
        log = _cap.joined()
        check(f"{path} 有 WARNING（带 guid 前 28 + 路由名）",
              f"guid={ONLINE_GUID[:28]}" in log and "route=transcode-session" in log,
              log[-400:])


asyncio.run(t_session_online())

# ===========================================================================
print("\n[4] 本地 guid POST → 仍透传上游一次，响应原样")


async def t_post_local():
    for path in ("/music/api/v1/track/transcode",
                 "/music/api/v1/track/transcode/heartbeat"):
        _reset_fallback_log()
        CALLS.clear()
        async with _client(status=502, body=b'{"error_code":152}') as cli:
            r = await cli.post(path, json={"guid": LOCAL_GUID})
        check(f"{path} 上游恰好 1 次", len(CALLS) == 1, str(CALLS))
        check(f"{path} 透传上游状态码 502", r.status_code == 502, str(r.status_code))
        check(f"{path} 上游正文原样", r.content == b'{"error_code":152}', repr(r.content))
        check(f"{path} 本地 guid 不打兜底 WARNING",
              "online transcode fallback" not in _cap.joined(), _cap.joined()[-300:])


asyncio.run(t_post_local())

# ===========================================================================
print("\n[5] 无 guid 的 POST → 透传（不猜）")


async def t_no_guid():
    _reset_fallback_log()
    CALLS.clear()
    async with _client(status=200, body=b'{"code":0}') as cli:
        r = await cli.post("/music/api/v1/track/transcode", json={"foo": 1})
    check("无 guid 上游 1 次", len(CALLS) == 1, str(CALLS))
    check("无 guid 响应为上游原文", r.content == b'{"code":0}', repr(r.content))


asyncio.run(t_no_guid())

# ===========================================================================
print("\n[6] GET 分支不变")


async def t_get():
    _reset_fallback_log()
    CALLS.clear()
    async with _client() as cli:
        r = await cli.get("/music/api/v1/track/transcode", params={"guid": ONLINE_GUID})
    check("GET 在线 guid：200 + ready", r.status_code == 200
          and r.json().get("data", {}).get("status") == "ready", repr(r.content[:120]))
    check("GET 在线 guid：不上游", len(CALLS) == 0, str(CALLS))

    CALLS.clear()
    async with _client(status=401) as cli:
        r = await cli.get("/music/api/v1/track/transcode", params={"guid": LOCAL_GUID})
    check("GET 本地 guid：仍透传 1 次", len(CALLS) == 1, str(CALLS))
    check("GET 本地 guid：401 原样", r.status_code == 401 and r.content == UPSTREAM_401,
          str(r.status_code))
    check("GET 不触发兜底 WARNING", "online transcode fallback" not in _cap.joined())


asyncio.run(t_get())

# ===========================================================================
print("\n[7] 限频：同 guid 只记 1 条，总量封顶 50")


async def t_rate_limit():
    _reset_fallback_log()
    async with _client() as cli:
        for _ in range(3):
            await cli.post("/music/api/v1/track/transcode", json={"guid": ONLINE_GUID})
    n_same = _cap.joined().count("online transcode fallback")
    check("同 guid 连发 3 次只记 1 条", n_same == 1, str(n_same))

    _reset_fallback_log()
    async with _client() as cli:
        for i in range(60):
            await cli.post("/music/api/v1/track/transcode",
                           json={"guid": ONLINE_GUID + f"{i:03d}"})
    n_all = _cap.joined().count("online transcode fallback")
    check("60 个不同 guid 也只记 50 条", n_all == 50, str(n_all))


asyncio.run(t_rate_limit())

# ===========================================================================
print("\n[8] 撤除临时诊断后，在线 POST 兜底仍不回上游")


async def t_no_diag_module():
    check("app 模块不再暴露 transcode_diag_override", not hasattr(app, "transcode_diag_override"))
    check("app 模块不再暴露 transcode_diag", not hasattr(app, "transcode_diag"))
    CALLS.clear()
    async with _client(status=200, body=b'{"code":0}') as cli:
        await cli.post("/music/api/v1/track/transcode", json={"guid": ONLINE_GUID})
    check("在线 guid 兜底时上游 0 次", len(CALLS) == 0, str(CALLS))


asyncio.run(t_no_diag_module())

# ===========================================================================
print()
print("=" * 70)
print(f"结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
print("=" * 70)
if FAIL:
    print("失败项：")
    for f in FAIL:
        print("  -", f)
print(f"临时目录: {ROOT}")
sys.exit(1 if FAIL else 0)
