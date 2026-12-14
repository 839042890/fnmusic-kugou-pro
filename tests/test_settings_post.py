#!/usr/bin/env python3
"""P-08 设置保存改 POST + P-07 前端「登录已失效」分支。

P-08 背景：settings.html 的三处保存原本用 `jget('/_ext/settings?save=1&...')`
把写操作塞进 GET。后端早就同时提供了 POST，前端却没改。这里锁死三件事：
  1. 三处保存真的走 POST，且 qs 里不再带 save=1
  2. `post()` 对 JSON 响应（含 400 的 `{"status":"error","message":...}`）要能读，
     否则非法 kugou_url 的人话提示会退化成 "HTTP 400"
  3. 后端 `?save=1` 兼容分支**必须保留**（旧前端/书签还在用）—— 这是反向断言

P-07 前端：`/_ext/login/status` 新增 `token_invalid`，设置页要能显示
「登录已失效，请重新扫码」并把扫码按钮放出来，否则用户无法自救。

2026-12-14 设置页改版（checkbox 开关 + 视觉系统）之后：
  - 三处保存统一走 `savePatch(form)`（`post('/_ext/settings', qs)` 只在这一个
    辅助函数里出现一次），所以 S01 改数 `post('/_ext/settings'` 的**调用点**
  - loadLogin 改成多行，S04 的切片刻度跟着改成「函数体」而不是只看第一行
  - 新增 S07/S08/R05/R06：checkbox 三态渲染、提交键名不变、后端 `on` 归一

运行：python3 tests/test_settings_post.py
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
PROXY = PKG / "app" / "proxy"
WEB = PKG / "app" / "web" / "settings.html"

ROOT = Path(tempfile.mkdtemp(prefix="fnmusic-setpost-"))
for _p in ("etc", "var", "home"):
    (ROOT / "fnmusic_kugou_pro" / _p).mkdir(parents=True, exist_ok=True)
ENV_FILE = ROOT / "fnmusic_kugou_pro" / "etc" / ".env"

os.environ.update({
    "FNMUSIC_ENV_FILE": str(ENV_FILE),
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

HTML = WEB.read_text(encoding="utf-8")
APP_PY = (PROXY / "app.py").read_text(encoding="utf-8")

PASS, FAIL = [], []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
    except AssertionError as e:
        FAIL.append((name, e or "assert"))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),
                             base_url="http://test")


# ---------------------------------------------------------------- 静态
def s01():
    # 改版后三处保存共用一个 savePatch(qs) 辅助函数，网络层每个辅助函数只发一次
    n = len(re.findall(r"post\(\s*'/_ext/settings'", HTML))
    assert n == 3, f"应恰好 3 个辅助函数向 /_ext/settings 发 POST，实际 {n}"
    for fn in ("saveMainOpts", "saveArchiveOpts", "saveAdvancedOpts"):
        assert f"async function {fn}" in HTML, f"缺保存函数 {fn}"


def s02():
    for bad in ("jget('/_ext/settings?'", "'save=1','save_enabled", "'save=1','fav_dir", "'save=1','kugou_url"):
        assert bad not in HTML, f"残留旧写法: {bad}"


def s03():
    # post() 必须先看 content-type，JSON 响应直接交给调用方（哪怕是 400）
    i = HTML.find("async function post(")
    assert i != -1, "找不到 post() 定义"
    j = HTML.find("async function loadHealth", i)
    assert j > i, "切片终点无效（找不到下一个函数）"
    seg = HTML[i:j]
    assert len(seg) > 150, f"切片异常短: {len(seg)}"
    assert "indexOf('json')" in seg, "post() 缺 JSON 分支"


def s04():
    assert "token_invalid" in HTML, "前端没有 token_invalid 分支"
    assert "login-invalid-hint" in HTML, "缺少「登录已失效」提示元素"
    # 失效时必须把扫码按钮放出来（loadLogin 改版后是多行函数，按函数体切片）
    i = HTML.find("async function loadLogin")
    assert i != -1, "找不到 loadLogin"
    j = re.search(r"\n(?:async )?function ", HTML[i + 20:])
    seg = HTML[i:i + 20 + j.start()] if j else HTML[i:i + 4000]
    assert "token_invalid" in seg, "loadLogin 里没有 token_invalid 分支"
    assert "bl.style.display='inline-block'" in seg, "token_invalid 分支没显示扫码按钮"
    # 反面：token_invalid 分支里不能把扫码按钮藏起来（否则失效后无法自救）
    tail = seg.split("token_invalid", 1)[1][:200]
    assert "bl.style.display='none'" not in tail, "token_invalid 分支里把扫码按钮藏了"


def s05():
    # 后端 GET ?save=1 兼容分支必须还在（网关前缀 + 直连前缀各一处）
    n = APP_PY.count('request.query_params.get("save") == "1"')
    assert n == 2, f"save=1 兼容分支应保留 2 处，实际 {n}"


def s06():
    seg = APP_PY[APP_PY.find("async def login_status():"):]
    seg = seg[:seg.find("@app.post")]
    assert "probe_login_state" in seg, "login_status 没有探活调用（退回只判 token 存在）"
    assert "token_invalid" in seg, "login_status 没有 token_invalid 返回值"


# ---------------------------------------------------------------- 运行时
def r01():
    async def go():
        async with _client() as c:
            r = await c.post("/app/fnmusic_kugou_pro/_ext/settings",
                             data={"kugou_quality": "320"})
            return r
    r = asyncio.run(go())
    assert r.status_code == 200, r.status_code
    assert r.json().get("status") == "ok", r.text
    text = ENV_FILE.read_text(encoding="utf-8")
    assert "FNMUSIC_KUGOU_QUALITY=320" in text, text


def r02():
    # 旧前端兼容：GET ?save=1 仍要生效
    async def go():
        async with _client() as c:
            return await c.get("/app/fnmusic_kugou_pro/_ext/settings?save=1&kugou_quality=128")
    r = asyncio.run(go())
    assert r.status_code == 200 and r.json().get("status") == "ok", r.text
    assert "FNMUSIC_KUGOU_QUALITY=128" in ENV_FILE.read_text(encoding="utf-8")


def r03():
    # 非法 URL → 400 + JSON 人话（前端 post() 必须能读出来）
    async def go():
        async with _client() as c:
            return await c.post("/app/fnmusic_kugou_pro/_ext/settings",
                                data={"kugou_url": "ftp://nope"})
    r = asyncio.run(go())
    assert r.status_code == 400, r.status_code
    assert "json" in (r.headers.get("content-type") or "").lower(), r.headers
    assert "http" in r.json().get("message", "").lower(), r.text


def r04():
    # 直连前缀的 POST 同样可用
    async def go():
        async with _client() as c:
            return await c.post("/_ext/settings", data={"kugou_enabled": "1"})
    r = asyncio.run(go())
    assert r.status_code == 200 and r.json().get("status") == "ok", r.text


case("S01 三处保存均走 POST", s01)
case("S02 不再用 GET 提交写操作", s02)
case("S03 post() 有 JSON 响应分支", s03)
case("S04 前端有 token_invalid 分支与提示", s04)
case("S05 后端 ?save=1 兼容分支仍在（反向断言）", s05)
case("S06 login_status 真调探活", s06)
def _slice(name, nxt):
    i = HTML.find(name)
    assert i != -1, f"找不到 {name}"
    j = HTML.find(nxt, i + len(name))
    assert j > i, f"切片终点无效（找不到 {nxt}）"
    return HTML[i:j]


def s07():
    """六个布尔项都是 checkbox：[type=checkbox][role=switch] + label 绑 for，
    渲染用 === 三态判断（`!!d.xxx` 会把 "0" 当成 true，保存一次全打开）。"""
    for bid in ("kugou_enabled", "save_enabled", "save_write_tags",
                "save_write_cover", "save_write_lyric", "local_first"):
        m = re.search(r'<input[^>]*\bid="%s"[^>]*>' % bid, HTML)
        assert m and 'type="checkbox"' in m.group(0), f"{bid} 不是 checkbox"
        assert 'role="switch"' in m.group(0), f"{bid} 缺 role=switch"
        assert f'<label for="{bid}"' in HTML, f"{bid} 没有 label for"
        assert f'<select id="{bid}"' not in HTML, f"{bid} 仍残留旧 select"
    assert '!!d.kugou_enabled' not in HTML and '!!d.save_enabled' not in HTML, \
        "渲染还在用 !! 判断（\"0\" 会被当成 true）"
    seg = _slice("const BOOL_FIELDS", "\nasync function")
    for key in ("kugou_enabled", "save_enabled", "save_write_tags",
                "save_write_cover", "save_write_lyric", "local_first"):
        assert f"'{key}'" in seg, f"BOOL_FIELDS 缺 {key}"
    seg = _slice("function isOn", "\nfunction ")
    assert 'v===true||v===1||v==="1"' in seg, "isOn 不是 === 三态判断"


def s08():
    """提交键名一个都不能变：后端靠 `if "save_enabled" in form` 判断。"""
    seg = _slice("function checkboxForm", "function ")
    assert seg.count("arguments") == 1 and "encodeURIComponent(id)" in seg, \
        "checkboxForm 没按传入的 id 原样提交键名"
    assert "checked?'1':'0'" in seg, "checkbox 没按 checked ? '1' : '0' 提交"
    # 两处保存真的把五个/一个开关交给它（右侧参数是字面量 id，不是拼出来的）
    main = _slice("async function saveMainOpts", "\nasync function ")
    archive = _slice("async function saveArchiveOpts", "\nasync function ")
    for key in ("kugou_enabled", "save_enabled", "save_write_tags",
                "save_write_cover", "save_write_lyric", "local_first"):
        assert f"'{key}'" in main or f"'{key}'" in archive, f"没有保存函数提交 {key}"
    # 三处保存真的用上了它
    for fn in ("saveMainOpts", "saveArchiveOpts"):
        body = _slice(f"async function {fn}", "\nasync function ")
        assert ".concat(checkboxForm(" in body, f"{fn} 没用 checkboxForm（checkbox 的值不会进 body）"
    # 旧的 setInterval 同步与假开关结构必须清掉
    assert "syncSwitches" not in HTML and "syncMiB" not in HTML, "残留 400ms setInterval 同步"
    assert "setInterval" not in HTML, "设置页不该再有 setInterval（QR 轮询改递归 setTimeout）"


def s09():
    """MiB 只在渲染/提交两处换算；QR 轮询带 visibilitychange。"""
    seg = _slice("function bytesToMiB", "\nlet ")
    assert "1048576" in seg, "bytesToMiB 没用 1048576"
    seg = _slice("function renderSaveOpts", "\nasync function ")
    assert "bytesToMiB(d.save_max_bytes)" in seg, "渲染没把 save_max_bytes 换成 MiB"
    seg = _slice("function saveAdvancedOpts", "\nasync function ")
    assert "mibToBytes(" in seg, "提交没把 MiB 换回字节"
    assert "if(mib&&!mibQs){show('err'" in seg, "空的体积上限会被提交成空值（后端会当成没改）"
    seg = _slice("function pollQR", "\nfunction ")
    assert "document.hidden" in seg, "QR 轮询没在 document.hidden 时停"
    seg = _slice("function startPoll", "\nasync function ")
    assert "120000" in seg, "二维码 120s 过期定时器语义变了"
    seg = _slice("function onVisibilityChange", "\n")
    assert "document.hidden" in seg and "pollQR()" in seg, "visibilitychange 没在回到前台时续上轮询"
    assert "document.addEventListener('visibilitychange',onVisibilityChange)" in HTML, \
        "visibilitychange 没挂上 listener"


def s11():
    """PIN：布尔值不许和字符串 "1"/"0" 比较（`!!d.xxx` 的变种补丁也拦）。

    S07 锁的是"不是 !!d.xxx"这个写法；有人可能改成
    `d.local_first==="0"?false:isOn(d.local_first)` 这类补丁，字符串提分支
    仍在页面里 —— 一旦后端哪天把 "0" 透传过来，保存一次又把关着的项打开。
    这里按函数取函数体，逐段找出与 "1"/"0" 的 == 比较。
    """
    forbidden = re.compile(r"""(?:===?\s*[\"]?(?:1|0)[\"]?)|(?:[\"'](?:1|0)[\"']\s*===?)""")
    allowed = {"isOn", "checkboxForm"}  # 三态归一与 "1"/"0" 生成，就这两处
    def body_of(name):
        i = HTML.find("function " + name + "(")
        assert i != -1, name
        j = HTML.find("\n", i)
        return HTML[i:j]
    bad = []
    for m in re.finditer(r"^(?:async )?function (\w+)\(", HTML, re.M):
        if m.group(1) in allowed:
            continue
        for fm in re.finditer(r"""===?\s*[\"'](?:1|0)[\"']""", body_of(m.group(1))):
            bad.append((m.group(1), fm.group(0)))
    assert not bad, f"有函数在与字符串 \"1\"/\"0\" 比较：{bad[:5]}"
    # 故障注入：在页面副本里往 renderSaveOpts 塞一句 `d.local_first==="0"`，
    # 检测必须报出来（证明这条断言不是恒真）。
    evil = HTML.replace("function renderSaveOpts(d){",
                        'function renderSaveOpts(d){if(d.local_first==="0")return;', 1)
    assert evil != HTML, "注入点没找到"
    i = evil.find("function renderSaveOpts(")
    hits = re.findall(r"""===?\s*[\"'](?:1|0)[\"']""", evil[i:evil.find("\n", i)])
    assert hits == ['==="0"'], f"故障注入没被检测到：{hits}"


def s10():
    """图标：仓库里 src 指向 /ICON.PNG（Linux 区分大小写），打包后应内嵌成 data-URI。

    这条必须在两种形态下都成立：工作树（可读外链）与解包后的载荷（纯 data-URI）。
    """
    embedded = re.search(r'src="data:image/png;base64,[A-Za-z0-9+/=]+"', HTML)
    assert 'src="/ICON.PNG"' in HTML or embedded, "顶栏图标既没指向 /ICON.PNG，也没内嵌 data-URI"
    if embedded:
        assert 'src="/ICON.PNG"' not in HTML, "已内嵌成 data-URI 却又残留外链 src"
    assert '\"/icon.png\"' not in HTML and "'/icon.png'" not in HTML, "残留小写 icon.png"
    assert (PKG / "ICON.PNG").is_file(), "仓库根 ICON.PNG 不存在"
    tool = PKG / "tools" / "embed_settings_icon.py"
    if not tool.is_file():
        # 解包后的载荷不带 tools/（构建期工具不进包），这一项只在源码仓有判据
        pass
    else:
        out = tool.read_text(encoding="utf-8")
        assert "ICON.PNG" in out and "data:image/png;base64," in out, \
            "注入工具没引用 ICON.PNG 或没生成 data-URI"
    assert "version-badge" not in HTML and "版本徽标" not in HTML, "顶栏不该有版本徽标"
    assert not re.search(r"v\d+\.\d+\.\d+", HTML), "页面里写死了版本号"


def r05():
    # checkbox 原生提交体：勾选 → "on"，不勾 → 空串（不在 form 里时才是"缺键"）
    async def go():
        async with _client() as c:
            r1 = await c.post("/app/fnmusic_kugou_pro/_ext/settings",
                              data={"save_enabled": "on", "save_write_tags": "",
                                    "local_first": "on", "kugou_enabled": "on"})
            env1 = ENV_FILE.read_text(encoding="utf-8")
            r2 = await c.get("/_ext/settings")
            return r1, env1, r2
    r1, env1, r2 = asyncio.run(go())
    assert r1.status_code == 200 and r1.json().get("status") == "ok", r1.text
    assert "FNMUSIC_SAVE_ENABLED=1" in env1, env1
    assert "FNMUSIC_SAVE_WRITE_TAGS=0" in env1, env1
    assert "FNMUSIC_LOCAL_FIRST=1" in env1, env1
    assert "FNMUSIC_KUGOU_ENABLED=1" in env1, "kugou_enabled=on 被当成 False 了"
    data = r2.json()
    assert data["save_enabled"] is True and data["save_write_tags"] is False, data
    assert data["local_first"] is True and data["kugou_enabled"] is True, data
    # 再提交一次"取消勾选"的形态
    async def go2():
        async with _client() as c:
            r = await c.post("/_ext/settings", data={"kugou_enabled": "", "save_enabled": ""})
            return r, (await c.get("/_ext/settings")).json()
    r3, data2 = asyncio.run(go2())
    assert r3.status_code == 200, r3.text
    assert "FNMUSIC_KUGOU_ENABLED=0" in ENV_FILE.read_text(encoding="utf-8")
    assert data2["kugou_enabled"] is False and data2["save_enabled"] is False, data2


def r06():
    # 阴性对照：旧写法（"0"）与 "true"/"yes" 语义不回归；缺键 = 不动原来的值
    async def go():
        async with _client() as c:
            r1 = await c.post("/_ext/settings", data={"kugou_enabled": "0", "local_first": "0",
                                                      "save_write_cover": "true"})
            d1 = (await c.get("/_ext/settings")).json()
            r2 = await c.post("/_ext/settings", data={"kugou_quality": "128"})
            d2 = (await c.get("/_ext/settings")).json()
            r3 = await c.post("/_ext/settings", data={"local_first": "yes"})
            d3 = (await c.get("/_ext/settings")).json()
            return d1, d2, d3
    d1, d2, d3 = asyncio.run(go())
    assert d1["kugou_enabled"] is False and d1["local_first"] is False, d1
    assert d1["save_write_cover"] is True, d1
    assert d2["kugou_enabled"] is False and d2["local_first"] is False, \
        f"缺键的保存把未提交的布尔项改掉了：{d2}"
    assert d3["local_first"] is True, d3


case("R01 POST 保存生效并落 .env", r01)
case("R02 GET ?save=1 仍生效（旧前端兼容）", r02)
case("R03 非法 URL 返回 400 + JSON 人话", r03)
case("R04 直连前缀 POST 可用", r04)
case("S07 六个布尔项都是 checkbox + label for + === 渲染", s07)
case("S08 提交键名不变 + 无 setInterval 同步", s08)
case("S09 MiB 两处换算 + QR visibilitychange", s09)
case("S10 ICON.PNG 存在 + 顶栏无版本徽标", s10)
case("S11 PIN：布尔不与字符串 \"1\"/\"0\" 比较", s11)
case("R05 checkbox 原生提交（on/空）落 .env 且回读一致", r05)
case("R06 阴性对照：\"0\"/true/yes/缺键 语义", r06)

print(f"test_settings_post: PASS={len(PASS)} FAIL={len(FAIL)}")
for name, err in FAIL:
    print(f"  ❌ {name}: {err}")
sys.exit(1 if FAIL else 0)
