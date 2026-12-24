#!/usr/bin/env python3
"""概念版会员剩余天数（GET /_ext/kugou/vip）纯单测，不联网。

F-11 定稿口径：
  - 只认 data.busi_vip[] 里 busi_type=='concept' 的条目；其他 busi_type 一律忽略
  - 没有任何 concept 条目（含空 list）→ ok=True / state=none
  - concept 缺 is_vip（或非数字）、缺/坏 vip_end_time → unavailable（字段缺失不猜）
  - 最晚 end < now → expired；否则 is_vip==1 且 end>=now → today/active；
    全部 is_vip==0 且 end>=now → none
  - 对外响应体只含 ok/state/days_left（不含 vip_end_time/token/Authorization）
  - 路由同源校验：跨站 Origin 403 cross_site_rejected；无 Origin 放行

运行：python3 tests/test_kugou_vip_days.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
PROXY = PKG / "app" / "proxy"

# 强制走沙箱临时目录，绝不碰线上 .env / 青龙
ROOT = Path(tempfile.mkdtemp(prefix="fnmusic-vip-"))
for _p in ("etc", "var", "home"):
    (ROOT / "fnmusic_kugou_pro" / _p).mkdir(parents=True, exist_ok=True)
for _k in list(os.environ):
    if "QL_DIR" in _k or "QL_" in _k:
        os.environ.pop(_k, None)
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
import kugou_source  # noqa: E402

PASS, FAIL = [], []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  PASS  {name}")
    except AssertionError as e:
        FAIL.append((name, str(e) or "assert"))
        print(f"  FAIL  {name}   [{e or 'assert'}]")
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  FAIL  {name}   [{type(e).__name__}: {e}]")


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------- 夹具

TOKEN = "".join(hex(i)[2:].zfill(4) for i in range(20, 44))
USERID = "1710799835"
CALLS: list = []

NOW = datetime(2026, 12, 22, 10, 0, 0)


class _Resp:
    def __init__(self, status_code=200, payload=None, bad_json=False):
        self.status_code = status_code
        self._payload = payload
        self._bad = bad_json

    def json(self):
        if self._bad:
            raise ValueError("Expecting value")
        return self._payload


class _Client:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **kw):
        CALLS.append((a, kw))
        if self._exc:
            raise self._exc
        return self._resp


class _Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def monotonic(self):
        return self.t

    def advance(self, d):
        self.t += d


_ORIG_CLIENT = kugou_source._client
_ORIG_KUGOU_TIME = kugou_source.time
_ORIG_APP_TIME = app.time


def reset_vip():
    app.invalidate_vip_cache()


def with_upstream(payload=None, status_code=200, bad_json=False, exc=None, token=TOKEN):
    CALLS.clear()
    kugou_source._client = lambda: _Client(
        resp=_Resp(status_code=status_code, payload=payload, bad_json=bad_json), exc=exc)
    clk = _Clock()
    kugou_source.time = clk
    old_tok = kugou_source.CFG.get("kugou_token")
    kugou_source.CFG["kugou_token"] = token
    reset_vip()
    app.invalidate_vip_cache()
    return clk, old_tok


def restore(old_tok):
    kugou_source._client = _ORIG_CLIENT
    kugou_source.time = _ORIG_KUGOU_TIME
    app.time = _ORIG_APP_TIME
    kugou_source.CFG["kugou_token"] = old_tok
    app.invalidate_vip_cache()


def vip_body(items, status=1, error_code=0):
    return {"status": status, "error_code": error_code, "errmsg": "",
            "data": {"busi_vip": items,
                     # 旧值：普通 VIP，故意放个 2020 年的，解析必须忽略
                     "vip_end_time": "2020-01-01 00:00:00",
                     "m_end_time": "2020-01-01 00:00:00"}}


def concept(end, is_vip=1, busi_type="concept"):
    it = {"busi_type": busi_type, "is_vip": is_vip}
    if end is not None:
        it["vip_end_time"] = end
    return it


def _fetch(body, now=NOW, **kw):
    clk, old = with_upstream(payload=body, **kw)
    try:
        return run(kugou_source.fetch_vip_days(now=now))
    finally:
        restore(old)


def _parse(items, now=NOW, **kw):
    return _fetch(vip_body(items), now=now, **kw)


def _assert_unavail(r):
    assert r["ok"] is False and r["state"] == "unavailable", r
    assert r["days_left"] is None, r
    assert r.get("detail"), r


def _assert_none(r):
    assert r["ok"] is True and r["state"] == "none", r
    assert r["days_left"] is None, r


# ---------------------------------------------------------------- A. 解析/状态

def t01():
    r = _parse([concept("2027-04-14 20:13:22"), concept("2027-04-15 20:13:22")])
    assert r["ok"] is True and r["state"] == "active", r
    assert r["days_left"] == 115, r  # ceil(114.x)
    assert "vip_end_time" not in r, r


def t02():
    # 混入非 concept 条目（vip/svip/tvip），只认 concept
    r = _parse([
        concept("2028-01-01 00:00:00", busi_type="vip"),
        concept("2028-06-01 00:00:00", busi_type="svip"),
        concept("2028-12-01 00:00:00", busi_type="tvip"),
        concept("2027-04-15 20:13:22"),
    ])
    assert r["ok"] is True and r["state"] == "active", r
    assert r["days_left"] == 115, r


def t03():
    # 只有非 concept → none
    r = _parse([
        concept("2028-01-01 00:00:00", busi_type="vip"),
        concept("2028-01-01 00:00:00", busi_type="svip"),
        concept("2028-01-01 00:00:00", busi_type="tvip"),
    ])
    _assert_none(r)


def t04():
    # 空 busi_vip → none
    _assert_none(_parse([]))


def t05():
    # 缺 vip_end_time → unavailable
    _assert_unavail(_parse([{"busi_type": "concept", "is_vip": 1}]))


def t06():
    # 坏时间格式 → unavailable
    _assert_unavail(_parse([concept("2027/04/15")]))


def t07():
    # status=0 → unavailable
    _assert_unavail(_fetch(vip_body([concept("2027-04-15 20:13:22")], status=0)))


def t08():
    # 超时 → unavailable，detail 不泄漏 token
    clk, old = with_upstream(exc=TimeoutError("timeout"))
    try:
        r = run(kugou_source.fetch_vip_days(now=NOW))
    finally:
        restore(old)
    _assert_unavail(r)
    assert TOKEN not in json.dumps(r), "detail 泄漏 token"


def t09():
    # 无 token → unavailable 且零请求
    clk, old = with_upstream(token="")
    try:
        r = run(kugou_source.fetch_vip_days(now=NOW))
        n = len(CALLS)
    finally:
        restore(old)
    _assert_unavail(r)
    assert "token" not in r["detail"].lower() or "no token" in r["detail"].lower(), r
    assert n == 0, f"无 token 不该打上游，实际 {n} 次"


def t10():
    # 非 JSON → unavailable
    clk, old = with_upstream(bad_json=True)
    try:
        r = run(kugou_source.fetch_vip_days(now=NOW))
    finally:
        restore(old)
    _assert_unavail(r)


def t11():
    # 请求路径与超时：GET /user/vip/detail，10s
    clk, old = with_upstream(payload=vip_body([concept("2027-04-15 20:13:22")]))
    try:
        run(kugou_source.fetch_vip_days(now=NOW))
    finally:
        restore(old)
    assert len(CALLS) == 1, CALLS
    args, kw = CALLS[0]
    assert args[0] == "/user/vip/detail", args
    assert float(kw.get("timeout", 0)) == 10.0, kw


def t12():
    # HTTP != 200 → unavailable
    _assert_unavail(_parse([concept("2027-04-15 20:13:22")], status_code=500))


def t13():
    # error_code 非 0/None → unavailable
    _assert_unavail(_fetch(vip_body([concept("2027-04-15 20:13:22")], error_code=1234)))


def t14():
    # data 缺失 → unavailable
    _assert_unavail(_fetch({"status": 1, "error_code": 0}))


def t15():
    # busi_vip 缺失 → unavailable
    _assert_unavail(_fetch({"status": 1, "error_code": 0, "data": {}}))


def t16():
    # busi_vip 非 list → unavailable
    _assert_unavail(_fetch({"status": 1, "error_code": 0, "data": {"busi_vip": {}}}))


def t17():
    # concept 缺 is_vip → unavailable
    _assert_unavail(_parse([{"busi_type": "concept",
                             "vip_end_time": "2027-04-15 20:13:22"}]))


def t18():
    # concept is_vip 非数字 → unavailable
    _assert_unavail(_parse([concept("2027-04-15 20:13:22", is_vip="abc")]))
    _assert_unavail(_parse([concept("2027-04-15 20:13:22", is_vip=None)]))


# ---------------------------------------------------------------- B. 天数

def t19():
    # 114 天
    r = _parse([concept("2027-04-15 10:00:00")])
    assert r["state"] == "active" and r["days_left"] == 114, r


def t20():
    # today：本地当天任意时刻（23:59:59 / 10:30 / 刚好 now）都是 today
    for end in ("2026-12-22 23:59:59", "2026-12-22 10:30:00", "2026-12-22 10:00:00"):
        r = _parse([concept(end)])
        assert r["state"] == "today" and r["days_left"] == 0, (end, r)
    # end < now → expired
    r = _parse([concept("2026-12-22 09:59:59")])
    assert r["state"] == "expired" and r["days_left"] == 0, r


def t21():
    # is_vip=1 且 end 过去 → expired
    r = _parse([concept("2026-12-22 09:59:59", is_vip=1)])
    assert r["state"] == "expired" and r["days_left"] == 0, r


def t22():
    # is_vip=0 且 end 过去 → expired
    r = _parse([concept("2026-12-22 09:59:59", is_vip=0)])
    assert r["state"] == "expired" and r["days_left"] == 0, r


def t23():
    # is_vip=0 且 end 未来 → none
    _assert_none(_parse([concept("2027-04-15 20:13:22", is_vip=0)]))


def t24():
    # active + expired 混合 → 取活跃条目
    r = _parse([concept("2026-01-01 00:00:00"), concept("2027-04-15 20:13:22")])
    assert r["state"] == "active" and r["days_left"] == 115, r


def t25():
    # 两条活跃取最晚：is_vip=1 的晚者 2028 生效
    r = _parse([concept("2027-04-15 20:13:22"), concept("2028-04-15 20:13:22")])
    assert r["state"] == "active" and r["days_left"] == 481, r  # ceil(480.x)


def t26():
    # is_vip=0 的未来 end 与 is_vip=1 的 today 混合：仍有活跃概念版 → today
    # 优先级：is_vip=1 且 end>=now 的最晚条目优先于 is_vip=0 的未来日期
    # （本例 2028 is_vip=0 + 今天 is_vip=1 → today，is_vip=0 的未来日期不参与 active/today）
    r = _parse([concept("2028-04-15 20:13:22", is_vip=0),
                concept("2026-12-22 23:59:59", is_vip=1)])
    assert r["state"] == "today" and r["days_left"] == 0, r


def t27():
    # 最晚 end 已过 → expired（即使另一条更早的 future？不可能，future>past；
    # 这里验证「最晚<now」判定不被 is_vip 干扰）
    r = _parse([concept("2026-01-01 00:00:00", is_vip=0),
                concept("2026-02-01 00:00:00", is_vip=1)])
    assert r["state"] == "expired" and r["days_left"] == 0, r


# ---------------------------------------------------------------- C. 路由

def _asgi(headers=None):
    hdrs = dict(headers or {})
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                             base_url="http://test", headers=hdrs)


def _get_route(payload=None, exc=None, path="/_ext/kugou/vip", headers=None, bad_json=False):
    async def inner():
        async with _asgi(headers) as c:
            return await c.get(path)
    clk, old = with_upstream(payload=payload, exc=exc, bad_json=bad_json)
    try:
        kugou_source.time = app.time = _Clock()
        r = run(inner())
        return r, clk
    finally:
        restore(old)


def t28():
    r, clk = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] is True and d["state"] == "active", d
    assert isinstance(d["days_left"], int) and d["days_left"] > 0, d
    assert set(d) == {"ok", "state", "days_left"}, d


def t29():
    # 两次调用只打上游一次（600s 缓存）
    async def inner():
        async with _asgi() as c:
            a = await c.get("/_ext/kugou/vip")
            b = await c.get("/_ext/kugou/vip")
            return a, b
    clk, old = with_upstream(payload=vip_body([concept("2027-04-15 20:13:22")]))
    try:
        kugou_source.time = app.time = _Clock()
        a, b = run(inner())
        n = len(CALLS)
    finally:
        restore(old)
    assert a.status_code == 200 and b.status_code == 200
    assert n == 1, f"上游请求数 {n} 期望 1"


def t30():
    # 失败缓存 60s 内只打一次；61s 后重取
    async def inner():
        async with _asgi() as c:
            a = await c.get("/_ext/kugou/vip")
            b = await c.get("/_ext/kugou/vip")
            return a, b
    clk, old = with_upstream(exc=RuntimeError("boom"))
    try:
        c2 = _Clock()
        kugou_source.time = app.time = c2
        a, b = run(inner())
        n1 = len(CALLS)
        c2.advance(61)
        run(inner())
        n2 = len(CALLS)
    finally:
        restore(old)
    da = a.json()
    assert da["ok"] is False and da["state"] == "unavailable", da
    assert da["days_left"] is None and set(da) == {"ok", "state", "days_left"}, da
    assert n1 == 1, f"失败缓存期内请求数 {n1} 期望 1"
    assert n2 == 2, f"失败缓存过期后请求数 {n2} 期望 2"


def t31():
    # 空 busi_vip → 路由 ok/state=none
    d = _get_route(payload=vip_body([]))[0].json()
    assert d == {"ok": True, "state": "none", "days_left": None}, d


def t32():
    # 响应体不含 token / Authorization / vip_end_time
    r = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]))[0]
    raw = r.text
    assert TOKEN not in raw and "token" not in raw.lower(), raw
    assert "authorization" not in raw.lower(), raw
    assert "vip_end_time" not in raw, raw
    r2 = _get_route(payload=vip_body([]))[0]
    assert TOKEN not in r2.text and "token" not in r2.text.lower(), r2.text
    assert "vip_end_time" not in r2.text, r2.text


def t33():
    # 跨站 Origin → 403 cross_site_rejected
    r, _ = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]),
                      headers={"Origin": "https://evil.example"})
    assert r.status_code == 403, (r.status_code, r.text)
    d = r.json()
    assert d["code"] == "cross_site_rejected" and d["status"] == "error", d
    assert d["message"] == "拒绝跨站来源的读取请求", d
    assert len(CALLS) == 0, f"跨站请求不该打上游，实际 {len(CALLS)} 次"


def t34():
    # 无 Origin（ASGI 默认 Host）→ 200
    r, _ = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]))
    assert r.status_code == 200 and r.json()["state"] == "active", r.text


def t35():
    # 网关别名同源/跨站行为一致
    r, _ = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]),
                      path="/app/fnmusic_kugou_pro/_ext/kugou/vip")
    assert r.status_code == 200 and r.json()["state"] == "active", r.text
    r2, _ = _get_route(payload=vip_body([concept("2027-04-15 20:13:22")]),
                       path="/app/fnmusic_kugou_pro/_ext/kugou/vip",
                       headers={"Origin": "https://evil.example"})
    assert r2.status_code == 403 and r2.json()["code"] == "cross_site_rejected", r2.text


# ---------------------------------------------------------------- D. 静态 settings.html

def _html():
    return (PKG / "app" / "web" / "settings.html").read_text(encoding="utf-8")


def _js_fn(html, name):
    """粗略截取 function/async function <name>(...){...} 体（到下一个 "}\n" 处）。"""
    m = re.search(r"(?:async\s+)?function\s+" + re.escape(name) + r"\s*\(", html)
    assert m, f"缺函数 {name}"
    start = m.start()
    end = html.find("\n", start)
    # loadLogin/loadKugouVip 是单行函数
    return html[start:end]


def t36():
    html = _html()
    m = re.search(r'<div class="row"[^>]*id="kugouVipRow"[^>]*>.*?</div>', html, re.S)
    assert m, "缺 kugouVipRow 行"
    row = m.group(0)
    assert "display:none" in row.replace(" ", ""), row
    assert "<span class=\"k\">概念版会员</span>" in row, row
    assert 'id="kugouVipLine"></span>' in row, f"右侧应初始为空: {row}"
    # 行内文字不得含「概念版会员：」前缀
    assert "概念版会员：" not in row, row


def t37():
    html = _html()
    assert "loadKugouVip" in html, "缺 loadKugouVip"
    assert "kugou/vip" in html
    for txt in ("剩余 ", " 天", "今天到期", "已过期", "读取失败"):
        assert txt in html, f"缺文案 {txt}"
    # 文案不得再带「概念版会员：」前缀
    assert "概念版会员：" not in html, "settings.html 仍有「概念版会员：」前缀"
    # 无轮询
    assert "setInterval" not in html, "不应添加 setInterval 轮询"
    assert not re.search(r"KugouVip.*setInterval|setInterval[\s\S]{0,200}KugouVip", html), "VIP 轮询"


def t38():
    html = _html()
    fn = _js_fn(html, "loadKugouVip")
    # active 文案严格 `剩余 X 天`（不带前缀）
    assert "'剩余 '+d.days_left+' 天'" in fn, fn
    assert "today" in fn and "今天到期" in fn, fn
    assert "expired" in fn and "已过期" in fn, fn
    assert "读取失败" in fn, fn
    assert "概念版会员：" not in fn, fn
    # none → 隐藏整行（走 showKugouVipRow(false)）；unavailable/异常 → 显示读取失败并显示行
    assert "'none'" in fn and "showKugouVipRow(false)" in fn, fn
    assert fn.count("showKugouVipRow(true)") >= 2, fn


def t39():
    html = _html()
    fn = _js_fn(html, "loadLogin")
    # 登录态门控：只有 logged_in 才调用 loadKugouVip，否则隐藏行
    assert "loadKugouVip" in fn, fn
    assert "logged_in" in fn and fn.index("logged_in") < fn.index("loadKugouVip"), fn
    # 门控：只有 logged_in 分支调用；token_invalid/未登录分支都在它之后
    assert fn.index("loadKugouVip") < fn.index("token_invalid"), fn
    # 行隐藏走统一函数（同一稳定选择器）
    assert "showKugouVipRow(false)" in fn, fn
    row_fn = _js_fn(html, "showKugouVipRow")
    assert "kugouVipRow" in row_fn and "display" in row_fn, row_fn


def t40():
    html = _html()
    fn = _js_fn(html, "loadAll")
    assert "loadKugouVip" not in fn, f"loadAll 不应单独调用 loadKugouVip: {fn}"


def t41():
    # 后端源码：不读青龙、不写线上 .env
    src = (PKG / "app" / "proxy" / "kugou_source.py").read_text(encoding="utf-8")
    app_src = (PKG / "app" / "proxy" / "app.py").read_text(encoding="utf-8")
    for s in (src, app_src):
        assert "QL_DIR" not in s and "青龙" not in s, "不应引入青龙依赖"
    assert "vip_end_time" not in re.search(
        r"def _vip_payload[\s\S]*?\n\n\n", app_src).group(0), "_vip_payload 不应输出 vip_end_time"


for name, fn in [
    ("A01 两条 concept 取最晚", t01),
    ("A02 忽略非 concept（vip/svip/tvip）", t02),
    ("A03 只有非 concept → none", t03),
    ("A04 空 busi_vip → none", t04),
    ("A05 缺 vip_end_time → unavailable", t05),
    ("A06 时间格式坏 → unavailable", t06),
    ("A07 status=0 → unavailable", t07),
    ("A08 超时 → unavailable（不泄漏 token）", t08),
    ("A09 无 token → unavailable 且零请求", t09),
    ("A10 非 JSON → unavailable", t10),
    ("A11 请求 /user/vip/detail，超时 10s", t11),
    ("A12 HTTP 500 → unavailable", t12),
    ("A13 error_code 非 0 → unavailable", t13),
    ("A14 data 缺失 → unavailable", t14),
    ("A15 busi_vip 缺失 → unavailable", t15),
    ("A16 busi_vip 非 list → unavailable", t16),
    ("A17 concept 缺 is_vip → unavailable", t17),
    ("A18 concept is_vip 非数字 → unavailable", t18),
    ("B01 114 天 → active/114", t19),
    ("B02 today 任意时刻；end<now expired", t20),
    ("B03 is_vip=1 且过去 → expired", t21),
    ("B04 is_vip=0 且过去 → expired", t22),
    ("B05 is_vip=0 且未来 → none", t23),
    ("B06 active + expired 混合 → active", t24),
    ("B07 两条活跃取最晚", t25),
    ("B08 is_vip=0 未来 + is_vip=1 today → today", t26),
    ("B09 最晚 end 已过 → expired", t27),
    ("C01 路由 active 输出（仅 ok/state/days_left）", t28),
    ("C02 两次调用只打上游一次", t29),
    ("C03 失败缓存 60s/61s", t30),
    ("C04 空 busi_vip 路由输出 none", t31),
    ("C05 响应体不含 token/Authorization/vip_end_time", t32),
    ("C06 跨站 Origin → 403 cross_site_rejected", t33),
    ("C07 无 Origin → 200", t34),
    ("C08 网关别名同源/跨站", t35),
    ("D01 行初始 display:none、标签、右侧空", t36),
    ("D02 文案与无轮询", t37),
    ("D03 loadKugouVip 文案/隐藏逻辑", t38),
    ("D04 loadLogin 门控登录态", t39),
    ("D05 loadAll 不单独调用 loadKugouVip", t40),
    ("D06 不读青龙/不输出 vip_end_time", t41),
]:
    case(name, fn)

print(f"\n结果：{len(PASS)} 通过 / {len(FAIL)} 失败")
if FAIL:
    print("失败原文：")
    for n, e in FAIL:
        print(f"  - {n}: {e}")
sys.exit(1 if FAIL else 0)
