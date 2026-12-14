#!/usr/bin/env python3
"""构建期图标内嵌：tools/embed_settings_icon.py
运行：python3 tests/test_embed_settings_icon.py
"""
import base64
import re
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
TOOL = PKG / "tools" / "embed_settings_icon.py"
if not TOOL.is_file():
    # 解包后的载荷不带 tools/（构建期工具不进包）；本测试只在源码仓跑
    print("test_embed_settings_icon: SKIP（无 tools/，解包载荷里不适用）")
    sys.exit(0)
sys.path.insert(0, str(PKG / "tools"))
import embed_settings_icon as emb  # noqa: E402

PASS, FAIL = [], []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
    except AssertionError as e:
        FAIL.append((name, e or "assert"))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))


HTML = (PKG / "app" / "web" / "settings.html").read_text(encoding="utf-8")
ICON = (PKG / "ICON.PNG").read_bytes()


def c01():
    assert 'src="/ICON.PNG"' in HTML, "仓库里的设置页应保留可读的 src"
    assert 'src="/icon.png"' not in HTML, "小写路径在 Linux 上必 404"


def c02():
    out, n = emb.embed(HTML, ICON)
    assert n == 1, n
    assert 'src="/ICON.PNG"' not in out, "原 src 没被替换"
    want = 'src="' + emb.DATA_PREFIX + base64.b64encode(ICON).decode("ascii") + '"'
    assert want in out, "data-URI 与 ICON.PNG 内容不一致"
    assert out.replace(want, 'src="/ICON.PNG"') == HTML, "除了图标 src 之外内容被改了"


def c03():
    # 阴性对照：没改坏 → 不重复内嵌；只有 src 改动；其余标签不动
    once, _ = emb.embed(HTML, ICON)
    i = once.find('src="data:image/png;base64,')
    once = once[:i] + 'src="/ICON.PNG"' + once[once.find('"', i + 26) + 1:]
    assert once == HTML
    assert re.search(r'<img class="brand-icon"[^>]*>', once)


def c04():
    # 幂等：cli 对已是 data-URI 的文件再跑一次不重复注入
    with tempfile.TemporaryDirectory() as td:
        page = Path(td) / "settings.html"
        page.write_text(HTML, encoding="utf-8")
        rc1 = emb.main(["x", str(page), str(PKG / "ICON.PNG")])
        rc2 = emb.main(["x", str(page), str(PKG / "ICON.PNG")])
        txt = page.read_text(encoding="utf-8")
        assert rc1 == 0 and rc2 == 0
        assert txt.count("data:image/png;base64,") == 1


def c05():
    # 缺文件/重复 src 必须报错（别静默打个碎图包）
    with tempfile.TemporaryDirectory() as td:
        page = Path(td) / "s.html"
        page.write_text(HTML.replace('src="/ICON.PNG"', 'src="/nothere.png"'),
                        encoding="utf-8")
        assert emb.main(["x", str(page), str(PKG / "ICON.PNG")]) == 1
        page.write_text(HTML + HTML[HTML.find('<img class="brand-icon"'):][:60],
                        encoding="utf-8")
        assert emb.main(["x", str(page), str(PKG / "ICON.PNG")]) == 1


case("E01 仓库页保留 /ICON.PNG，无小写路径", c01)
case("E02 内嵌后 data-URI 与 ICON.PNG 字节一致，其余内容不变", c02)
case("E03 阴性对照：还原后与原页逐字节相同", c03)
case("E04 CLI 幂等", c04)
case("E05 缺 src / 重复 src → 退出码 1", c05)

print(f"test_embed_settings_icon: PASS={len(PASS)} FAIL={len(FAIL)}")
for name, err in FAIL:
    print(f"  ❌ {name}: {err}")
sys.exit(1 if FAIL else 0)
