#!/usr/bin/env python3
"""1.3.6 任务 1：搜索默认上限 480 → 150，且只改这一处。

验收：
  t01  未设置 FNMUSIC_KUGOU_SEARCH_LIMIT → CONF["kugou_search_limit"] == 150
  t02  显式 FNMUSIC_KUGOU_SEARCH_LIMIT=480 → 仍为 480（显式配置优先）
  t03  kugou_meta_limit 仍为 500，未被波及
  t04  红线：除 254 行外，app.py 其余 480 一处不动（按工单给的 21 行逐一核对）
  t05  任务 2 兼容性：老 .env 里的 FNMUSIC_KUGOU_URL 仍生效；没有该键 → 空串

每个场景都在独立子进程里导入 app，避免模块级 CONF 只算一次。
运行：python3 tests/test_search_default_limit.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
PKG = HERE.parent
PROXY = PKG / "app" / "proxy"
APP_PY = PROXY / "app.py"

PASS, FAIL = [], []


def case(name, fn):
    try:
        fn()
        PASS.append(name)
    except AssertionError as e:
        FAIL.append((name, str(e) or "assert"))
    except Exception as e:  # noqa: BLE001
        FAIL.append((name, f"{type(e).__name__}: {e}"))


_ROOT = Path(tempfile.mkdtemp(prefix="fnmusic-sdlim-"))
for _p in ("etc", "var", "home"):
    (_ROOT / "fnmusic_kugou_pro" / _p).mkdir(parents=True, exist_ok=True)

_CHILD = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import app
print("@@RESULT@@" + json.dumps({
    "search_limit": app.CONF["kugou_search_limit"],
    "meta_limit": app.CONF["kugou_meta_limit"],
    "url": app.CONF["kugou_url"],
}))
"""


def conf_with(**extra: str) -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("FNMUSIC_") and k not in ("TRIM_PKGETC", "TRIM_PKGVAR", "TRIM_PKGHOME")}
    env.update({
        "FNMUSIC_ENV_FILE": str(_ROOT / "absent.env"),
        "FNMUSIC_ETC_DIR": str(_ROOT / "fnmusic_kugou_pro" / "etc"),
        "FNMUSIC_VAR_DIR": str(_ROOT / "fnmusic_kugou_pro" / "var"),
        "FNMUSIC_PKG_HOME_DIR": str(_ROOT / "fnmusic_kugou_pro" / "home"),
        "FNMUSIC_MUSIC_DB": str(_ROOT / "absent.db"),
        "FNMUSIC_UPSTREAM_SOCK": str(_ROOT / "no-upstream.socket"),
    })
    env.update(extra)
    r = subprocess.run([sys.executable, "-c", _CHILD, str(PROXY)], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, f"子进程导入 app 失败 rc={r.returncode}: {r.stderr[-800:]}"
    line = next((ln for ln in r.stdout.splitlines() if ln.startswith("@@RESULT@@")), "")
    assert line, f"子进程没有输出结果: {r.stdout[-400:]} {r.stderr[-400:]}"
    return json.loads(line[len("@@RESULT@@"):])


def t01():
    d = conf_with()
    assert d["search_limit"] == 150, f"默认 kugou_search_limit={d['search_limit']}，应为 150"


def t02():
    d = conf_with(FNMUSIC_KUGOU_SEARCH_LIMIT="480")
    assert d["search_limit"] == 480, f"显式 480 时 kugou_search_limit={d['search_limit']}"


def t03():
    d = conf_with()
    assert d["meta_limit"] == 500, f"kugou_meta_limit={d['meta_limit']}，应为 500"
    d2 = conf_with(FNMUSIC_KUGOU_SEARCH_LIMIT="480")
    assert d2["meta_limit"] == 500, f"显式 480 时 kugou_meta_limit={d2['meta_limit']}，应为 500"


# 工单红线：除 254 行外，app.py 其余 480 一处不动。行号会因本次新增函数而漂移，
# 所以逐行内容以基线 commit edd05ef 的 app.py 为准，按「基线行内容」在本文件里找。
_REDLINE_LINES = [249, 253, 2376, 4528, 4535, 4536, 4542, 4608, 4612, 4732,
                  5999, 6003, 6006, 6014, 6227, 6228, 6235, 7942, 7943, 7945]
_BASE_REV = "edd05ef"


def _git_show(rev: str, path: str) -> list[str]:
    r = subprocess.run(["git", "show", f"{rev}:{path}"], cwd=PKG,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, f"git show {rev}:{path} 失败: {r.stderr[-400:]}"
    return r.stdout.splitlines()


def t05():
    """任务 2 兼容性：老用户 .env 里有 FNMUSIC_KUGOU_URL 的，升级后读取仍生效。"""
    env_file = _ROOT / "legacy.env"
    env_file.write_text("FNMUSIC_KUGOU_URL=http://192.168.1.10:8899\n", encoding="utf-8")
    d = conf_with(FNMUSIC_ENV_FILE=str(env_file))
    assert d["url"] == "http://192.168.1.10:8899", f"老 .env 没生效: {d['url']!r}"
    d2 = conf_with()
    assert d2["url"] == "", f"没有该键时应为空串（未配置），实际 {d2['url']!r}"
    d3 = conf_with(FNMUSIC_KUGOU_URL="http://10.0.0.9:8899")
    assert d3["url"] == "http://10.0.0.9:8899", d3


def t04():
    base = _git_show(_BASE_REV, "app/proxy/app.py")
    now = APP_PY.read_text(encoding="utf-8").splitlines()
    now_480 = [ln for ln in now if "480" in ln]
    base_480 = [ln for ln in base if "480" in ln]
    assert len(base_480) == 21, f"基线含 480 的行数为 {len(base_480)}，应为 21"
    for n in _REDLINE_LINES:
        assert "480" in base[n - 1], f"基线第 {n} 行不含 480：{base[n - 1]!r}"
    redline = [base[n - 1] for n in _REDLINE_LINES]
    kept = [ln for ln in redline if ln != base[253]]
    missing = [ln for ln in kept if ln not in now_480]
    assert not missing, f"这些红线行被改动/删除了: {missing[:3]}"
    expected_new = base[253].replace("480", "150")
    assert expected_new in now, f"254 行没有改为 150: {expected_new!r}"
    assert sorted(now_480) == sorted(kept), \
        f"含 480 的行与基线不一致（多出或少了）: {[ln for ln in now_480 if ln not in kept]}"


print("test_search_default_limit")
case("t01 未设置时 kugou_search_limit=150", t01)
case("t02 显式 480 时仍为 480", t02)
case("t03 kugou_meta_limit 仍为 500", t03)
case("t04 其余 480 一处不动（21 行红线）", t04)
case("t05 老 .env 的 URL 仍生效；无键 → 空串", t05)

print(f"test_search_default_limit: PASS={len(PASS)} FAIL={len(FAIL)}")
for name in PASS:
    print(f"  PASS  {name}")
for name, err in FAIL:
    print(f"  FAIL  {name}: {err}")
sys.exit(1 if FAIL else 0)
