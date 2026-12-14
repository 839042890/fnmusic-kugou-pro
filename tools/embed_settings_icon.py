#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""把 ICON.PNG 内嵌进设置页顶栏图标（只改输入文件，返回是否发生替换）。

背景：扩展服务只把 `web/settings.html` 作为 HTML 直接返回（没有静态文件路由），
所以页面里 `<img src="/ICON.PNG">` 在运行时取不到文件（Linux 区分大小写，
即使有路由，小写 `/icon.png` 也必 404）。最稳妥的做法是构建时把图标内嵌成
data-URI —— 页面零外部请求，深浅色下都不会碎图。

仓库里保留 `src="/ICON.PNG"` 可读形态；打包时对本文件的**输入**（暂存副本）做替换，
不要直接在仓库里跑（否则工作区里出现一大段 base64，diff 没法审）。

用法（打包脚本里调用）：
    python3 tools/embed_settings_icon.py <settings.html> [ICON.PNG]
"""
from __future__ import annotations

import base64
import re
import sys
from pathlib import Path

SRC_TOKEN = 'src="/ICON.PNG"'
DATA_PREFIX = "data:image/png;base64,"


def embed(html: str, png_bytes: bytes) -> tuple[str, int]:
    data_uri = DATA_PREFIX + base64.b64encode(png_bytes).decode("ascii")
    return html.replace(SRC_TOKEN, f'src="{data_uri}"'), html.count(SRC_TOKEN)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    page = Path(argv[1])
    icon = Path(argv[2]) if len(argv) > 2 else page.parents[2] / "ICON.PNG"
    if not page.is_file():
        print(f"❌ 找不到设置页 {page}", file=sys.stderr)
        return 1
    if not icon.is_file():
        print(f"❌ 找不到图标 {icon}", file=sys.stderr)
        return 1
    html = page.read_text(encoding="utf-8")
    if DATA_PREFIX in html:
        print(f"图标已是内嵌 data-URI，跳过：{page}")
        return 0
    out, n = embed(html, icon.read_bytes())
    if n != 1:
        print(f"❌ 页面里 {SRC_TOKEN} 出现 {n} 次（应为 1）", file=sys.stderr)
        return 1
    page.write_text(out, encoding="utf-8")
    if not re.search(r'src="data:image/png;base64,[A-Za-z0-9+/=]+"', out):
        print("❌ 替换结果里没有找到 data-URI", file=sys.stderr)
        return 1
    print(f"已内嵌图标：{icon.name}（{icon.stat().st_size} B）→ {page}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
