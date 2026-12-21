#!/usr/bin/env python3
"""1.3.8：transcode POST 的在线 guid 兜底（不再透传）。

背景（真机日志，2026-12-22）：
  · 转码开：55 次 POST /track/transcode 透传给 trim-music 均 200，客户端不认 → 每首跳。
  · 转码关：POST /track/transcode 透传得 401 {"code":99999,"msg":"INVALID TOKEN"}，
    是飞牛本体鉴权错误；随后客户端 GET /track/stream → 206 正常播放。
  · 可见客户端只需要一个"转码就绪"的应答，真正播放走 GET /track/stream（已有本地接管）。
  · 拦的只是**开转码**：body 里 output 为非空 dict 才算开（实测开转码 body len=120、
    keys=['guid','lan','output']；后端一按在线 guid 全拦，关转码的 110 字节请求
    也就到不了上游了，这是过度拦截）。

要守住的事：
  A. 在线 guid + output 非空 的 POST /track/transcode → 200 + {"code":0,"msg":"ok",
     "status":"success","data":{"guid":...,"status":"ready"}}，且**上游计数为 0**；
  A2. 在线 guid + output 为空（{} 或缺省）的 POST → 原样透传上游 1 次；
  B. 在线 guid + output 非空 的 POST /track/transcode/heartbeat、/quit → 200 +
     {"code":0,"msg":"ok","data":{"guid":...}}，且上游计数为 0；
  C. 本地 / 未知 guid 的 POST 仍透传上游恰好一次，响应原样；
  D. GET 分支行为不变（在线 → 本地应答不发上游；本地 → 透传）；
  E. 兜底命中打 WARNING（带 guid 前 28 字符 + 路由名），同 guid 每进程最多 50 条；
  F. body 里没有 guid 时仍透传（与现状一致，不猜）；
  G. 1.3.8 撤除临时响应体诊断后，在线 POST 兜底仍不回上游；
  H. 兜底命中记下 guid，随后 60 秒内同 guid 的 GET /track/stream 打一条
     [FALLBACK-STREAM]（route/guid/body_len/output_keys，不含凭据），配对后删除；
     超过 60 秒或不同 guid 不打，且不改变 stream 响应行为。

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
import time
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
        CALLS.append({"method": request.method, "path": request.url.path,
                      "body": request.content})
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
    app._FALLBACK_STREAM_PENDING.clear()
    _cap.clear()


class _FakeClock:
    """替身 time.time：只影响 fallback/stream 配对，不 sleep。"""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


_fake_clock = _FakeClock()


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
print("\n[2] 在线 guid + output 非空 POST /track/transcode → 本地兜底，不上游")


async def t_post_online():
    _reset_fallback_log()
    CALLS.clear()
    payload = {"guid": ONLINE_GUID, "lan": 1,
               "output": {"codec": "aac", "bitrate": 128}}
    body = json.dumps(payload).encode()
    async with _client() as cli:
        r = await cli.post("/music/api/v1/track/transcode", content=body,
                           headers={"content-type": "application/json", "cookie": "token=x"})
    print(f"    客户端看到: {r.status_code} {r.content[:120]!r}")
    print(f"    上游计数  : {len(CALLS)}")
    check("实发 body 是合法 JSON（字节原样可控）", json.loads(body) == payload, body[:120].decode())
    check("状态码 200", r.status_code == 200, str(r.status_code))
    check("body 形状 = GET 分支同款",
          r.json() == {"code": 0, "msg": "ok", "status": "success",
                       "data": {"guid": ONLINE_GUID, "status": "ready"}},
          repr(r.content[:200]))
    check("没有调用上游（计数 0）", len(CALLS) == 0, str(CALLS))
    log = _cap.joined()
    check("打了 WARNING 且带路由名 transcode",
          f"guid={ONLINE_GUID[:28]}" in log and "route=transcode" in log, log[-400:])
    check("WARNING 带 body_len 与 output 键名",
          f"body_len={len(body)}" in log and "output_keys=['bitrate', 'codec']" in log,
          log[-400:])


asyncio.run(t_post_online())

# ===========================================================================
print("\n[3] 在线 guid + output 非空 POST /transcode/heartbeat、/quit → 本地应答，不上游")


async def t_session_online():
    for path in ("/music/api/v1/track/transcode/heartbeat",
                 "/music/api/v1/track/transcode/quit"):
        _reset_fallback_log()
        CALLS.clear()
        body = json.dumps({"guid": ONLINE_GUID,
                           "output": {"codec": "aac", "bitrate": 128}}).encode()
        async with _client() as cli:
            r = await cli.post(path, content=body,
                               headers={"content-type": "application/json"})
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
        check(f"{path} WARNING 带 body_len 与 output 键名",
              f"body_len={len(body)}" in log and "output_keys=['bitrate', 'codec']" in log,
              log[-400:])


asyncio.run(t_session_online())

# ===========================================================================
print("\n[3b] 在线 guid + output 为空 → 不兜底，原样透传上游 1 次")


async def t_post_online_empty_output():
    for path in ("/music/api/v1/track/transcode",
                 "/music/api/v1/track/transcode/heartbeat"):
        for label, extra in (("output={}", {"output": {}}),
                             ("无 output 字段", {}),
                             ("output=[]", {"output": []})):
            _reset_fallback_log()
            CALLS.clear()
            body = json.dumps({"guid": ONLINE_GUID, "lan": 1, **extra}).encode()
            async with _client(status=200, body=b'{"code":0}') as cli:
                r = await cli.post(path, content=body,
                                   headers={"content-type": "application/json"})
            check(f"{path} {label}：上游恰好 1 次", len(CALLS) == 1, str(CALLS))
            check(f"{path} {label}：200 原样", r.status_code == 200 and r.content == b'{"code":0}',
                  f"{r.status_code}/{r.content[:80]!r}")
            check(f"{path} {label}：请求体逐字节原样转发",
                  bool(CALLS) and CALLS[0]["body"] == body,
                  repr(CALLS[0]["body"] if CALLS else None))
            check(f"{path} {label}：不打兜底 WARNING",
                  "online transcode fallback" not in _cap.joined(), _cap.joined()[-300:])

    # 关转码实测形状（body len=110, keys=['guid','lan','output']）→ 401 原样透传
    _reset_fallback_log()
    CALLS.clear()
    async with _client(status=401, body=UPSTREAM_401) as cli:
        r = await cli.post("/music/api/v1/track/transcode",
                           content=b'{"guid":"' + ONLINE_GUID.encode() + b'","lan":1,"output":{}}')
    check("关转码形状：上游 1 次", len(CALLS) == 1, str(CALLS))
    check("关转码形状：401 原样透传", r.status_code == 401 and r.content == UPSTREAM_401,
          f"{r.status_code}/{r.content[:80]!r}")
    check("关转码形状：不打兜底 WARNING",
          "online transcode fallback" not in _cap.joined(), _cap.joined()[-300:])

    # 表单体里的 output 也能判（空/缺省 → 透传；非空 → 兜底）
    _reset_fallback_log()
    CALLS.clear()
    form_body = b"guid=" + ONLINE_GUID.encode() + b"&output="
    async with _client(status=200, body=b'{"code":0}') as cli:
        r = await cli.post("/music/api/v1/track/transcode", content=form_body,
                           headers={"content-type": "application/x-www-form-urlencoded"})
    check("表单 output 空：上游 1 次", len(CALLS) == 1, str(CALLS))
    check("表单 output 空：200 原样", r.content == b'{"code":0}', repr(r.content))
    _reset_fallback_log()
    CALLS.clear()
    form_on = b"guid=" + ONLINE_GUID.encode() + b"&output=aac"
    async with _client() as cli:
        r = await cli.post("/music/api/v1/track/transcode", content=form_on,
                           headers={"content-type": "application/x-www-form-urlencoded"})
    print(f"    表单 output=aac: {r.status_code} {r.content[:100]!r} 上游={len(CALLS)}")
    check("表单 output=aac：返回 ready", r.status_code == 200
          and r.json().get("data", {}).get("status") == "ready",
          f"{r.status_code}/{r.content[:120]!r}")
    check("表单 output=aac：兜底 WARNING 带 body_len、键名为空",
          f"body_len={len(form_on)} output_keys=[]" in _cap.joined(),
          _cap.joined()[-300:])

    # 非 GET 的 guid 只认 body：body 无 guid、URL 带 online guid → 不猜，原样透传
    _reset_fallback_log()
    CALLS.clear()
    orig_origins = list(getattr(app.app.state, "allowed_origins", []) or [])
    app.app.state.allowed_origins = orig_origins + ["http://test"]
    try:
        async with _client(status=200, body=b'{"code":0}') as cli:
            r = await cli.post("/music/api/v1/track/transcode?guid=" + ONLINE_GUID,
                               content=b'{"output":{"codec":"aac"}}',
                               headers={"content-type": "application/json",
                                        "origin": "http://test"})
    finally:
        app.app.state.allowed_origins = orig_origins
    print(f"    URL guid + body 无 guid（带 origin）: {r.status_code} {r.content[:60]!r} "
          f"上游={len(CALLS)}")
    check("URL 带 online guid、body 无 guid：仍透传（不再被查询串拦下）",
          len(CALLS) == 1 and r.content == b'{"code":0}', str(CALLS))


asyncio.run(t_post_online_empty_output())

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
            await cli.post("/music/api/v1/track/transcode",
                           json={"guid": ONLINE_GUID, "output": {"codec": "aac"}})
    n_same = _cap.joined().count("online transcode fallback")
    check("同 guid 连发 3 次只记 1 条", n_same == 1, str(n_same))

    _reset_fallback_log()
    async with _client() as cli:
        for i in range(60):
            await cli.post("/music/api/v1/track/transcode",
                           json={"guid": ONLINE_GUID + f"{i:03d}",
                                 "output": {"codec": "aac"}})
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
        await cli.post("/music/api/v1/track/transcode",
                       json={"guid": ONLINE_GUID, "output": {"codec": "aac"}})
    check("在线 guid 兜底时上游 0 次", len(CALLS) == 0, str(CALLS))


asyncio.run(t_no_diag_module())

# ===========================================================================
print("\n[9] 兜底后的 stream 访问配对：[FALLBACK-STREAM] 打一次、响应不变")

# 让 stream 走内存缓存，避免测试里真去请求酷狗 CDN。
_AUDIO = b"ID3" + b"\x00" * 2048
STREAM_GUID = "online:kugou:" + "S" * 32
OTHER_STREAM_GUID = "online:kugou:" + "Q" * 32
app._STREAM_CACHE[STREAM_GUID] = {"body": _AUDIO, "ext": "mp3", "ts": time.time()}
app._STREAM_CACHE[OTHER_STREAM_GUID] = {"body": _AUDIO, "ext": "mp3", "ts": time.time()}
_real_time = app.time.time
app.time.time = _fake_clock


def _stream_log_count(guid: str) -> int:
    return _cap.joined().count(f"[FALLBACK-STREAM] guid={guid[:28]} route=track/stream")


FALLBACK_BODY = json.dumps({"guid": STREAM_GUID, "lan": 1,
                            "output": {"codec": "aac", "bitrate": 128}}).encode()


async def _post_fallback(cli) -> None:
    r = await cli.post("/music/api/v1/track/transcode", content=FALLBACK_BODY,
                       headers={"content-type": "application/json"})
    check("兜底 200", r.status_code == 200, str(r.status_code))


async def t_fallback_stream_pair():
    _reset_fallback_log()
    _fake_clock.now = 5_000_000.0
    CALLS.clear()
    async with _client() as cli:
        await _post_fallback(cli)
        check("兜底不上游", len(CALLS) == 0, str(CALLS))
        check("兜底命中时还没打 stream 配对日志",
              "[FALLBACK-STREAM]" not in _cap.joined(), _cap.joined()[-300:])
        check("兜底记入待配对表（值=命中时间）",
              app._FALLBACK_STREAM_PENDING.get(STREAM_GUID) == _fake_clock.now,
              repr(app._FALLBACK_STREAM_PENDING))

        _fake_clock.now += 10.0
        _cap.clear()
        s1 = await cli.get("/music/api/v1/track/stream", params={"guid": STREAM_GUID})
        check("stream 响应不变（200 + 原字节）",
              s1.status_code == 200 and s1.content == _AUDIO,
              f"{s1.status_code} {s1.content[:40]!r}")
        log1 = _cap.joined()
        check("60 秒内同 guid stream 打 1 条 [FALLBACK-STREAM]",
              _stream_log_count(STREAM_GUID) == 1, log1[-400:])
        check("日志字段齐全（route/guid/body_len/output_keys）",
              "route=track/stream" in log1
              and f"body_len={len(FALLBACK_BODY)}" in log1
              and "output_keys=['bitrate', 'codec']" in log1, log1[-400:])
        check("配对后删除该 guid",
              STREAM_GUID not in app._FALLBACK_STREAM_PENDING,
              repr(app._FALLBACK_STREAM_PENDING))

        _cap.clear()
        s2 = await cli.get("/music/api/v1/track/stream", params={"guid": STREAM_GUID})
        check("第二次 stream 不重复打",
              "[FALLBACK-STREAM]" not in _cap.joined()
              and s2.status_code == 200 and s2.content == _AUDIO,
              _cap.joined()[-300:])

        # 不同 guid：既不配对，也不消耗原 guid 的待配对条目。
        _reset_fallback_log()
        _fake_clock.now += 1_000_000.0
        await _post_fallback(cli)
        _cap.clear()
        r_other = await cli.get("/music/api/v1/track/stream", params={"guid": OTHER_STREAM_GUID})
        check("不同 guid 的 stream 不打 [FALLBACK-STREAM]",
              "[FALLBACK-STREAM]" not in _cap.joined(), _cap.joined()[-300:])
        check("不同 guid 的 stream 响应不变",
              r_other.status_code == 200 and r_other.content == _AUDIO,
              str(r_other.status_code))
        check("不同 guid 不消耗原配对", STREAM_GUID in app._FALLBACK_STREAM_PENDING,
              repr(app._FALLBACK_STREAM_PENDING))
        _cap.clear()
        await cli.get("/music/api/v1/track/stream", params={"guid": STREAM_GUID})
        check("原 guid 随后仍能配对", _stream_log_count(STREAM_GUID) == 1,
              _cap.joined()[-300:])


asyncio.run(t_fallback_stream_pair())

# ===========================================================================
print("\n[10] 60 秒边界：59 秒配对，61 秒不配对并清掉")


async def t_fallback_stream_expiry():
    async with _client() as cli:
        for age, should_pair in ((59.0, True), (61.0, False)):
            _reset_fallback_log()
            _fake_clock.now += 1_000_000.0
            await _post_fallback(cli)
            _fake_clock.now += age
            _cap.clear()
            r = await cli.get("/music/api/v1/track/stream", params={"guid": STREAM_GUID})
            n = _stream_log_count(STREAM_GUID)
            check(f"兜底后 {age:.0f} 秒 stream {'打' if should_pair else '不打'}",
                  (n == 1) if should_pair else (n == 0), _cap.joined()[-300:])
            check(f"兜底后 {age:.0f} 秒 stream 响应仍不变",
                  r.status_code == 200 and r.content == _AUDIO, str(r.status_code))
            check(f"兜底后 {age:.0f} 秒待配对表{'已删' if should_pair else '已清过期'}",
                  STREAM_GUID not in app._FALLBACK_STREAM_PENDING,
                  repr(app._FALLBACK_STREAM_PENDING))


asyncio.run(t_fallback_stream_expiry())

# ===========================================================================
print("\n[11] 待配对表容量上限 200，超了丢最旧")


_fake_clock.now += 1_000_000.0
app._FALLBACK_STREAM_PENDING.clear()
for i in range(205):
    app._record_fallback_stream_pending(f"online:kugou:cap{i:029d}")
    _fake_clock.now += 0.01
check("待配对表容量封顶 200", len(app._FALLBACK_STREAM_PENDING) == 200,
      str(len(app._FALLBACK_STREAM_PENDING)))
check("超容量后丢的是最旧 guid",
      "online:kugou:cap" + f"{0:029d}" not in app._FALLBACK_STREAM_PENDING
      and "online:kugou:cap" + f"{204:029d}" in app._FALLBACK_STREAM_PENDING,
      repr(list(app._FALLBACK_STREAM_PENDING)[:2]))


# 兜底日志与配对日志都不含请求里的凭据值。
async def t_no_credentials():
    _reset_fallback_log()
    async with _client() as cli:
        await cli.post("/music/api/v1/track/transcode", content=FALLBACK_BODY,
                       headers={"content-type": "application/json",
                                "cookie": "token=secret-cookie",
                                "authorization": "Bearer secret-auth"})
        await cli.get("/music/api/v1/track/stream", params={"guid": STREAM_GUID},
                      headers={"cookie": "token=secret-cookie"})
    log = _cap.joined()
    check("日志不含 cookie/authorization 凭据值",
          "secret-cookie" not in log and "secret-auth" not in log, log[-400:])


asyncio.run(t_no_credentials())

app.time.time = _real_time
app._STREAM_CACHE.pop(STREAM_GUID, None)
app._STREAM_CACHE.pop(OTHER_STREAM_GUID, None)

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
