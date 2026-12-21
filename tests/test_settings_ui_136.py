#!/usr/bin/env python3
"""1.3.6 任务 2/5/6/7 前端静态断言（没有浏览器可用，纯读源码）。

设置页 app/web/settings.html：
  s01  空地址 renderSettings fallback 为空串（不再回落到 8899）
  s02  带「测试连接」按钮，onclick=testKugouUrl，调 GET /_ext/probe?url=
  s03  唯一 statusText() 实现：upstream 与 kugou 两个徽标都走它，没有第二套分支
  s04  unconfigured → warn/未配置；http_5xx → 异常（HTTP N）；upstream 不再直接显示英文值
  s05  三态文案（连不上 / 不像 KuGouMusicApi / 连接正常）
  s06  保存后后台探测一次（saveMainOpts → probeAfterSave），只提示不阻断
  s07  未配置地址警告（kugou-enabled-warn），只提示不禁止保存
  s08  API 前缀取到 /app/<app>（/app/<app>/settings 下不会拼成 .../settings/_ext）
  s09  unconfigured 探测结果也要有可见文案（不能空字符串）

向导 wizard/ui/index.html：
  w01  kugou_url 输入框没有 value，只有 placeholder 示例
  w02  DEFAULTS.FNMUSIC_KUGOU_URL 为 ''
  w03  音质默认 high（selected 从 128 移到 high），DEFAULTS 仍是 'high'
  w04  新 hint 文案；向导页不出现任何网络探测代码

运行：python3 tests/test_settings_ui_136.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
HTML = (PKG / "app" / "web" / "settings.html").read_text(encoding="utf-8")
WIZ = (PKG / "wizard" / "ui" / "index.html").read_text(encoding="utf-8")

PASS, FAIL = [], []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
    except AssertionError as e:
        FAIL.append((name, str(e) or "assert"))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))


def s01():
    assert "d.kugou_url||''" in HTML, "renderSettings 的 kugou_url fallback 不是空串"
    assert "d.kugou_url||'http://127.0.0.1:8899'" not in HTML, "仍在上游回落 8899"
    assert 'placeholder="http://127.0.0.1:8899"' in HTML, "示例只应留在 placeholder"


def s02():
    assert 'id="btn-test-url"' in HTML and 'onclick="testKugouUrl()"' in HTML, "缺「测试连接」按钮"
    assert "jget('/_ext/probe?url='+encodeURIComponent(u))" in HTML, "按钮没有调 /_ext/probe?url="


def s03():
    assert HTML.count("function statusText(v)") == 1, "statusText() 不是唯一实现"
    i = HTML.index("async function loadHealth")
    seg = HTML[i:HTML.index("\n// 「未配置地址」", i)]
    assert "applyBadge('upstream',d.upstream)" in seg, "upstream 徽标没走 statusText"
    assert "applyBadge('kugou',d.kugou)" in seg, "kugou 徽标没走 statusText"
    for bad in ("up.textContent=d.upstream", "d.upstream==='ok'", "d.kugou==='disabled'"):
        assert bad not in HTML, f"残留另一套徽标分支: {bad}"


def s04():
    i = HTML.index("function statusText(v)")
    seg = HTML[i:HTML.index("\n}", i) + 2]
    assert "if(v==='unconfigured') return ['warn','未配置']" in seg, "unconfigured 映射不对"
    assert "const m=/^http_(\\d+)$/.exec(v||'')" in seg, "http_N 映射缺失"
    assert "return ['off','异常（HTTP '+m[1]+'）']" in seg, "http_N 文案不对"
    assert "if(v==='disabled') return ['warn','已关闭']" in seg
    assert "return ['off','未知']" in seg


def s05():
    for frag in ("连不上。检查容器是否在跑、端口是否正确、地址是否该用 NAS 局域网 IP（容器网络）",
                 "这个地址有服务，但不像 KuGouMusicApi（常见原因：端口被别的服务占用）",
                 "连接正常"):
        assert frag in HTML, f"缺三态文案：{frag}"


def s06():
    i = HTML.index("async function probeAfterSave")
    seg = HTML[i:HTML.index("\n", HTML.index("}", i))]
    assert "jget('/_ext/probe')" in seg, "保存后探测没有用当前配置地址"
    i = HTML.index("async function saveMainOpts")
    seg = HTML[i:HTML.index("\n", i)]
    assert "'btn-save-main',probeAfterSave)" in seg, "保存后没有触发 probeAfterSave"
    assert "return;" not in seg, "保存流程被探测阻断"


def s07():
    assert 'id="kugou-enabled-warn"' in HTML and "未配置地址" in HTML, "缺未配置地址警告"
    i = HTML.index("function renderKugouUrlState")
    seg = HTML[i:HTML.index("\n}", i) + 2]
    assert "empty&&on&&on.checked" in seg, "警告条件不是「未配置 + 开关开着」"
    i = HTML.index("async function saveMainOpts")
    body = HTML[i:HTML.index("\n", i)]
    assert "savePatch(" in body, f"saveMainOpts 切片异常: {body[:120]}"
    head = body[:body.index("savePatch(")]
    for bad in ("return;", ".disabled", "kugou-enabled-warn"):
        assert bad not in head, f"保存流程里有阻断点: {bad}"


def s08():
    assert "const API=location.pathname.replace(/\\/(settings\\/?)?$/,'')" in HTML, \
        "API 前缀没有去掉 /settings 尾段"
    assert "const API=location.pathname.replace(/\\/$/,'');" not in HTML, "仍是只去尾斜杠的旧写法"


def s09():
    i = HTML.index("function probeText(d)")
    seg = HTML[i:HTML.index("\n}", i) + 2]
    m = re.search(r"d.state==='unconfigured'\) return \['([a-z]*)','([^']+)'\]", seg)
    assert m, "缺 unconfigured 分支"
    assert m.group(2).strip(), "unconfigured 文案不能为空"
    assert m.group(1) in ("err", "warn"), f"unconfigured 提示级别 {m.group(1)!r} 不够显眼"


def w01():
    m = re.search(r"<input id=\"kugou_url\"[^>]*>", WIZ)
    assert m, "向导页找不到 kugou_url 输入框"
    assert "value=" not in m.group(0), f"向导页 kugou_url 仍带 value: {m.group(0)}"
    assert 'placeholder="http://127.0.0.1:8899"' in m.group(0), "示例应在 placeholder"


def w02():
    assert "FNMUSIC_KUGOU_URL: ''," in WIZ, "DEFAULTS.FNMUSIC_KUGOU_URL 不是空串"
    assert "FNMUSIC_KUGOU_URL: 'http://127.0.0.1:8899'" not in WIZ


def w03():
    assert '<option value="high" selected>high（最高）</option>' in WIZ, "high 不是默认选中"
    assert 'value="128" selected' not in WIZ, "128 仍是默认选中"
    assert "FNMUSIC_KUGOU_QUALITY: 'high'" in WIZ, "DEFAULTS 音质不是 high"


def w04():
    assert ("填写你实际部署的 KuGouMusicApi 地址，例如 http://192.168.1.10:8899；"
            "装好后可在扩展设置页一键测试连接") in WIZ, "向导页 hint 文案不对"
    # 向导只允许读/写自身配置的两个接口；不能出现任何地址探测
    assert re.findall(r"fetch\(\s*'([^']+)'", WIZ) == ["/wizard/api/load", "/wizard/api/submit"], \
        "向导页 fetch 目标只有 load/submit（没有地址探测）"
    for bad in ("/_ext/probe", "XMLHttpRequest", "testKugouUrl"):
        assert bad not in WIZ, f"向导页出现了网络探测代码: {bad}"


print("test_settings_ui_136")
case("s01 空地址 fallback 为空串", s01)
case("s02 测试连接按钮走 /_ext/probe", s02)
case("s03 statusText 唯一实现，两徽标共用", s03)
case("s04 unconfigured / http_N 映射", s04)
case("s05 三态文案", s05)
case("s06 保存后探测只提示不阻断", s06)
case("s07 未配置地址警告", s07)
case("s08 API 前缀不含 /settings", s08)
case("s09 unconfigured 有可见文案", s09)
case("w01 向导 kugou_url 无 value", w01)
case("w02 向导 DEFAULTS.URL 为空", w02)
case("w03 向导音质默认 high", w03)
case("w04 向导 hint 文案，无探测代码", w04)

print(f"test_settings_ui_136: PASS={len(PASS)} FAIL={len(FAIL)}")
for name in PASS:
    print(f"  PASS  {name}")
for name, err in FAIL:
    print(f"  FAIL  {name}: {err}")
sys.exit(1 if FAIL else 0)
