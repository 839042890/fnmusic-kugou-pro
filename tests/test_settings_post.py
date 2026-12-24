#!/usr/bin/env python3
"""P-08 设置保存改 POST + P-07 前端「登录已失效」分支。

P-08 背景：settings.html 的三处保存原本用 `jget('/_ext/settings?save=1&...')`
把写操作塞进 GET。后端早就同时提供了 POST，前端却没改。这里锁死三件事：
  1. 三处保存真的走 POST，且 qs 里不再带 save=1
  2. `post()` 对 JSON 响应（含 400 的 `{"status":"error","message":...}`）要能读，
     否则非法 kugou_url 的人话提示会退化成 "HTTP 400"
  3. 后端 GET `?save=1` 兼容写入分支已移除（P-31，1.3.9）：GET 返回 405 且不写 .env，写入只走 POST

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
    # P-31：GET ?save=1 不再有写入分支；两条 GET 路由都显式返回 405
    for fn in ("get_settings_gateway", "get_settings"):
        i = APP_PY.find(f"async def {fn}(request: Request):")
        assert i != -1, f"找不到 {fn}"
        j = APP_PY.find("@app.", i + 10)
        seg = APP_PY[i:j if j > i else i + 800]
        assert "save" in seg and "status_code=405" in seg, f"{fn} 缺 GET ?save=1 的 405 拒绝"
        assert 'headers={"Allow": "POST"}' in seg, f"{fn} 的 405 缺 Allow: POST"
        assert "_save_settings_impl" not in seg, f"{fn} 仍可能写配置"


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
    # P-31：GET ?save=1 已移除：网关别名与直连前缀均 405，且不写 .env
    before = ENV_FILE.read_text(encoding="utf-8")
    async def go():
        async with _client() as c:
            r1 = await c.get("/app/fnmusic_kugou_pro/_ext/settings?save=1&kugou_quality=128")
            r2 = await c.get("/_ext/settings?save=1&kugou_quality=128")
            return r1, r2
    r1, r2 = asyncio.run(go())
    for r in (r1, r2):
        assert r.status_code == 405, f"{r.status_code}: {r.text}"
        assert r.headers.get("allow") == "POST", r.headers
        assert r.json().get("status") == "error", r.text
    assert ENV_FILE.read_text(encoding="utf-8") == before, "GET ?save=1 不应写入 .env"
    assert "FNMUSIC_KUGOU_QUALITY=128" not in before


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


# ---------------------------------------------------- 1.3.7：fav_dir 原值
def f01():
    """1.3.7 ②：GET /_ext/settings 的 fav_dir = .env 原值，effective = 实际路径。

    阴性对照（其它目录键行为不变）也在这里：save_dir 在 .env 为空时返回 ""。
    """
    ENV_FILE.write_text(
        "FNMUSIC_FAV_DIR=\n"
        "FNMUSIC_SAVE_DIR=\n",
        encoding="utf-8",
    )

    def get_settings():
        async def go():
            async with _client() as c:
                return await c.get("/app/fnmusic_kugou_pro/_ext/settings")
        return asyncio.run(go())

    r = get_settings()
    d = r.json()
    assert d["fav_dir"] == "", f"fav_dir 应返回 .env 原值（空），实际 {d['fav_dir']!r}"
    assert d["fav_dir_effective"], f"fav_dir_effective 不能为空：{d['fav_dir_effective']!r}"
    assert d["fav_dir_effective"].endswith("online_favorites"), d["fav_dir_effective"]
    assert d["save_dir"] == "", f"save_dir 行为不应改变：{d['save_dir']!r}"
    # 阴性对照：显式值仍原样返回
    ENV_FILE.write_text("FNMUSIC_FAV_DIR=/vol1/music/my_favs\n", encoding="utf-8")
    import importlib
    importlib.reload(app)
    d2 = get_settings().json()
    assert d2["fav_dir"] == "/vol1/music/my_favs", d2["fav_dir"]
    assert d2["fav_dir_effective"] == "/vol1/music/my_favs", d2["fav_dir_effective"]


def f02():
    """1.3.7 ②：保存空值 = 本次不改；.env 仍为空，收藏仍读默认目录。"""
    ENV_FILE.write_text("FNMUSIC_FAV_DIR=\n", encoding="utf-8")
    default_dir = os.path.join(os.environ["FNMUSIC_PKG_HOME_DIR"], "online_favorites")

    async def go():
        async with _client() as c:
            r1 = await c.post("/app/fnmusic_kugou_pro/_ext/settings", data={"fav_dir": ""})
            d1 = (await c.get("/app/fnmusic_kugou_pro/_ext/settings")).json()
            path = app.user_fav_path("someuser")
            # 前端发的是 encodeURIComponent(trim) 后的值：用户只敲空格时就是 ""
            r2 = await c.post("/app/fnmusic_kugou_pro/_ext/settings", data={"fav_dir": "   "})
            d2 = (await c.get("/app/fnmusic_kugou_pro/_ext/settings")).json()
            return r1, d1, path, r2, d2

    r1, d1, path, r2, d2 = asyncio.run(go())
    assert r1.status_code == 200 and r1.json().get("status") == "ok", r1.text
    env_text = ENV_FILE.read_text(encoding="utf-8")
    assert "FNMUSIC_FAV_DIR=\n" in env_text or env_text.rstrip().endswith("FNMUSIC_FAV_DIR="), env_text
    assert d1["fav_dir"] == "", f"保存空值后 fav_dir 原值仍应为空：{d1['fav_dir']!r}"
    assert d1["fav_dir_effective"] == default_dir, d1["fav_dir_effective"]
    assert path == os.path.join(default_dir, "someuser.json"), path
    assert r2.status_code == 200, r2.text
    assert d2["fav_dir"] == "" and d2["fav_dir_effective"] == default_dir, d2


def f03():
    """1.3.7 ②/⑤：页面空输入框 + 默认目录 placeholder；hint 与「去重索引」同写法。"""
    _i = HTML.find('id="fav_dir"')
    _i = HTML.rfind("<div", 0, _i)  # 从 field 起点切，避免命中 JS renderSaveOpts
    seg = HTML[_i:HTML.find("</div></div>", _i)]
    assert 'placeholder="留空 = 使用默认目录"' in seg, seg
    assert "/vol1/@apphome/" not in seg, seg
    assert "document.getElementById('fav_dir').value=d.fav_dir||'';" in HTML, \
        "fav_dir 输入框没有渲染 d.fav_dir（原值）"
    # 与「边播边存」的 hint 同一写法：默认值提示 + 留空含义
    for token in ("默认目录", "留空", "当前实际位置"):
        assert token in seg, f"在线收藏目录 hint 缺「{token}」：{seg}"
    # 阴性对照：save_dir / save_marker_dir 的 placeholder 不被顺手改掉
    assert 'placeholder="留空 = 使用飞牛曲库目录"' in HTML
    assert 'placeholder="留空 = 跟随落盘目录（推荐）"' in HTML


case("S01 三处保存均走 POST", s01)
case("S02 不再用 GET 提交写操作", s02)
case("S03 post() 有 JSON 响应分支", s03)
case("S04 前端有 token_invalid 分支与提示", s04)
case("S05 后端 GET ?save=1 写入分支已移除（两条 GET 均 405）", s05)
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


def f04():
    """1.3.7 ②/⑤：结构守卫。1.3.6 改版多了两处会改变 DOM 结构的瑕疵：

    · 没有 `<form>` 却写了一个 `</form>`；
    · 「登录与配置文件」卡片少一个 `</div>`，`<div class="c">` 跟着不闭合。
    这里锁住“改成正确结构”，并留一条反向断言防止它们被顺手写回。
    """
    import re as _re

    def card_balance(t):
        body = t[t.index("<body>"):t.index("<script>")]
        starts = [m.start() for m in _re.finditer(r'<div class="card"', body)] + [len(body)]
        out = []
        for a, b in zip(starts, starts[1:]):
            seg = body[a:b]
            out.append(len(_re.findall(r"<div\b", seg)) - seg.count("</div>"))
        return out

    assert "<form" not in HTML and "</form>" not in HTML, "页面没有 <form>，不该有 </form>"
    bal = card_balance(HTML)
    assert len(bal) == 7, f"卡片数量变了：{len(bal)}"
    # 前 6 张各自闭合；最后一张多出的 -1 = 外层 `<div class="c">` 的 `</div>`
    # （文件末尾应当是「tab-3 的 </div> + .c 的 </div>」共两个）
    assert bal == [0, 0, 0, 0, 0, 0, -1], f"卡片结构不对：{bal}"
    body_end = HTML.index("<script>")
    tail = HTML[HTML.rindex('data-tab-card="tab-3"', 0, body_end):body_end]
    assert tail.rstrip().endswith("</div>\n</div>"), f"文件末尾不是两个 </div>：{tail[-80:]!r}"


def f05():
    """1.3.7 ②/⑤：真实 DOM 验收（本机有 headless chromium 才跑，否则显式 SKIP）。

    静态 grep 看不到浏览器怎么解析 DOM，而这段真出过事：页面没有 `<form>`，
    多一个 `</form>` 就让浏览器把 `<div class="field" id="fav_dir">` 从第 2 个
    卡片里摘出去。这里用真浏览器加载设置页，断言修好后的位置与 placeholder。
    """
    import glob
    import subprocess as sp

    cands = ([os.environ["FNMUSIC_CHROME"]] if os.environ.get("FNMUSIC_CHROME") else []) \
        + sorted(glob.glob(os.path.expanduser(
            "~/.cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/"
            "chrome-headless-shell")))
    exe = next((c for c in cands if c and os.access(c, os.X_OK)), None)
    if not exe:
        print("  SKIP  f05：本机没有 headless chromium（可设 FNMUSIC_CHROME=/path/to/chrome 补跑）")
        return
    try:
        r = sp.run([exe, "--no-sandbox", "--headless", "--disable-gpu",
                    "--virtual-time-budget=3000", "--dump-dom", "file://" + str(WEB)],
                   capture_output=True, text=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        raise AssertionError(f"headless chromium 启动失败：{e}") from e
    dom = r.stdout
    assert dom, f"headless chromium 无输出：{r.stderr[-500:]}"
    assert dom.count('id="fav_dir"') == 1, "DOM 里 fav_dir 输入框数量不对"
    i_card2 = dom.find('data-tab-card="tab-2"')
    i_card3 = dom.find('data-tab-card="tab-3"')
    i_fav = dom.find('id="fav_dir"')
    assert -1 not in (i_card2, i_card3, i_fav), "DOM 里找不到分页卡片或 fav_dir"
    assert i_card2 < i_fav < i_card3, "DOM 里在线收藏目录不在第 2 个分页卡片内"
    seg = dom[dom.rfind("<div", 0, i_fav):i_fav + 500]
    assert 'placeholder="留空 = 使用默认目录"' in seg, seg
    assert "/vol1/@apphome/" not in seg, seg
    for token in ("留空", "默认", "当前实际位置"):
        assert token in seg, f"hint 缺「{token}」：{seg}"


case("F04 卡片结构收支对平（1.3.6 的 </form> + 缺 </div> 已修）", f04)
case("F05 真实 DOM：收藏输入框在第 2 分页卡片内 + 默认 placeholder", f05)
def f06():
    """1.3.7 ⑦：用 HTMLParser 做栈检查。括号账面平了也可能错位
    （补在 body 上的多余 `</div>` 会被浏览器当成游离标签丢掉，
    外面看起来"平衡"，DOM 里却是另一个形状）。

    要求：unclosed == []，且没有任何"碰到不该碰的闭合标签"的 mismatch。
    """
    from html.parser import HTMLParser

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
            "link", "meta", "param", "source", "track", "wbr"}

    class StackCheck(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack = []
            self.mismatch = []
            self._seen_body = False
            self.body_close_seen = False
            self._in_script = False

        def _start(self, tag, attrs):
            if tag == "body":
                self._seen_body = True
                return
            if tag in VOID or not self._seen_body:
                return
            self.stack.append(tag)

        def handle_starttag(self, tag, attrs):
            self._start(tag, attrs)

        def handle_startendtag(self, tag, attrs):
            self._start(tag, attrs)
            if tag not in VOID and self.stack and self.stack[-1] == tag:
                self.stack.pop()

        def handle_endtag(self, tag):
            if tag == "body":
                self.body_close_seen = True
                return
            if tag in VOID or not self._seen_body or self._in_script:
                return
            if self.body_close_seen:
                self.stack.append(f"</{tag}> after </body>")
                return
            if not self.stack:
                self.mismatch.append(f"</{tag}> with empty stack")
                return
            if self.stack[-1] != tag:
                self.mismatch.append(
                    f"</{tag}> but top is <{self.stack[-1]}> (stack={self.stack[-5:]})")
                if tag in self.stack:
                    while self.stack and self.stack.pop() != tag:
                        pass
                return
            self.stack.pop()

    body = HTML[HTML.index("<body>"):HTML.index("<script>")]
    # 只检查 </body> 之前的结构（HTMLParser 不会对 script 内的文本做标签解析，
    # 末尾的 </body></html> 是页面合法收尾，不在栈检查范围内）
    end = HTML.index("</body>")
    p = StackCheck()
    p.feed(HTML[:end])
    p.close()
    assert "<form" not in HTML and "</form>" not in HTML, "仍有 <form>/</form>"
    assert not p.mismatch, f"mismatch：{p.mismatch}"
    assert not p.stack, f"unclosed：{p.stack}"
    # 最外层只有一个 .c，包住全部 7 张卡片
    assert body.count('<div class="c">') == 1, "最外层 .c 不是恰好一个"
    assert body.count('<div class="card"') == 7, "卡片数不是 7"


case("F06 HTMLParser 栈检查：unclosed=[] 且无 mismatch", f06)
def f07():
    """1.3.7 ⑦：fav_dir 的 hint 必须单层。

    1.3.6 补丁写成 <div class=hint>…<div class=hint>…</div></div>，
    两层提示框套在一起，样式/aria 都乱；且 placeholder / hint 里硬编码
    /vol1/@apphome/… 路径，换机器就错。改为：placeholder 只写语义，
    实际路径由 JS 填进 <code id=fav-dir-eff>。
    """
    i = HTML.find('id="fav_dir"')
    start = HTML.rfind('<div class="field"', 0, i)
    end = HTML.find('<div class="field"', i)
    field = HTML[start:end]
    assert field.count('class="hint"') == 1, f"fav_dir 字段里 hint 不是单层：{field}"
    assert 'placeholder="留空 = 使用默认目录"' in field, field
    assert "/vol1/@apphome/" not in field, f"fav_dir 字段仍硬编码默认路径：{field}"
    assert '<code id="fav-dir-eff">' in field, "缺 <code id=fav-dir-eff>"
    assert "当前实际位置" in field, "hint 没说明「当前实际位置」"
    assert "document.getElementById('fav-dir-eff').textContent=d.fav_dir_effective||'未知';" in HTML


case("F07 fav_dir hint 单层 + placeholder 不硬编码路径", f07)
case("R01 POST 保存生效并落 .env", r01)
case("R02 GET ?save=1 已移除：405 且不写 .env", r02)
case("R03 非法 URL 返回 400 + JSON 人话", r03)
case("R04 直连前缀 POST 可用", r04)
case("S07 六个布尔项都是 checkbox + label for + === 渲染", s07)
case("S08 提交键名不变 + 无 setInterval 同步", s08)
case("S09 MiB 两处换算 + QR visibilitychange", s09)
case("S10 ICON.PNG 存在 + 顶栏无版本徽标", s10)
case("S11 PIN：布尔不与字符串 \"1\"/\"0\" 比较", s11)
case("R05 checkbox 原生提交（on/空）落 .env 且回读一致", r05)
case("R06 阴性对照：\"0\"/true/yes/缺键 语义", r06)
case("F01 fav_dir 返回 .env 原值、effective 为实际路径", f01)
case("F02 保存空 fav_dir：.env 仍空、仍读默认目录", f02)
def f08():
    """1.3.7 ②：fav_dir 前后带空白时，生效路径与实际读写路径一致。

    _sanitize_env_value 会 strip；写盘后的 .env 是干净值，但内存里的
    CONF["fav_dir"] 若拿未 strip 的原串，马上生效的收藏读写会落到
    " /vol1/... " 这种带空格的目录上（重启后又变成干净值）—— 同一份设置
    两套结果。这里锁住"保存后立即读写 = 重启后读写"。
    """
    ENV_FILE.write_text("FNMUSIC_FAV_DIR=\n", encoding="utf-8")
    import importlib
    importlib.reload(app)

    async def go():
        async with _client() as c:
            r = await c.post("/app/fnmusic_kugou_pro/_ext/settings",
                             data={"fav_dir": "  /vol1/music/favs  "})
            return r

    r = asyncio.run(go())
    assert r.status_code == 200 and r.json().get("status") == "ok", r.text
    env_text = ENV_FILE.read_text(encoding="utf-8")
    assert "FNMUSIC_FAV_DIR=/vol1/music/favs\n" in env_text, env_text
    assert app.CONF["fav_dir"] == "/vol1/music/favs", app.CONF["fav_dir"]
    assert app.CONF["fav_dir_raw"] == "/vol1/music/favs", app.CONF["fav_dir_raw"]
    assert app.user_fav_path("u") == "/vol1/music/favs/u.json", app.user_fav_path("u")
    importlib.reload(app)
    assert app.CONF["fav_dir"] == "/vol1/music/favs", app.CONF["fav_dir"]


case("F08 fav_dir 带空白：保存后即生效的路径与重启后一致", f08)
case("F03 页面空框 + 默认目录 placeholder + hint 同写法", f03)


def f09():
    """P-33（1.3.9）：保存即热生效，旧的「重启扩展应用」过时文案已全部移除。

    保存请求会立即更新内存 CONF，且 README 写「保存即生效（无需重启）」；
    这里锁住前端提示与后端返回消息都不再要求用户重启。
    """
    # 旧固定说法用拼接构造，避免本断言自身干扰全仓 grep 残留检查
    old_phrases = ("保存后" + "需重启扩展应用生效", "请重启" + "扩展应用生效",
                   "保存后" + "请重启", "改完" + "需重启", "保存后" + "重启扩展才生效")
    for bad in old_phrases:
        assert bad not in HTML, f"前端残留旧文案：{bad}"
        assert bad not in APP_PY, f"后端残留旧文案：{bad}"
    assert HTML.count("保存后立即生效，无需重启扩展应用。") >= 2, \
        f"前端应有音源配置/进阶设置两处「保存后立即生效」提示，实际 {HTML.count('保存后立即生效，无需重启扩展应用。')}"
    assert "配置已保存并立即生效" in APP_PY, "后端保存消息未改为已生效"
    assert "保存后生效" in HTML, "未配置地址的提示仍应说明保存后生效"


case("F09 保存即生效文案（P-33）", f09)

print(f"test_settings_post: PASS={len(PASS)} FAIL={len(FAIL)}")
for name, err in FAIL:
    print(f"  ❌ {name}: {err}")
sys.exit(1 if FAIL else 0)
