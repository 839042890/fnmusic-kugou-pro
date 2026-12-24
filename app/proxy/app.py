# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 ai2ku (https://github.com/ai2ku/)
# Copyright (C) 2026 星痕在此 (fnmusic_kugou_pro 独立维护；修改自 ai2ku/fnos-music-ext-kugou-fpk)
#
# 本程序是自由软件：你可以按照 GNU 通用公共许可证（第 2 版或更高版本）
# 的条件重新发布和/或修改它。完整许可证见仓库根目录 LICENSE 文件。

"""fnmusic-pro 拦截代理 (FastAPI + httpx).

功能：
1. 通用透传：所有非拦截路径原样转发到 trim-music unix socket
2. 搜索合并：GET /music/api/v1/search/track* （兼容 q/keyword，并行酷狗源）
3. 在线播放：stream + HLS 兜底 + transcode 空操作 + tee 缓存回放（音频与歌词 sidecar）
4. 在线元数据/歌词/封面
5. GET /_ext/healthz
"""
from __future__ import annotations

import asyncio
import copy
import glob
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncGenerator, Awaitable, Callable, Coroutine
from urllib.parse import quote, urlencode, parse_qs, unquote, urlparse, urlsplit
from uuid import uuid4
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse, HTMLResponse

logger = logging.getLogger("fnmusic_proxy")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

_HOME = os.environ.get(
    "FNMUSIC_HOME_DIR", "/var/apps/fnmusic_kugou_pro/target/app/home"
)
_APP_MODE = os.environ.get("FNMUSIC_APP_MODE", "").strip().lower()

# 应用名：飞牛持久目录的路径里一定含它，用来校验 TRIM_* 变量归属。
# 必须在 _pkg_dir() 之前定义 —— _pkg_dir 内部要引用它做归属校验。
_APP_NAME = "fnmusic_kugou_pro"

# ===== 持久化目录（可变状态绝不落安装目录）=====
# 安装目录 target/ 在飞牛里是**程序目录**：覆盖安装 = 整个目录被替换。
# 凡是"跑起来才产生"的东西放进去，升级一次就归零。历史事故：
#   - save_index/ 去重标记被清 → 听过的歌重下 → 存成「歌名 (2).flac」
#   - .env 被包内空模板覆盖 → 酷狗登录态丢失 → 搜索突然搜不到
# 飞牛为此提供了固定的持久目录（install_init 负责建好）：
#   TRIM_PKGETC → /var/apps/<app>/etc  → /vol1/@appconf/<app>   配置（.env 放这）
#   TRIM_PKGVAR → /var/apps/<app>/var  → /vol1/@appdata/<app>   运行数据（缓存、索引）
#   TRIM_PKGHOME→ /var/apps/<app>/home → /vol1/@apphome/<app>   用户数据（收藏）
# 注意：**不能用 __file__/.. 去推**——run_proxy.sh 的 BASE_DIR 是 target 的真实
# 路径（/vol1/@appcenter/<app>），../etc 会落到 /vol1/@appcenter/etc 去。必须走
# /var/apps/<app>/etc 这个符号链接，或直接用飞牛注入的变量。


def _pkg_dir(env_key: str, sub: str, fallback: str, alias_key: str = "") -> str:
    """解析飞牛持久化目录。

    优先级：
      1. `alias_key` —— 由同包的 run_proxy.sh 算好并导出的 `FNMUSIC_*_DIR`
         （它自己已经做过归属校验），这是最可信的一份；
      2. `env_key` —— 飞牛注入的 `TRIM_PKGETC` / `TRIM_PKGVAR` / `TRIM_PKGHOME`；
      3. `/var/apps/<app>/<sub>` 符号链接 —— 飞牛建好、稳定可解析；
      4. 安装目录内的旧位置 —— 只为非飞牛环境（本地调试）不崩。

    **必须校验目录归属**：TRIM_PKGETC 这类变量是"调用方应用"的上下文。如果
    本脚本被别的应用/父进程带进来的环境启动（或变量串了），直接信任就会把
    .env（含酷狗登录 token）写进**别的应用**的配置目录 —— 既是功能故障也是
    凭据泄漏。所以只在路径里出现本应用名（作为**整个路径段**）时才认。

    用"路径段"而不是"文件名"来匹配：飞牛可能注入 /vol1/@appconf/<app>
    （末段就是应用名），也可能注入 /var/apps/<app>/etc（末段是 etc，应用名
    在中间），只比末段会误拒后者。
    """
    for _k in (alias_key, env_key):
        if not _k:
            continue
        explicit = str(os.environ.get(_k) or "").strip()
        if not explicit:
            continue
        explicit = explicit.rstrip("/")
        if _APP_NAME in Path(explicit).parts:
            return explicit
        logger.warning(
            "%s=%s 看起来不属于本应用(%s)，忽略；改用 /var/apps/%s/%s",
            _k, explicit, _APP_NAME, _APP_NAME, sub,
        )
    link = f"/var/apps/{_APP_NAME}/{sub}"
    if os.path.isdir(link):
        return link
    return fallback


# 安装目录（target 的真实路径）。仅用作非飞牛环境的兜底。
_INSTALL_DIR = str(Path(__file__).resolve().parents[1])

# 配置目录（.env）与运行数据目录（缓存/索引）、用户数据目录（收藏）
# alias_key 是 run_proxy.sh 的 export（先信它，它算得比本文件更早也更准）。
_ETC_DIR = _pkg_dir("TRIM_PKGETC", "etc", _INSTALL_DIR, alias_key="FNMUSIC_ETC_DIR")
_VAR_DIR = _pkg_dir("TRIM_PKGVAR", "var", _HOME, alias_key="FNMUSIC_VAR_DIR")
_PKG_HOME_DIR = _pkg_dir("TRIM_PKGHOME", "home", _HOME, alias_key="FNMUSIC_PKG_HOME_DIR")

# .env 位置：**只有配置目录**（1.0.0 起不再回退安装目录，见 resolve_env_file）
#
# 例外：显式给了 `FNMUSIC_ENV_FILE`（绝对路径）就以它为准。
# 为什么需要这个口子（P-02）：真机上跑测试时，本模块会加载
# /vol1/@appconf/<app>/.env 并把测试自己设的 FNMUSIC_SAVE_WRITE_TAGS 之类
# 覆盖成 0，于是 6 项测试"假红"（干净环境全绿）—— 误导排查方向。
# 测试只要把它指到一个临时文件，就与真机配置彻底隔离。
# 只接受绝对路径：相对路径的含义取决于进程 cwd，太容易被意外命中。
_ENV_FILE_ENV_KEY = "FNMUSIC_ENV_FILE"
_ENV_FILE_EXPLICIT = str(os.environ.get(_ENV_FILE_ENV_KEY) or "").strip()
if _ENV_FILE_EXPLICIT and not os.path.isabs(_ENV_FILE_EXPLICIT):
    logger.warning("%s=%s 不是绝对路径，忽略", _ENV_FILE_ENV_KEY, _ENV_FILE_EXPLICIT)
    _ENV_FILE_EXPLICIT = ""
_ENV_FILE = (
    Path(_ENV_FILE_EXPLICIT)
    if _ENV_FILE_EXPLICIT
    else Path(_ETC_DIR) / ".env"
)


# ===== 环境变量读取（空值 == 未设置）=====
# 血泪教训（2.1.3 事故）：install_callback 会把「用户在向导里没填」的可选项
# 写成 `FNMUSIC_SAVE_TIMEOUT_S=`（键在、值为空），run_proxy.sh 又按 KEY=VALUE
# 原样 export —— 于是 os.environ.get(KEY, "300") 拿到的是**空串**而不是默认值
# "300"（默认值只在"键不存在"时生效）。float("") 直接 ValueError，模块导入
# 阶段就炸，uvicorn 起不来，代理 socket 绑不上。
#
# 更糟的是它发生在**接管之后**：run_proxy.sh 已把 trim_music.socket 改名成
# trim_music_upstream.socket，代理却没起来 → 整个【音乐】应用不可用。
#
# 所以：所有数值/布尔型环境变量一律经这里读，空串与纯空白按"未设置"处理。
# 新增数值型配置时不要再直接写 float(os.environ.get(...))。
def _env_str(key: str, default: str = "") -> str:
    """读取字符串配置。空串/纯空白视为未设置，回落到 default。"""
    raw = os.environ.get(key)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def _env_flag(key: str, default: bool = False) -> bool:
    """读取布尔配置。空串/纯空白视为未设置；其余按 true/1/yes（不区分大小写）。

    注意：本函数**不能**叫 _env_bool。文件后面（设置保存区）已有一个同名的
    `_env_bool(value) -> str`，它把任意值归一成 "1"/"0" 字符串。Python 里
    后定义的会覆盖先定义的，两个同名函数并存时，本函数在模块加载完成后就
    变成了那个字符串版 —— CONF 构建用的是布尔语义、设置保存用的是字符串
    语义，混在一起看代码会直接看错。故改名 _env_flag，各司其职。
    """
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("true", "1", "yes")


def _env_int(key: str, default: int) -> int:
    """读取整数配置。空串/纯空白/非法值一律回落到 default，绝不抛异常。

    允许 "1024.0" 这类浮点写法（int(float(...))），与网页端表单输入兼容。
    """
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return int(float(raw.strip()))
    except (TypeError, ValueError):
        logger.warning("配置 %s=%r 不是合法整数，改用默认值 %s", key, raw, default)
        return default


def _env_float(key: str, default: float) -> float:
    """读取浮点配置。空串/纯空白/非法值一律回落到 default，绝不抛异常。"""
    raw = os.environ.get(key)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except (TypeError, ValueError):
        logger.warning("配置 %s=%r 不是合法数字，改用默认值 %s", key, raw, default)
        return default


CONF = {
    "kugou_enabled": _env_flag("FNMUSIC_KUGOU_ENABLED", True),
    # F-01：每日推荐 / 排行榜 / 精选歌单（虚拟歌单）。关掉后「我的歌单」回到
    # 只有用户歌单 + 官方歌单的原行为，零额外上游请求。
    "kugou_feed": _env_flag("FNMUSIC_FEED", True),
    "kugou_url": _env_str("FNMUSIC_KUGOU_URL", ""),
    "kugou_quality": _env_str("FNMUSIC_KUGOU_QUALITY", "high"),
    "kugou_search_timeout": _env_float("FNMUSIC_KUGOU_SEARCH_TIMEOUT", 15.0),
    "kugou_token": os.environ.get("FNMUSIC_KUGOU_TOKEN", ""),
    "kugou_userid": os.environ.get("FNMUSIC_KUGOU_USERID", ""),
    "kugou_dfid": os.environ.get("FNMUSIC_KUGOU_DFID", ""),
    "kugou_t1": os.environ.get("FNMUSIC_KUGOU_T1", ""),
    "kugou_mid": os.environ.get("FNMUSIC_KUGOU_MID", ""),
    "kugou_guid": os.environ.get("FNMUSIC_KUGOU_GUID", ""),
    "kugou_dev": os.environ.get("FNMUSIC_KUGOU_DEV", ""),
    "kugou_mac": os.environ.get("FNMUSIC_KUGOU_MAC", ""),
    "upstream_sock": _env_str("FNMUSIC_UPSTREAM_SOCK", "/var/run/trim_music_upstream.socket"),
    "online_limit": _env_int("FNMUSIC_ONLINE_LIMIT", 30),
    "search_list_path": _env_str("FNMUSIC_SEARCH_LIST_PATH", "data.list"),
    "cache_dir": _env_str("FNMUSIC_CACHE_DIR", os.path.join(_VAR_DIR, "cache")),
    # 代理主动上传封面换官方 coverId 并回写 /track/metadata；失败静默，不影响封面出图。
    "cover_upload_enabled": _env_flag("FNMUSIC_COVER_UPLOAD_ENABLED", True),
    "cover_upload_max_bytes": _env_int("FNMUSIC_COVER_UPLOAD_MAX_BYTES", 4 * 1024 * 1024),
    "cover_upload_timeout": _env_float("FNMUSIC_COVER_UPLOAD_TIMEOUT", 15.0),
    # 换官方 coverId 时按该分辨率取图再上传；0=不缩放原样上传。
    # 酷狗 URL 直接把 size 占位符填成该值；本地 sidecar 文件用 ffmpeg 缩到该宽度。
    "cover_upload_size": _env_int("FNMUSIC_COVER_UPLOAD_SIZE", 1600),
    "cover_id_cache_file": _env_str(
        "FNMUSIC_COVER_ID_CACHE_FILE", os.path.join(_VAR_DIR, "cache", "cover_ids.json")
    ),
    # 空=从飞牛 shared_library.path 自动探测；测试可覆盖到临时目录
    "library_dir": _env_str("FNMUSIC_LIBRARY_DIR", ""),
    "music_db": _env_str(
        "FNMUSIC_MUSIC_DB", "/usr/local/apps/@appdata/trim.music/db/music.db"
    ),
    "merge_suggest": _env_flag("FNMUSIC_MERGE_SUGGEST", True),
    "merge_search_meta": _env_flag("FNMUSIC_MERGE_SEARCH_META", True),
    "online_sources": _env_str("FNMUSIC_ONLINE_SOURCES", "KuwoMusicClient,MiguMusicClient"),
    "lyric_field": _env_str("FNMUSIC_LYRIC_FIELD", "data.lyric"),
    "search_timeout": _env_float("FNMUSIC_SEARCH_TIMEOUT", 15.0),
    "search_cache_ttl": _env_float("FNMUSIC_SEARCH_CACHE_TTL", 300.0),
    # 搜索防抖：连续输入时只发最后一次上游请求。0 表示旁路防抖（立即发，
    # 但世代号仍保留，旧请求返回时会被判定 stale 而丢弃）。首次搜索（page<=1）
    # 才等待；翻页 page>1 一律不等待，避免翻页卡顿。
    "search_debounce_s": _env_float("FNMUSIC_SEARCH_DEBOUNCE_S", 0.8),
    # 分级缓存 TTL：空结果 / 未取满 / 完整结果 各自独立存活秒数，避免一刀切。
    "search_empty_ttl": _env_float("FNMUSIC_SEARCH_EMPTY_TTL", 10.0),
    "search_partial_ttl": _env_float("FNMUSIC_SEARCH_PARTIAL_TTL", 30.0),
    # 歌手/专辑/歌单全量拉取（手机端不传 page/size 时触发）的分页参数
    # 酷狗 /search 有结果条数上限（歌曲/歌单 480，专辑/歌手 500）且末页必须
    # 满足 from + size <= 上限，否则返回 149 "Out Page Range"（HTTP 502，body
    # 里 error_code=149 / from / size）。步长取 50 即可通吃两类：末页用剩余
    # 条数当 size（余数末页法），页号按本页 size 重算，from + size 恰好等于
    # 上限，不越界，故不需要挑 480 的因子。见 _kugou_page_params。
    "kugou_search_limit": _env_int("FNMUSIC_KUGOU_SEARCH_LIMIT", 150),
    "kugou_meta_limit": _env_int("FNMUSIC_KUGOU_META_LIMIT", 500),
    "kugou_step": _env_int("FNMUSIC_KUGOU_STEP", 50),
    "meta_full_poll_page_timeout": _env_float("FNMUSIC_META_FULL_POLL_PAGE_TIMEOUT", 8.0),
    "late_page_wait_s": _env_float("FNMUSIC_LATE_PAGE_WAIT_S", 5.0),
    # 在线收藏（$HOME/online_favorites 里的 json）。绝不能留 _HOME ——
    # _HOME 是安装目录内的 app/home，升级会被替换，收藏随之丢失。
    # fav_dir = 解析后的实际路径（内部读写都用它）；fav_dir_raw = .env 原值，
    # 只在设置回读里给前端显示 —— 留空时前端输入框应保持空，而不是被填成默认值。
    "fav_dir": _env_str(
        "FNMUSIC_FAV_DIR", os.path.join(_PKG_HOME_DIR, "online_favorites")
    ),
    "fav_dir_raw": _env_str("FNMUSIC_FAV_DIR", ""),
    # ==== 边播边存（在线曲目完整播放后落盘归档）====
    "save_enabled": _env_flag("FNMUSIC_SAVE_ENABLED", False),
    # 空 = 用 detect_library_dir() 的结果（wizard 的 FNMUSIC_LIBRARY_DIR 或飞牛
    # shared_library.path）。非空时优先，且允许是共享曲库根目录下的子目录。
    "save_dir": _env_str("FNMUSIC_SAVE_DIR", ""),
    # 无标签可写时用于命名文件的默认艺术家
    "save_artist_fallback": _env_str("FNMUSIC_SAVE_ARTIST_FALLBACK", "未知歌手"),
    "save_write_tags": _env_flag("FNMUSIC_SAVE_WRITE_TAGS", True),
    "save_write_cover": _env_flag("FNMUSIC_SAVE_WRITE_COVER", True),
    "save_write_lyric": _env_flag("FNMUSIC_SAVE_WRITE_LYRIC", True),
    # 酷狗返回 flac 却查不到音质档位时，靠文件头嗅探兜底
    "save_sniff_ext": _env_flag("FNMUSIC_SAVE_SNIFF_EXT", True),
    # 本地优先播放（1.0.2 / F-02）：已归档过的歌直接读本地文件，不再向酷狗
    # 换 CDN。默认开 —— 本地能播就没必要再联网，断网时也能听。
    # FNMUSIC_LOCAL_FIRST=0 可整体关闭（重启生效），用于排查"是不是本地文件有问题"。
    "local_first": _env_flag("FNMUSIC_LOCAL_FIRST", True),
    # 落盘体积上限；超过只记日志不写盘，避免一个异常的"流"把曲库塞爆
    "save_max_bytes": _env_int("FNMUSIC_SAVE_MAX_BYTES", 512 * 1024 * 1024),
    "save_timeout_s": _env_float("FNMUSIC_SAVE_TIMEOUT_S", 300.0),
    # 归档去重标记目录。留空 = 自动推导到"落盘目录下的 .fnmusic_save_index"。
    # 不要默认成 _HOME/save_index：_HOME 是 FNMUSIC_HOME，运行时被
    # run_proxy.sh 导成安装目录（<app>/target/app），飞牛覆盖安装/升级会替换
    # target，标记随之全部丢失 —— 已归档的歌会被当成没存过，再听一遍就多出
    # 一个「歌手 - 歌名 (2).flac」。放进曲库里就和音频文件同生共死。
    "save_marker_dir": _env_str("FNMUSIC_SAVE_MARKER_DIR", ""),
}

_KUGOU_PLAYLIST_PREFIX = "online:kugou:playlist:"


def kugou_playlist_guid(remote_id: str, name: str = "") -> str:
    safe = re.sub(r"[^A-Za-z0-9_\-]", "_", str(remote_id or "").strip()) or "unknown"
    return f"{_KUGOU_PLAYLIST_PREFIX}{safe}"


def is_kugou_playlist_guid(guid: str | None) -> bool:
    return str(guid or "").startswith(_KUGOU_PLAYLIST_PREFIX)


def kugou_playlist_id_from_guid(guid: str) -> str:
    s = str(guid or "")
    if not s.startswith(_KUGOU_PLAYLIST_PREFIX):
        return ""
    rest = s[len(_KUGOU_PLAYLIST_PREFIX):]
    return rest.split(":", 1)[0]


# ===== F-01：虚拟歌单（每日推荐 / 排行榜 / 精选歌单）=====
# guid 形如：
#   online:kugou:feed:daily
#   online:kugou:feed:rank:<rankid>
#   online:kugou:feed:special:<global_collection_id>
#
# ⚠️ **不要**复用 playlist 前缀：kugou_playlist_id_from_guid 是"按 : 切第一段"，
#    把 rank:84235 塞进 playlist 前缀会切成 "rank"，真实 ID 直接丢失。
#    所以 feed 用自己的前缀 + 自己的解析函数，playlist 那套一行都不动。
_KUGOU_FEED_PREFIX = "online:kugou:feed:"

# 精选歌单每页 40 条，全量注入会把「我的歌单」刷成 40+ 条看起来像故障。
# 取前 N 条即"精选"；要放开只改这一个常量（判断依据见 F-01 结论文档）。
_FEED_SPECIAL_LIMIT = 20
# 排行榜一次最多注入几个榜（/rank/top 目前固定 6 个）。
_FEED_RANK_LIMIT = 8

# guid -> {"name","cover","count"}。detail/batch 拿不到名字时用来兜底
# （飞牛点进歌单只发 detail，不会重发 list，不缓存就会显示成 "排行榜 · 84235"）。
_FEED_META: dict[str, dict] = {}

# 榜单 rankid -> (过期时间, 曲目数)。/rank/top 不给曲目数，只能看 /rank/audio 的
# total；不缓存就等于每次打开「我的歌单」都多打 N 次上游。
_FEED_COUNT_CACHE: dict[str, tuple[float, int]] = {}
_FEED_COUNT_TTL = 600.0


def _feed_sanitize(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]", "_", str(text or "").strip())


def kugou_feed_guid(kind: str, ident: str = "") -> str:
    k = _feed_sanitize(kind)
    i = _feed_sanitize(ident)
    return f"{_KUGOU_FEED_PREFIX}{k}:{i}" if i else f"{_KUGOU_FEED_PREFIX}{k}"


def is_kugou_feed_guid(guid: str | None) -> bool:
    return str(guid or "").startswith(_KUGOU_FEED_PREFIX)


def parse_kugou_feed_guid(guid: str | None) -> tuple[str, str]:
    """feed guid -> (kind, ident)。kind ∈ daily/rank/special；不合法返回 ("","")。"""
    s = str(guid or "")
    if not s.startswith(_KUGOU_FEED_PREFIX):
        return "", ""
    rest = s[len(_KUGOU_FEED_PREFIX):]
    kind, _, ident = rest.partition(":")
    kind = kind.strip().lower()
    if kind not in ("daily", "rank", "special"):
        return "", ""
    if kind != "daily" and not ident.strip():
        return "", ""
    return kind, ident.strip()


def _feed_entry(kind: str, ident: str, name: str, cover: str, count: int) -> dict:
    guid = kugou_feed_guid(kind, ident)
    cover = str(cover or "").strip()
    if cover:
        # 登记进封面缓存：/static/cover 按 guid 直接命中，不必回源（省 20+ 次上游）。
        remember_local_cover_url(guid, cover)
    if len(_FEED_META) > 200:
        _FEED_META.clear()
    _FEED_META[guid] = {"name": name, "cover": cover, "count": int(count or 0)}
    ts = int(time.time())
    return {
        "guid": guid,
        "name": name,
        "coverId": guid,
        "coverUrl": cover,
        "trackCount": int(count or 0),
        "createdAt": ts,
        "updatedAt": ts,
        "source": "kugou",
        "isKugouFeed": True,
    }


async def _feed_rank_counts(rankids: list[str]) -> dict[str, int]:
    """榜单的曲目数：/rank/top 与 /rank/info 都不给，只能拿 /rank/audio 的 total。

    size=1 只为读 total，不下载歌单；结果缓存 10 分钟，否则每次打开「我的歌单」
    都要打 6 次上游。并发 + return_exceptions：任一榜失败都不许连累其余。
    """
    if not rankids:
        return {}
    now = time.time()
    out: dict[str, int] = {}
    todo: list[str] = []
    for rid in rankids:
        ent = _FEED_COUNT_CACHE.get(rid)
        if ent and ent[0] > now:
            out[rid] = ent[1]
        else:
            todo.append(rid)
    if todo:
        async def _one(rid: str):
            payload = await kugou_source.fetch_rank_audio(rid, page=1, size=1)
            return rid, int(payload.get("total") or 0)

        for res in await asyncio.gather(*[_one(r) for r in todo], return_exceptions=True):
            if isinstance(res, BaseException) or not isinstance(res, tuple):
                logger.warning("[KUGOU_FEED] 榜单曲目数获取失败: %s", res)
                continue
            rid, total = res
            if total > 0:
                out[rid] = total
                _FEED_COUNT_CACHE[rid] = (now + _FEED_COUNT_TTL, total)
    return out


async def fetch_kugou_feed_playlists() -> list[dict]:
    """构造三个 feed 入口的虚拟歌单（列表页注入用）。

    顺序：每日推荐 → 排行榜(N) → 精选歌单(N)。任一上游失败只影响自己那一组，
    其余照常返回（不许因为 rank/top 挂了就把「每日推荐」也弄没）。
    """
    if not CONF.get("kugou_enabled", True) or not CONF.get("kugou_feed", True):
        return []
    out: list[dict] = []

    # 1) 每日推荐：接口无分页，固定 30 首
    out.append(_feed_entry("daily", "", "每日推荐", "", 30))

    # 2) 排行榜：rankid 每天会变，必须实时取（硬编码的 id 第二天可能就空了）
    try:
        ranks = await kugou_source.fetch_rank_top()
    except Exception as e:
        logger.warning("[KUGOU_FEED] rank/top failed: %s", e)
        ranks = []
    ranks = [rk for rk in (ranks or [])[:_FEED_RANK_LIMIT] if str(rk.get("rankid") or "").strip()]
    rank_counts = await _feed_rank_counts([str(rk.get("rankid")) for rk in ranks])
    for rk in ranks:
        rid = str(rk.get("rankid") or "").strip()
        rname = str(rk.get("name") or "").strip()
        out.append(_feed_entry("rank", rid,
                               f"排行榜 · {rname}" if rname else f"排行榜 · {rid}",
                               rk.get("cover") or "", rk.get("count") or rank_counts.get(rid) or 0))

    # 3) 精选歌单
    try:
        payload = await kugou_source.fetch_top_playlists(page=1, size=40)
    except Exception as e:
        logger.warning("[KUGOU_FEED] top/playlist failed: %s", e)
        payload = {"items": []}
    specials = [x for x in (payload.get("items") or []) if isinstance(x, dict) and x.get("ident")]
    for sp in specials[:_FEED_SPECIAL_LIMIT]:
        sname = str(sp.get("name") or "").strip()
        out.append(_feed_entry("special", str(sp.get("ident") or ""),
                               f"精选 · {sname}" if sname else "精选歌单",
                               sp.get("cover") or "", sp.get("count") or 0))

    logger.warning("[KUGOU_FEED] 虚拟歌单 total=%d (rank=%d special=%d)",
                   len(out), len(ranks or []), min(len(specials), _FEED_SPECIAL_LIMIT))
    return out


def kugou_feed_playlist_obj(guid: str) -> dict | None:
    """feed guid -> 飞牛 playlist detail 对象（detail / batch-detail 共用，形状一致）。"""
    kind, ident = parse_kugou_feed_guid(guid)
    if not kind:
        return None
    meta = _FEED_META.get(guid) or {}
    name = str(meta.get("name") or "").strip()
    if not name:
        base = {"daily": "每日推荐", "rank": "排行榜", "special": "精选歌单"}.get(kind, "歌单")
        name = base if kind == "daily" else f"{base} · {ident}"
    ts = int(time.time())
    return {
        "guid": guid,
        "id": guid,
        "name": name,
        "title": name,
        "coverId": guid,
        "coverUrl": str(meta.get("cover") or ""),
        "creator": "酷狗",
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": int(meta.get("count") or 0),
        "collectionId": ident,
        "source": "kugou",
        "isKugouFeed": True,
    }




def _kugou_playlist_field(it: dict, keys: tuple[str, ...], default: Any = "") -> Any:
    for k in keys:
        if it.get(k) not in (None, ""):
            return it.get(k)
    return default


def _kugou_playlist_obj_from_detail(it: dict, coll_id: str = "", fallback_name: str = "") -> dict | None:
    """把酷狗 /playlist/detail 的单条 data 映射成飞牛 playlist detail 格式。"""
    raw_coll_id = str(_kugou_playlist_field(it, ("global_collection_id", "globalCollectionId", "collection_id", "collectionId")) or "").strip()
    raw_pid = str(_kugou_playlist_field(it, ("listid", "listId", "id", "playlistId", "playlist_id", "pid", "playId")) or "").strip()
    key = raw_coll_id or raw_pid or coll_id
    name = str(_kugou_playlist_field(it, ("name", "title", "playlistName", "playlist_name")) or "").strip() or fallback_name
    if not key:
        return None

    try:
        track_count = int(_kugou_playlist_field(it, ("song_count", "songcount", "count", "trackCount", "track_count", "num", "playlist_num")) or 0)
    except (TypeError, ValueError):
        track_count = 0

    ts = int(time.time())
    guid = kugou_playlist_guid(key, name)
    return {
        "guid": guid,
        "id": guid,
        "name": name or "酷狗歌单",
        "title": name or "酷狗歌单",
        "coverId": guid,
        "coverUrl": str(_kugou_playlist_field(it, ("pic", "cover", "img")) or ""),
        "creator": str(_kugou_playlist_field(it, ("creator", "owner", "user", "nickname")) or ""),
        "createdAt": ts,
        "updatedAt": ts,
        "trackCount": track_count,
        "collectionId": raw_coll_id,
        "source": "kugou",
        "isKugouPlaylist": True,
    }


def build_kugou_playlist_obj(it: dict) -> dict:
    # 酷狗 /user/playlist 返回: global_collection_id / listid / name / count / owner / pic
    coll_id = str(_kugou_playlist_field(it, ("global_collection_id", "globalCollectionId", "collection_id")) or "").strip()
    pid = str(_kugou_playlist_field(it, ("listid", "listId", "id", "playlistId", "playlist_id", "pid", "playId")) or "").strip()
    key = coll_id or pid
    name = str(_kugou_playlist_field(it, ("name", "title", "playlistName", "playlist_name")) or "").strip()
    guid = kugou_playlist_guid(key, name)
    # 歌曲数: 酷狗 /user/playlist 的 data.info[] 每项顶层 count 字段（即 data.info.count）
    track_count = int(_kugou_playlist_field(it, ("count", "trackCount", "track_count", "num", "playlist_num")) or 0)
    return {
        "guid": guid,
        "name": name or ("酷狗歌单" if key else ""),
        "coverId": guid,
        "collectionId": coll_id,
        "trackCount": track_count,
    }




async def fetch_kugou_user_playlist_bundles() -> list[dict]:
    if not CONF.get("kugou_enabled", True):
        return []
    try:
        res = await kugou_source.get_user_playlists(1, 500)
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST] fetch failed: %s", e)
        return []
    return [build_kugou_playlist_obj(x) for x in (res.get("items") or []) if isinstance(x, dict)]


def stable_hash64(value: str) -> str:
    """稳定生成 64 位小写 hex，用来给酷狗数字 ID 补齐飞牛 GUID。"""
    digest = hashlib.sha256(str(value or "").encode("utf-8")).hexdigest()
    return digest[:64]


def kugou_artist_guid(artist_id: int | str) -> str:
    return stable_hash64(f"kugou:artist:{artist_id}")


def kugou_album_guid(album_id: int | str) -> str:
    """专辑 GUID：online:kugou:album:<album_id>。封面解析由对应路由自己负责。"""
    return f"online:kugou:album:{album_id}"


def kugou_artist_cover_guid(artist_id: int | str) -> str:
    """歌手封面 ID 与歌手 GUID 同值，由封面解析路由自己识别。"""
    return f"online:kugou:artist:{artist_id}"


def kugou_album_cover_guid(album_id: int | str) -> str:
    """专辑封面 ID 与专辑 GUID 同值，由封面解析路由自己识别。"""
    return f"online:kugou:album:{album_id}"


def parse_kugou_artist_guid(raw_guid: str) -> tuple[str, str]:
    """解析酷狗歌手 GUID。

    当前在线歌曲歌手 GUID 形如 "kugou:artist:750408"，直接返回数字 ID；
    如果后续使用稳定 hash GUID，则原样返回，上层再决定是否反查上游。
    """
    s = str(raw_guid or "").strip()
    if s.startswith("online:kugou:artist:"):
        return s[len("online:kugou:artist:"):], "kugou_artist"
    if len(s) == 64 and not s.isdigit():
        return s, "hash_guid"
    return s, "id"


def parse_ts_to_unix(value: Any) -> int:
    """把 KuGouMusicApi 时间字段转成 Unix 秒；已是秒级时间戳则直接返回。"""
    if value in (None, ""):
        return int(time.time())
    if isinstance(value, (int, float)):
        ts = int(value)
        return ts if ts > 1000000000 else ts
    text = str(value).strip().replace("T", " ").replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M:%S", "%Y/%m/%d %H:%M", "%Y/%m/%d"):
        try:
            return int(datetime.strptime(text[:19], fmt).timestamp())
        except (TypeError, ValueError):
            continue
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return int(time.time())


async def fetch_kugou_artist_album_list(app_state, artist_guid: str, page: int = 1, size: int = 60) -> dict | None:
    """酷狗歌手专辑 -> 飞牛 album/artist-detail/list 的专辑列表。

    数据源：KuGouMusicApi /artist/albums?id=<artist_id>
    （不再从 /artist/audios 聚合——那个接口拿不到真实专辑元数据，
      多歌手专辑也无法归集，trackCount 更是靠数本页歌曲凑出来的假数。）
    """
    parsed_artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if not parsed_artist_id or artist_kind != "kugou_artist":
        return None
    artist_id = parsed_artist_id
    try:
        result = await kugou_source.get_artist_albums(artist_id, page=page, pagesize=size)
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_ALBUM] artist_id=%s error=%s", artist_id, e)
        return None
    items = result.get("items") or []
    logger.warning("[KUGOU_ARTIST_ALBUM] artist_id=%s page=%s size=%s got=%s total=%s",
                   artist_id, page, size, len(items), result.get("total"))

    seen: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        album_id = str(item.get("album_id") or "").strip()
        album_name = str(item.get("album_name") or item.get("album") or "").strip()
        if not album_id and not album_name:
            continue

        release_date = str(item.get("publish_date") or "").strip() or None
        ts = parse_ts_to_unix(release_date or time.time())
        # 注意：酷狗 /artist/albums 回参没有曲目数字段，此处**不返回 trackCount**。
        # 历史上试过 track_count = 0（谎报为零）和 "酷狗源"（类型错，str 而非 int），
        # 后者会让手机端整页校验失败、专辑列表显示为空。缺字段客户端能容忍
        # （与 /track/album-detail/list 的 album 子对象一致，该处也不返回 trackCount）。

        artists: list[dict[str, Any]] = []
        for art in item.get("artists") or []:
            if not isinstance(art, dict):
                continue
            name = str(art.get("name") or "").strip()
            if not name:
                continue
            aid = str(art.get("id") or "").strip()
            artists.append({
                # 有真实 author_id 用数字 ID，没有（仅 author_name 拆分而来）回退到当前歌手。
                "guid": f"online:kugou:artist:{aid}" if aid else f"online:kugou:artist:{artist_id}",
                "name": name,
                "coverId": kugou_artist_cover_guid(aid) if aid else kugou_artist_cover_guid(artist_id),
                "createdAt": ts,
                "updatedAt": ts,
            })
        # /artist/albums 的 authors 按酷狗自身顺序返回，当前歌手可能排在中间
        # （如「讯号」里郁可唯在第 6 位）。列表是「该歌手的专辑」，把当前歌手
        # 稳定排到最前，其余保持酷狗原始相对顺序。
        self_guid = f"online:kugou:artist:{artist_id}"
        artists.sort(key=lambda a: 0 if a.get("guid") == self_guid else 1)
        if not artists:
            continue

        key = album_id or album_name
        if key not in seen:
            seen[key] = {
                "guid": kugou_album_guid(album_id or album_name),
                "name": album_name,
                "coverId": kugou_album_cover_guid(album_id or album_name),
                "releaseDate": release_date,
                "barcode": None,
                "createdAt": ts,
                "updatedAt": ts,
                "artists": artists,
                "language": str(item.get("language") or "").strip() or None,
                "albumType": str(item.get("album_type") or "").strip() or None,
                "publishCompany": str(item.get("publish_company") or "").strip() or None,
            }
            order.append(key)
        entry = seen[key]
        if not entry.get("releaseDate") and release_date:
            entry["releaseDate"] = release_date
        if not entry.get("language") and item.get("language"):
            entry["language"] = str(item.get("language") or "").strip() or None
        if not entry.get("albumType") and item.get("album_type"):
            entry["albumType"] = str(item.get("album_type") or "").strip() or None

    if not seen:
        return {
            "code": 0,
            "msg": "",
            "data": {"list": [], "total": int(result.get("total") or 0), "sort": "publishDate,desc"},
        }
    album_list = [seen[k] for k in order]
    return {
        "code": 0,
        "msg": "",
        "data": {"list": album_list, "total": int(result.get("total") or len(album_list)), "sort": "publishDate,desc"},
    }


async def fetch_kugou_artist_detail(app_state, artist_guid: str) -> dict | None:
    """酷狗歌手详情 -> 飞牛 artist/detail。"""
    parsed_artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if not parsed_artist_id or artist_kind != "kugou_artist":
        return None
    artist_id = parsed_artist_id
    now = int(time.time())
    try:
        async with httpx.AsyncClient(base_url=CONF["kugou_url"], timeout=float(CONF["kugou_search_timeout"]), follow_redirects=True) as c:
            auth = kugou_source._auth_header()
            headers = {"Authorization": auth} if auth else {}
            r = await c.get("/artist/detail", params={"id": artist_id}, headers=headers)
            if r.status_code != 200:
                logger.warning("[KUGOU_ARTIST_DETAIL] http=%s artist_id=%s body=%r", r.status_code, artist_id, r.text[:200])
                return None
            body = r.json()
            data = body.get("data") or {}
            if isinstance(data, list):
                data = data[0] if data and isinstance(data[0], dict) else {}
            if not isinstance(data, dict):
                logger.warning("[KUGOU_ARTIST_DETAIL] bad body artist_id=%s body=%r", artist_id, body)
                return None
            name = str(data.get("author_name") or data.get("name") or data.get("artist") or "").strip()
            track_count = int(data.get("song_count") or data.get("trackCount") or data.get("track_count") or 0)
            album_count = int(data.get("album_count") or data.get("albumCount") or 0)
            cover_url = str(data.get("sizable_avatar") or data.get("avatar") or data.get("pic") or "").strip()
            if not name:
                logger.warning("[KUGOU_ARTIST_DETAIL] empty name artist_id=%s body=%r", artist_id, body)
                return None
            guid = f"online:kugou:artist:{artist_id}"
            return {
                "code": 0,
                "msg": "",
                "data": {
                    "guid": guid,
                    "name": name,
                    "coverId": guid,
                    "coverUrl": cover_url,
                    "createdAt": now,
                    "updatedAt": now,
                    "trackCount": track_count,
                    "albumCount": album_count,
                },
            }
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_DETAIL] error artist_id=%s err=%s", artist_id, e)
        return None


# 酷狗 /artist/audios 全量获取的 pagesize 与重试次数。
# 实测 2026-09-12（id=3520 总 1825 首）：pagesize=1000 硬截断为 1000；
# 2000/3000/5000 均一次返回 1825。故取 2000（2x 安全系数足够，避免过大请求）。
# 但大 pagesize 仍偶发返空（pagesize=3000 实测 1/3 概率 got=0），故额外重试 3 次。
_KUGOU_FULL_PAGESIZE = _env_int("FNMUSIC_KUGOU_FULL_PAGESIZE", 2000)
_KUGOU_FULL_RETRY = _env_int("FNMUSIC_KUGOU_FULL_RETRY", 3)


def _resolve_kugou_size(raw: Any, default: int) -> int:
    """解析客户端传来的 size 参数。

    飞牛客户端对「列表页」统一传 size=-1 表示「一次拿全」（与分页无关）。
    旧写法 int(size or N) 会把 -1 当作真值（Python 中 -1 为 truthy）再走
    max(1,...)，把「全量」退化成 1 或 50，导致歌手专辑页永远只看到 1 条、
    歌手单曲页永远只看到前 50 首。

    处理：
      - 空/缺失/非数字 -> default（按客户端默认翻页尺寸）
      - size >= 1 -> 原值（尊重客户端显式指定）
      - size < 1  -> -1（保留「全量」信号，路由层据此走全量路径）
    """
    try:
        v = int(raw)
    except (TypeError, ValueError):
        return default
    return v if v >= 1 else -1


async def fetch_kugou_artist_tracks_full(app_state, artist_guid: str) -> dict:
    """酷狗歌手单曲全量获取，处理「客户端要全量 + 上游偶发空/截断」。

    背景：
      - 飞牛客户端对列表页固定传 size=-1 表示「一次拿全」；
      - 上游 /artist/audios pagesize=1000 会硬截断为 1000 条（总 1825 时拿到 1000），
        pagesize>=2000 才能一次吐完（实测 2000/3000/5000 均返 1825）；
      - 但同一大 pagesize 仍偶发返空（实测 pagesize=3000 有 1/3 概率 got=0），
        故「一次拿全」不能只靠一次请求，需要空响应重试 + 取不满翻页补齐。

    本函数与 fetch_kugou_artist_tracks 的区别：后者只负责单页直取（兼容
    playlist-detail/list 的 page/size 分页语义），本函数专门处理「全量」。
    """
    artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if artist_kind != "kugou_artist" or not artist_id:
        return {"items": [], "total": 0, "page": 1, "pagesize": _KUGOU_FULL_PAGESIZE}

    page_size = _KUGOU_FULL_PAGESIZE
    all_items: list[dict] = []
    declared_total = 0
    first_ok = False

    # 首页：大 pagesize 一次拿全，允许空响应重试（上游偶发 got=0）。
    for attempt in range(1, _KUGOU_FULL_RETRY + 1):
        try:
            payload = await kugou_source.get_artist_audios(
                artist_id, sort="hot", page=1, pagesize=page_size
            )
        except Exception as e:
            logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s size=%s(err) attempt=%s err=%s",
                           artist_id, page_size, attempt, e)
            continue
        items = payload.get("items") or []
        declared_total = int(payload.get("total") or 0)
        logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s size=%s attempt=%s got=%s total=%s",
                       artist_id, page_size, attempt, len(items), declared_total)
        if items:
            first_ok = True
            all_items.extend(items)
            break
        await asyncio.sleep(0.3 * attempt)

    if not first_ok:
        logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s 全量首页重试%s次均空，返回空列表",
                       artist_id, _KUGOU_FULL_RETRY)
        return {"items": [], "total": declared_total, "page": 1, "pagesize": page_size}

    # 取不满则继续翻页补齐（应对 pagesize=1000 硬截断或上游返回异常）。
    # 单页不足 page_size 即为末页。
    next_page = 2
    while len(all_items) < declared_total:
        try:
            payload = await kugou_source.get_artist_audios(
                artist_id, sort="hot", page=next_page, pagesize=page_size
            )
        except Exception as e:
            logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s page=%s size=%s(err) err=%s",
                           artist_id, next_page, page_size, e)
            break
        items = payload.get("items") or []
        declared_total = int(payload.get("total") or declared_total)
        logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s page=%s size=%s got=%s total=%s",
                       artist_id, next_page, page_size, len(items), declared_total)
        if not items:
            break
        all_items.extend(items)
        if len(items) < page_size:
            break
        next_page += 1
        if next_page > 10:
            break

    logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s 全量收工 got=%s total=%s pagesize=%s",
                   artist_id, len(all_items), declared_total, page_size)
    return {
        "items": all_items,
        "total": declared_total or len(all_items),
        "page": 1,
        "pagesize": page_size,
    }


async def fetch_kugou_artist_tracks(app_state, artist_guid: str, page: int = 1, size: int = 50) -> dict:
    """酷狗歌手作品 -> 飞牛 track/artist-detail/list 的歌曲列表。

    上游接口：KuGouMusicApi /artist/audios?id=<artist_id>&sort=hot&page=&pagesize=。
    返回结构与 playlist-detail/list 一致：{"items": [...], "total": n, "page": p, "pagesize": s}。
    items 已由 get_artist_audios 归一化为内部格式，可直接喂给 build_online_track。
    """
    artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if artist_kind != "kugou_artist" or not artist_id:
        return {"items": [], "total": 0, "page": page, "pagesize": size}
    try:
        payload = await kugou_source.get_artist_audios(artist_id, sort="hot", page=page, pagesize=size)
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s page=%s size=%s err=%s", artist_id, page, size, e)
        return {"items": [], "total": 0, "page": page, "pagesize": size}
    items = payload.get("items") or []
    logger.warning("[KUGOU_ARTIST_TRACKS] artist_id=%s page=%s size=%s got=%s total=%s",
                   artist_id, page, size, len(items), payload.get("total"))
    return {"items": items, "total": int(payload.get("total") or len(items)), "page": page, "pagesize": size}


async def fetch_kugou_playlist_tracks(app_state, guid: str, page: int = 1, size: int = 50) -> dict:
    if not is_kugou_playlist_guid(guid):
        return {"items": [], "total": 0, "page": page, "pagesize": size}
    pid = kugou_playlist_id_from_guid(guid)
    if not pid:
        return {"items": [], "total": 0, "page": page, "pagesize": size}
    try:
        async with httpx.AsyncClient(base_url=CONF["kugou_url"], timeout=float(CONF["kugou_search_timeout"]), follow_redirects=True) as c:
            auth = kugou_source._auth_header()
            headers = {"Authorization": auth} if auth else {}
            r = await c.get("/playlist/track/all", params={"id": pid, "page": page, "pagesize": size}, headers=headers)
            if r.status_code != 200:
                return {"items": [], "total": 0, "page": page, "pagesize": size}
            data = r.json()
            st = data.get("status", data.get("code"))
            if st not in (1, 200, 0):
                return {"items": [], "total": 0, "page": page, "pagesize": size}
            payload = data.get("data") or {}
            if isinstance(payload, list):
                payload = {"list": payload}
            raw_list = None
            for key in ("list", "items", "lists", "data", "songs", "records", "info"):
                v = payload.get(key)
                if isinstance(v, list):
                    raw_list = v
                    break
            if raw_list is None and isinstance(payload, dict):
                for v in payload.values():
                    if isinstance(v, list):
                        raw_list = v
                        break
            total = int(payload.get("total") or payload.get("count") or len(raw_list or []))
            logger.warning("[KUGOU_PLAYLIST_TRACKS] guid=%s status=%s payload_keys=%s raw_len=%s first_keys=%s",
                           guid, st, list(payload.keys())[:20] if isinstance(payload, dict) else type(payload).__name__,
                           len(raw_list or []), list((raw_list[0].keys()) if raw_list and isinstance(raw_list[0], dict) else [])[:30])
            return {"items": raw_list or [], "total": total, "page": page, "pagesize": size}
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST_TRACKS] guid=%s err=%s", guid, e)
        return {"items": [], "total": 0, "page": page, "pagesize": size}


async def fetch_kugou_playlist_tracks_full(app_state, guid: str) -> dict:
    if not is_kugou_playlist_guid(guid):
        return {"items": [], "total": 0, "page": 1, "pagesize": 50}
    pid = kugou_playlist_id_from_guid(guid)
    if not pid:
        return {"items": [], "total": 0, "page": 1, "pagesize": 50}

    page_size = 50
    all_items: list[dict] = []
    declared_total = 0
    page = 1

    while True:
        payload = await fetch_kugou_playlist_tracks(app_state, guid, page=page, size=page_size)
        items = payload.get("items") or []
        declared_total = int(payload.get("total") or declared_total)
        if not items:
            break
        all_items.extend(items)
        if len(all_items) >= declared_total:
            break
        if len(items) < page_size:
            break
        page += 1
        if page > 200:
            break

    return {
        "items": all_items,
        "total": declared_total or len(all_items),
        "page": 1,
        "pagesize": page_size,
    }

async def fetch_kugou_feed_tracks(guid: str, page: int = 1, size: int = 50) -> dict:
    """feed guid -> {"items": [raw...], "total": n}；items 可直接喂 build_online_track。"""
    kind, ident = parse_kugou_feed_guid(guid)
    empty = {"items": [], "total": 0, "page": page, "pagesize": size}
    if not kind:
        return empty
    try:
        if kind == "daily":
            payload = await kugou_source.fetch_daily_recommend()
            items = payload.get("items") or []
            if size and size > 0 and page >= 1:
                start = (page - 1) * size
                return {"items": items[start:start + size], "total": len(items),
                        "page": page, "pagesize": size}
            return {"items": items, "total": len(items), "page": 1, "pagesize": len(items)}
        if kind == "rank":
            return await kugou_source.fetch_rank_audio(ident, page=page, size=size)
        return await kugou_source.fetch_collection_tracks(ident, page=page, size=size)
    except Exception as e:
        logger.warning("[KUGOU_FEED] tracks failed guid=%s err=%s", guid, e)
        return empty


async def fetch_kugou_feed_tracks_full(guid: str) -> dict:
    """size=-1 全量。飞牛客户端进歌单默认一次拉全，不接这条就只有第一页。"""
    kind, _ident = parse_kugou_feed_guid(guid)
    if not kind:
        return {"items": [], "total": 0, "page": 1, "pagesize": 0}
    if kind == "daily":
        return await fetch_kugou_feed_tracks(guid, page=1, size=-1)

    page_size = 100
    all_items: list[dict] = []
    declared_total = 0
    page = 1
    while True:
        payload = await fetch_kugou_feed_tracks(guid, page=page, size=page_size)
        items = payload.get("items") or []
        declared_total = int(payload.get("total") or declared_total)
        if not items:
            break
        all_items.extend(items)
        if len(all_items) >= declared_total:
            break
        if len(items) < page_size:
            break
        page += 1
        if page > 30:      # 榜单最多 200 首，这里只是防跑飞
            logger.warning("[KUGOU_FEED] full 停止翻页 page>30 guid=%s got=%d", guid, len(all_items))
            break
    return {"items": all_items, "total": declared_total or len(all_items),
            "page": 1, "pagesize": page_size}


# ===== KuGouMusicApi 源适配（新增）=====
import kugou_source  # noqa: E402

# ===== 启动时从 .env 加载持久化凭证（若存在则优先于环境变量）=====
def resolve_env_file(create: bool = False) -> Path:
    """返回 .env 的读写路径：**配置目录**（/vol1/@appconf/<app>/.env）。

    若设置了 `FNMUSIC_ENV_FILE`（绝对路径），则以它为准 —— 读与写（设置页保存、
    扫码登录回写）都走这一个函数，所以覆盖点只有一处，不会出现"读一个、写另一个"。

    1.0.0 起这里不再有"安装目录旧 .env"的回退分支。依据：本分支以
    fnmusic_ext_kugou **2.1.0** 为基线，2.1.0 起 .env 就在配置目录，
    不存在安装目录里的历史 .env（那是 2.1.1~2.1.2 自迭代期间的中间态，
    无迁移义务）。删掉回退同时也消掉了一类隐患：万一有人往安装目录里
    放一份 .env，旧逻辑会去读它 —— 而安装目录是**可被覆盖安装整体替换**
    的程序目录，读它等于把可变状态放错了地方。
    """
    try:
        if create:
            _ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        logger.warning("resolve_env_file 失败: %s", e)
    return _ENV_FILE


_env_file = resolve_env_file()
if _env_file.exists():
    try:
        _loaded_env = {}
        for _line in _env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _loaded_env[_k.strip()] = _v.strip()
        _KUGOU_KEY_MAP = {
            "FNMUSIC_KUGOU_ENABLED": ("kugou_enabled", "bool"),
            # F-01 的开关必须回读：否则用户在 .env 写 FNMUSIC_FEED=0 后，
            # 只要有人在设置页点一次保存，回读路径就会把它重置成默认 true。
            "FNMUSIC_FEED": ("kugou_feed", "bool"),
            "FNMUSIC_KUGOU_URL": ("kugou_url", "str"),
            "FNMUSIC_KUGOU_QUALITY": ("kugou_quality", "str"),
            "FNMUSIC_KUGOU_TOKEN": ("kugou_token", "str"),
            "FNMUSIC_KUGOU_USERID": ("kugou_userid", "str"),
            "FNMUSIC_KUGOU_DFID": ("kugou_dfid", "str"),
            "FNMUSIC_KUGOU_T1": ("kugou_t1", "str"),
            "FNMUSIC_KUGOU_MID": ("kugou_mid", "str"),
            "FNMUSIC_KUGOU_GUID": ("kugou_guid", "str"),
            "FNMUSIC_KUGOU_DEV": ("kugou_dev", "str"),
            "FNMUSIC_KUGOU_MAC": ("kugou_mac", "str"),
            # 边播边存：网页端保存的这两项必须在这里回读，否则改完路径
            # 重启就"恢复"成默认值（.env 写了但没人读）。
            "FNMUSIC_LIBRARY_DIR": ("library_dir", "str"),
            "FNMUSIC_SAVE_ENABLED": ("save_enabled", "bool"),
            "FNMUSIC_SAVE_DIR": ("save_dir", "str"),
            "FNMUSIC_SAVE_WRITE_TAGS": ("save_write_tags", "bool"),
            "FNMUSIC_SAVE_WRITE_COVER": ("save_write_cover", "bool"),
            "FNMUSIC_SAVE_WRITE_LYRIC": ("save_write_lyric", "bool"),
            "FNMUSIC_SAVE_MARKER_DIR": ("save_marker_dir", "str"),
            "FNMUSIC_LOCAL_FIRST": ("local_first", "bool"),
            # 以下三项 .env 里写了却没人读 → 网页端改完重启就"恢复"默认值。
            "FNMUSIC_SAVE_MAX_BYTES": ("save_max_bytes", "int"),
            "FNMUSIC_SAVE_TIMEOUT_S": ("save_timeout_s", "float"),
            # 搜索超时同理：config_kugou 里有对应项，但一直没人回读，
            # 且 run_proxy.sh 也没 export，所以永远是默认 15s。
            "FNMUSIC_KUGOU_SEARCH_TIMEOUT": ("kugou_search_timeout", "float"),
            # 收藏目录。迁出安装目录后允许用户覆盖，必须能回读。
            # 空值也回读：fav_dir_raw 保持 .env 原值（设置页显示空），
            # fav_dir 为空时回落默认目录（内部读写都用实际路径）。
            "FNMUSIC_FAV_DIR": ("fav_dir_raw", "str"),
        }
        _changed = False
        for _env_k, (_conf_k, _t) in _KUGOU_KEY_MAP.items():
            _allow_empty = _conf_k == "fav_dir_raw"
            if _env_k in _loaded_env and (_loaded_env[_env_k] or _allow_empty):
                _v = _loaded_env[_env_k]
                if _t == "bool":
                    _v = _v.lower() in ("1", "true", "yes")
                elif _t == "int":
                    try:
                        _v = int(float(_v))
                    except (TypeError, ValueError):
                        continue
                elif _t == "float":
                    try:
                        _v = float(_v)
                    except (TypeError, ValueError):
                        continue
                if CONF.get(_conf_k) != _v:
                    CONF[_conf_k] = _v
                    _changed = True
                if _conf_k == "fav_dir_raw":
                    # fav_dir 永远存解析后的实际路径（空 = 默认目录）
                    _eff = _v or os.path.join(_PKG_HOME_DIR, "online_favorites")
                    if CONF.get("fav_dir") != _eff:
                        CONF["fav_dir"] = _eff
                        _changed = True
        # 目录类配置变了要清缓存，否则解析结果会一直用旧路径
        if _changed:
            for _fn in ("_marker_dir_cache",):
                try:
                    globals().get(_fn, {}).clear()
                except Exception:
                    pass
            kugou_source.set_config({
                "kugou_url": CONF["kugou_url"],
                "kugou_quality": CONF["kugou_quality"],
                "kugou_search_timeout": CONF["kugou_search_timeout"],
                "kugou_enabled": CONF["kugou_enabled"],
            })
        logger.info(".env loaded: %s kugou_url=%s token_len=%d userid=%s",
                    _env_file, CONF["kugou_url"],
                    len(CONF["kugou_token"] or ""), CONF["kugou_userid"] or "(none)")
    except Exception as e:
        logger.warning("Failed to load .env: %s", e)

# 将 CONF 当前值注入 kugou_source
kugou_source.set_config({
    "kugou_url": CONF["kugou_url"],
    "kugou_quality": CONF["kugou_quality"],
    "kugou_search_timeout": CONF["kugou_search_timeout"],
    "kugou_enabled": CONF["kugou_enabled"],
    "kugou_token": CONF["kugou_token"],
    "kugou_userid": CONF["kugou_userid"],
    "kugou_dfid": CONF["kugou_dfid"],
    "kugou_t1": CONF["kugou_t1"],
    "kugou_mid": CONF["kugou_mid"],
    "kugou_guid": CONF["kugou_guid"],
    "kugou_dev": CONF["kugou_dev"],
    "kugou_mac": CONF["kugou_mac"],
})


async def fetch_kugou_search(keyword: str, limit: int, page: int = 1) -> dict | None:
    """调 KuGouMusicApi /search，返回统一结果对象，包含 items 和 total。"""
    try:
        return await kugou_source.search(keyword, limit, page)
    except Exception as e:
        logger.warning("kugou search failed: %s", e)
        return None


async def resolve_kugou_url(song_id: str, quality_tier: dict | None = None) -> tuple[str | None, str | None]:
    """调 KuGouMusicApi /song/url，返回 (play_url, ext)。

    quality_tier: 匹配好的 {quality, suffix, ...}；None 则用 CFG 默认档位。
    """
    try:
        return await kugou_source.resolve_url(song_id, quality_tier=quality_tier)
    except Exception as e:
        logger.warning("kugou resolve_url failed: %s", e)
        return None, None


async def resolve_kugou_lyric(song_id: str) -> str:
    """调 KuGouMusicApi 拉歌词文本，失败返回空。"""
    try:
        return await kugou_source.fetch_lyric(song_id)
    except Exception as e:
        logger.warning("kugou fetch_lyric failed: %s", e)
        return ""

_REDACT_KEY_PARTS = ("api_key", "apikey", "token", "secret", "password")

HOP_BY_HOP = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
}

CACHE_EXTS = ("mp3", "flac", "wav", "ogg", "opus", "m4a", "aac", "ape", "wv", "dsf", "dff", "tta")

# 飞牛 Kl() 归一化：mpeg/mp3→mp3，wav/pcm→wav，m4a/aac/mp4→m4a，其余小写原样（flac/ogg/ape/wv…）
_FORMAT_ALIASES = {
    "mp3": "mp3",
    "mpeg": "mp3",
    "mpga": "mp3",
    "flac": "flac",
    "wav": "wav",
    "wave": "wav",
    "pcm": "wav",
    "lpcm": "wav",
    "ogg": "ogg",
    "vorbis": "ogg",
    "opus": "opus",
    "m4a": "m4a",
    "mp4": "m4a",
    "mp4a": "m4a",
    "aac": "m4a",
    "alac": "m4a",
    "ape": "ape",
    "wv": "wv",
    "wavpack": "wv",
    "dsf": "dsf",
    "dff": "dff",
    "dsd": "dsd",
    "tta": "tta",
    "tak": "tak",
    "wma": "wma",
    "aiff": "aiff",
    "aif": "aiff",
}


# 模块级搜索缓存
_SEARCH_CACHE: dict[str, dict] = {}
# 试听音频内存缓存上限，均可 env 覆盖。8 条 × 48MB 是历史默认；机器内存吃紧时
# 把 FNMUSIC_STREAM_CACHE_MAX_BYTES 调小（如 134217728 = 128MB）或调小条数。
_STREAM_CACHE_MAX_ENTRIES = _env_int("FNMUSIC_STREAM_CACHE_ENTRIES", 8)
_STREAM_CACHE_MAX_BYTES = _env_int("FNMUSIC_STREAM_CACHE_MAX_BYTES", 320 * 1024 * 1024)
# 单首进入内存的阈值。历史写死 48MB 会让高音质 FLAC 永远走回源：30MB 能缓存、
# 60MB 不能，音质相近待遇相反，越该被缓存的曲目越得不到缓存。改 env 可调。
_STREAM_CACHE_MAX_FILE_BYTES = _env_int("FNMUSIC_STREAM_CACHE_MAX_FILE_BYTES", 48 * 1024 * 1024)

# guid -> {"body": bytes, "ext": str, "ts": float}
_STREAM_CACHE: dict[str, dict] = {}


# meta 搜索（歌手/专辑/歌单）全量合并结果缓存：
# {"meta:{tag}:{keyword}": {"ts": float, "payload": <合并后的完整 envelope>}}
# payload 恒为未切片的全量；切片在 deepcopy 副本上进行。
_META_CACHE: dict[str, dict] = {}
_META_CACHE_MAX_ENTRIES = 100


def _clean_meta_cache() -> None:
    """写入时若 len(_META_CACHE) > 上限，按 ts 升序砍掉最旧一半。"""
    if len(_META_CACHE) > _META_CACHE_MAX_ENTRIES:
        sorted_keys = sorted(_META_CACHE.keys(), key=lambda k: _META_CACHE[k].get("ts", 0))
        for k in sorted_keys[: len(sorted_keys) // 2]:
            _META_CACHE.pop(k, None)


def _set_meta_cache(key: str, payload: dict, total: int = 0, complete: bool = False) -> None:
    _clean_meta_cache()
    _META_CACHE[key] = {"ts": _SEARCH_CLOCK(), "payload": payload, "total": total, "complete": complete}


def _clean_search_cache() -> None:
    """写入时若 len(_SEARCH_CACHE) > 200，按 ts 升序砍掉最旧一半。"""
    if len(_SEARCH_CACHE) > 200:
        sorted_keys = sorted(_SEARCH_CACHE.keys(), key=lambda k: _SEARCH_CACHE[k].get("ts", 0))
        to_remove = sorted_keys[: len(sorted_keys) // 2]
        for k in to_remove:
            _SEARCH_CACHE.pop(k, None)


def _set_search_cache(keyword: str, entry: dict) -> None:
    _clean_search_cache()
    _SEARCH_CACHE[keyword] = entry


# ==== 搜索防抖 / 世代号 / 分级 TTL / 并发闸（1.0.8）====
# _SEARCH_CLOCK 是注入点：生产恒为 time.time，测试 monkeypatch 成假时钟，
# 从而确定性地推进防抖与 TTL。下面所有"现在"都读它，不直接读 time.time。
_SEARCH_CLOCK = time.time

# scope -> {"keyword": str, "event": asyncio.Event, "gen": int}
_DEBOUNCE_STATE: dict[str, dict] = {}
# 并发闸：(scope, keyword, page, size) -> Future。同源同参并发只发一次上游。
_SEARCH_INFLIGHT: dict[tuple, "asyncio.Future"] = {}


def _search_scope(request: Request) -> str:
    """给请求算来源 scope：优先 X-Forwarded-For 首段，退化 client.host + UA。

    经 nginx 反代时 request.client 大概率是 None，实际退化到按 User-Agent
    区分。单用户 NAS 场景下按 UA 已足够，避免不同客户端互相打断防抖。
    """
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    client = xff.split(",")[0].strip() if xff else ""
    if not client:
        client = (
            request.client.host
            if request.client is not None and getattr(request.client, "host", None)
            else ""
        ) or "unix"
    ua = (request.headers.get("user-agent") or "")[:64]
    return f"{client}|{ua}"


async def _wait_search_debounce(scope: str, keyword: str, first_page: bool) -> int:
    """防抖：首次搜索等待 debounce 窗口；期间来了新关键词就让旧请求失效。

    仅当关键词发生变化时才 bump 世代号并唤醒上一个等待者——相同关键词的
    重复请求 / 翻页不应让在途的同关键词请求失效（否则并发去重会把自己的
    结果判成 stale 而丢弃）。page>1（first_page=False）跳过等待。返回世代号。
    """
    state = _DEBOUNCE_STATE.setdefault(
        scope, {"keyword": "", "event": asyncio.Event(), "gen": 0}
    )
    prev_kw = state.get("keyword") or ""
    changed = prev_kw != keyword
    if changed:
        state["gen"] = int(state.get("gen") or 0) + 1
        # 唤醒上一个等待者（它正 wait 在旧的 event 上），让它自检 stale。
        state["event"].set()
        state["keyword"] = keyword
        state["event"] = asyncio.Event()
    # 必须在等待前捕获本次 gen：等待期间若有更新输入会把 state["gen"] 继续
    # 推高，等待后读到的将是「最新」而非「本次」的世代号，导致旧请求判 stale
    # 恒为假（三个并发请求全都返回最新 gen，谁也不会被丢弃）。
    gen = int(state.get("gen") or 0)
    delay = float(CONF.get("search_debounce_s") or 0)
    if first_page and changed and delay > 0:
        try:
            await asyncio.wait_for(state["event"].wait(), timeout=delay)
        except asyncio.TimeoutError:
            pass  # 窗口内没有更新输入，正常继续
    return gen


def _search_stale(scope: str, gen: int) -> bool:
    """该请求是否已被更新的关键词取代。"""
    state = _DEBOUNCE_STATE.get(scope)
    if not state:
        return False
    return int(state.get("gen") or 0) != gen


def _search_ttl(entry: dict | None) -> float:
    """分级缓存 TTL：空结果 10s、未取满 30s、完整结果 min(cfg, 300)。

    entry 需含 total（合并后条数）与 complete（是否取满）。空/部分结果只
    短暂缓存，避免把 0 结果或连续输入的中间态长期钉死。
    """
    if not isinstance(entry, dict):
        return float(CONF.get("search_empty_ttl") or 10.0)
    total = _read_int(entry.get("total"), 0)
    if total <= 0:
        return float(CONF.get("search_empty_ttl") or 10.0)
    if not entry.get("complete"):
        return float(CONF.get("search_partial_ttl") or 30.0)
    return min(float(CONF.get("search_cache_ttl") or 300.0), 300.0)


def _empty_search_envelope() -> dict:
    """防抖判 stale 时给前端的空信封，形状对齐搜索结果（data.list/total）。"""
    return {"code": 0, "data": {"list": [], "total": 0}}


def _clean_stream_cache() -> None:
    """超出容量时按最近使用时间淘汰；纯内存缓存，不落盘。

    必须在本轮写入之后调用：若先清理再插入，稳态占用 = 上限 + 最后一条
    （8 条 × 48MB 满配时实际 ~472MB，超出配置的 320MB）。清理放插入后，
    刚插入的条目 ts 最新必然存活，稳态严格 <= 上限。
    """
    while len(_STREAM_CACHE) > _STREAM_CACHE_MAX_ENTRIES:
        oldest_guid = min(_STREAM_CACHE, key=lambda k: _STREAM_CACHE[k].get("ts", 0))
        _STREAM_CACHE.pop(oldest_guid, None)
    while True:
        total = sum(len(entry.get("body") or b"") for entry in _STREAM_CACHE.values())
        if total <= _STREAM_CACHE_MAX_BYTES or not _STREAM_CACHE:
            break
        oldest_guid = min(_STREAM_CACHE, key=lambda k: _STREAM_CACHE[k].get("ts", 0))
        _STREAM_CACHE.pop(oldest_guid, None)


def remember_stream_audio(guid: str, body: bytes, ext: str) -> None:
    """试听缓冲缓存到内存；进程重启即失效。"""
    if not guid or not body or len(body) < 1024:
        return
    if len(body) > _STREAM_CACHE_MAX_FILE_BYTES:
        # 这条 return 曾经是"静默失效"的源头：2.1.5 的归档路径以内存缓存为
        # **唯一**字节来源，超过这个上限的曲目（高音质 FLAC 常见）于是
        # 永远存不下来，日志里一行都不留。
        # 现在归档改为由调用方直传字节（见 _finalize_archive_meta 的 body 参数），
        # 这里只说明"为什么没进缓存"，不再影响是否落盘。
        logger.warning(
            "[STREAM_CACHE] skip oversize guid=%s size=%d > %d（只影响内存缓存，归档走直传）",
            guid, len(body), _STREAM_CACHE_MAX_FILE_BYTES,
        )
        return
    _STREAM_CACHE[guid] = {
        "body": body,
        "ext": (ext or "mp3").lower(),
        "ts": time.time(),
    }
    _clean_stream_cache()  # 插入后清理，保证稳态 <= 上限
    logger.warning("[STREAM_CACHE] remembered guid=%s size=%d ext=%s entries=%d", guid, len(body), ext, len(_STREAM_CACHE))


def get_stream_audio(guid: str) -> bytes | None:
    entry = _STREAM_CACHE.get(guid)
    if not entry:
        return None
    body = entry.get("body")
    if body:
        entry["ts"] = time.time()
        logger.warning("[STREAM_CACHE] hit guid=%s size=%d", guid, len(body))
        return body
    return None


_STREAM_LYRIC_CACHE: dict[str, dict] = {}
_STREAM_LYRIC_MAX_ENTRIES = 200
_STREAM_LYRIC_MAX_BYTES = 8 * 1024 * 1024  # 8 MB，条数上限通常先绑定


def _clean_stream_lyric_cache() -> None:
    """超出容量时按最近使用时间淘汰，与 _STREAM_CACHE 同构。

    历史上这个缓存只写不删，是全系统唯一零淘汰的内存缓存：每播一首加
    一条、永不回收，长运行下 RSS 单调增长。补与音频缓存一致的条数 +
    字节双上限。条数通常先绑定（常规歌词 ~2KB，200 条约 400KB）；
    字节上限只在极端情况下（单条接近 256KB 上限）才起作用。
    """
    while len(_STREAM_LYRIC_CACHE) > _STREAM_LYRIC_MAX_ENTRIES:
        oldest_guid = min(_STREAM_LYRIC_CACHE, key=lambda k: _STREAM_LYRIC_CACHE[k].get("ts", 0))
        _STREAM_LYRIC_CACHE.pop(oldest_guid, None)
    while True:
        total = sum(len(e.get("text") or "") for e in _STREAM_LYRIC_CACHE.values())
        if total <= _STREAM_LYRIC_MAX_BYTES or not _STREAM_LYRIC_CACHE:
            break
        oldest_guid = min(_STREAM_LYRIC_CACHE, key=lambda k: _STREAM_LYRIC_CACHE[k].get("ts", 0))
        _STREAM_LYRIC_CACHE.pop(oldest_guid, None)


def remember_stream_lyric(guid: str, text: str) -> None:
    """歌词只缓存到进程内，不落盘（避免污染曲库目录、避免 sidecar 丢失）。"""
    if not guid or not text:
        return
    if len(text) > 256 * 1024:
        return
    _STREAM_LYRIC_CACHE[guid] = {"text": text, "ts": time.time()}
    # 清理放在插入之后：否则稳态容量 = 上限 + 最后一条（与 _STREAM_CACHE 相反）。
    _clean_stream_lyric_cache()
    logger.warning("[STREAM_LYRIC_CACHE] remembered guid=%s size=%d entries=%d", guid, len(text), len(_STREAM_LYRIC_CACHE))


def get_stream_lyric(guid: str) -> str:
    """命中返回歌词并刷新最近使用时间（LRU 依据），未命中返回空串。"""
    entry = _STREAM_LYRIC_CACHE.get(guid)
    if not entry:
        return ""
    text = entry.get("text")
    if text:
        entry["ts"] = time.time()
        return text
    return ""


# === 本地封面缓存：coverId=guid 的解析结果进程内记忆，避免每张封面都回源 metadata + 酷狗搜索 ===

_LOCAL_COVER_URL_TTL_S = 24 * 3600
_LOCAL_COVER_URL_CACHE: dict[str, tuple[float, str]] = {}


def remember_local_cover_url(guid: str, url: str) -> None:
    """记住本地曲子的封面 URL 模板。url 为空时不写缓存，
    以便每次都能重新解析（避免一次失败长期锁定空字符串）。"""
    if not guid or not url:
        return
    _LOCAL_COVER_URL_CACHE[guid] = (time.time() + _LOCAL_COVER_URL_TTL_S, url)


def remembered_local_cover_url(guid: str) -> str | None:
    """命中未过期缓存返回 URL 模板，未命中或过期返回 None。

    缓存的是未替换 {size} 占位符的原始 URL，取出后需再用
    _fill_cover_size 按本次请求填尺寸。失败不缓存，每次都会重新解析。
    """
    entry = _LOCAL_COVER_URL_CACHE.get(guid)
    if not entry:
        return None
    expire_at, url = entry
    if expire_at <= time.time():
        _LOCAL_COVER_URL_CACHE.pop(guid, None)
        return None
    return url



def play_format_from_ext(ext: str | None) -> str:
    raw = (ext or "mp3").strip().lower().lstrip(".")
    if raw.startswith("audio/"):
        raw = raw.split("/", 1)[-1]
    return _FORMAT_ALIASES.get(raw, raw or "mp3")


def filter_headers(headers: Any, exclude_keys: set | None = None) -> dict:
    exclude = HOP_BY_HOP | {k.lower() for k in (exclude_keys or set())}
    return {k: v for k, v in headers.items() if k.lower() not in exclude}


def copy_incoming_headers(request: Request) -> dict:
    """透传鉴权 Cookie / Token。Starlette 头名为小写，需显式回填以免丢失 music-token。"""
    headers = filter_headers(request.headers, exclude_keys={"host", "content-length"})
    headers["accept-encoding"] = "identity"
    for key in ("cookie", "authorization", "x-trim-music-temp-token"):
        val = request.headers.get(key)
        if val:
            headers[key] = val
    return headers


def get_by_path(d: Any, path: str) -> Any:
    curr = d
    for p in path.split("."):
        if isinstance(curr, dict) and p in curr:
            curr = curr[p]
        else:
            return None
    return curr


def _kugou_item_matches_local(item: dict, title: str, artist: str, duration: float) -> tuple[int, int, int, int, bool, float, str, str]:
    """按歌名/歌手/时长给酷狗候选打分。

    返回 (score, dur_rank, title_rank, matched, dur_diff, cand_title, cand_artist)。
    matched=True 表示可以作为"同款"版本：
      - 本地同时有歌名和歌手时，必须两者都命中（只同名不同人的不算）；
      - 本地只有其中一个时，要求那一个命中。
    """
    it_title = str(item.get("title") or item.get("FileName") or "").strip()
    it_artist = str(item.get("artist") or item.get("SingerName") or "").strip()
    try:
        it_dur = float(item.get("duration_s") or item.get("Duration") or 0)
    except Exception:
        it_dur = 0.0
    diff = abs(it_dur - duration) if duration > 0 and it_dur > 0 else 1e9
    score = 0
    title_hit = False
    if it_title and title and it_title == title:
        score += 1000
        title_hit = True
    elif it_title and title and it_title in title:
        score += 600
        title_hit = True
    elif it_title and title and title in it_title:
        score += 500
        title_hit = True
    artist_hit = False
    if it_artist and artist and it_artist == artist:
        score += 800
        artist_hit = True
    elif it_artist and artist and it_artist in artist:
        score += 450
        artist_hit = True
    elif it_artist and artist and artist in it_artist:
        score += 350
        artist_hit = True
    if diff <= 0.5:
        score += 2000
    elif diff <= 1.5:
        score += 1200
    elif diff <= 3.0:
        score += 600
    elif diff <= 5.0:
        score += 200
    if title and artist:
        matched = title_hit and artist_hit
    elif title:
        matched = title_hit
    elif artist:
        matched = artist_hit
    else:
        matched = False
    return (score, 0 if diff <= 1.5 else 1, 0 if it_title == title else 1, matched, diff, it_title, it_artist)


async def _kugou_candidates(keywords: str, limit: int = 30) -> list[dict]:
    """搜酷狗返回统一格式候选；失败或空都返回空列表。"""
    try:
        candidates = await kugou_source.search(keywords, limit=limit, page=1)
    except Exception as e:
        logger.warning("[KUGOU_SEARCH] error keywords=%r err=%s", keywords, e)
        return []
    items = (candidates or {}).get("items") or [] if isinstance(candidates, dict) else []
    return [x for x in items if isinstance(x, dict)]


async def fetch_kugou_album_for_local_track(title: str, artist: str, duration: float) -> str:
    """按本地曲目的 title/artist/duration 回源酷狗，拿匹配候选的专辑名。

    封面回写专用：官方 /track/metadata 支持 album 字段更新，但上游
    track.album 经常为空。用与歌词回落同一套评分逻辑（_kugou_candidates
    + _kugou_item_matches_local），取命中候选的 album 字段强制覆盖。

    命中候选且专辑名非空才返回；搜索空结果、候选均未匹配、匹配但
    专辑名为空，都返回 ""，由调用方降级为 upstream track.album。
    """
    if not CONF.get("kugou_enabled", True):
        return ""
    keywords = " ".join(x for x in [title, artist] if x and str(x).strip()).strip()
    if not keywords:
        return ""
    try:
        items = await _kugou_candidates(keywords, limit=30)
        if not items:
            return ""
        scored: list[tuple[tuple, dict]] = []
        for idx, item in enumerate(items):
            scored.append((_kugou_item_matches_local(item, title, artist, duration)[:3] + (-idx,), item))
        scored.sort(key=lambda x: x[0], reverse=True)
        for _, item in scored:
            matched = _kugou_item_matches_local(item, title, artist, duration)[3]
            if not matched:
                continue
            album = str(item.get("album") or "").strip()
            if album:
                logger.warning(
                    "[KUGOU_ALBUM_MATCH] keywords=%r -> album=%r cand=%r/%r dur_diff=%.3f",
                    keywords, album, item.get("title"), item.get("artist"),
                    _kugou_item_matches_local(item, title, artist, duration)[4],
                )
                return album
        logger.warning("[KUGOU_ALBUM_MATCH] no match keywords=%r items=%d", keywords, len(items))
        return ""
    except Exception as e:
        logger.warning("[KUGOU_ALBUM_MATCH] err keywords=%r err=%s:%s", keywords, type(e).__name__, e)
        return ""


async def fetch_local_lyric_by_keywords(title: str, artist: str, duration: float = 0.0) -> str:
    """仅用于飞牛本地歌：先搜酷狗候选，再按相关度和时长匹配取歌词。"""
    if not CONF.get("kugou_enabled", True):
        return ""
    keywords = " ".join(x for x in [title, artist] if x and str(x).strip()).strip()
    if not keywords:
        return ""

    try:
        items = await _kugou_candidates(keywords, limit=30)
        if not items:
            logger.warning("[LYRIC_FALLBACK] search empty keywords=%r", keywords)
            return ""
        scored = []
        for idx, item in enumerate(items):
            scored.append((_kugou_item_matches_local(item, title, artist, duration)[:3] + (-idx,), item))
        scored.sort(key=lambda x: x[0], reverse=True)
        ranked = [item for _, item in scored]
        selected = ranked[0]
        sid = str(selected.get("id") or "").split(":", 1)[-1].strip()
        if not sid:
            logger.warning("[LYRIC_FALLBACK] selected no hash keywords=%r items=%d", keywords, len(items))
            return ""
        lyric_text = await kugou_source.fetch_lyric(sid)
        logger.warning(
            "[LYRIC_FALLBACK] selected hash=%s title=%r artist=%r duration=%s lyrics_len=%d candidates=%d total=%s",
            sid,
            selected.get("title"),
            selected.get("artist"),
            selected.get("duration_s"),
            len(lyric_text),
            len(items),
        )
        return lyric_text
    except Exception as e:
        logger.warning("[LYRIC_FALLBACK] error keywords=%r err=%s", keywords, e)
        return ""


def _cover_url_from_item(item: dict) -> str:
    """取统一格式候选里的封面 URL。6c7213d 后 cover 字段已被拍平，按优先级取值。"""
    for key in ("union_cover", "cover_url", "cover", "image", "coverUrl", "picUrl"):
        value = item.get(key)
        if value:
            return str(value).strip()
    return ""


async def _local_audio_metadata(request: Request, client: httpx.AsyncClient, guid: str) -> tuple[str, str, float]:
    """回查上游 metadata 取歌名/歌手/时长；失败返回空。"""
    try:
        meta_req = client.build_request(
            "GET",
            f"/music/api/v1/track/metadata?guid={quote(guid, safe='')}",
            headers=copy_incoming_headers(request),
        )
        meta_resp = await client.send(meta_req)
        if meta_resp.status_code != 200:
            logger.warning("[STATIC_COVER] metadata probe http=%d guid=%s", meta_resp.status_code, guid)
            return "", "", 0.0
        meta_payload = meta_resp.json()
        if not isinstance(meta_payload, dict):
            return "", "", 0.0
        return _extract_local_lyric_meta(meta_payload)
    except Exception as e:
        logger.warning("[STATIC_COVER] metadata probe error guid=%s err=%s", guid, e)
        return "", "", 0.0


def _tags_from_local_audio(audio_path: str) -> tuple[str, str]:
    """读本地音频标签里的歌名/歌手；metadata 拿不到时用它兜底。"""
    if not audio_path or not os.path.exists(audio_path) or os.path.getsize(audio_path) <= 0:
        return "", ""
    try:
        from mutagen import File as MutagenFile
        audio = MutagenFile(audio_path, easy=True)
        if audio is None or getattr(audio, "tags", None) is None:
            return "", ""
        tags = audio.tags
        title = ""
        artist = ""
        for name in ("title", "songname", "song", "name"):
            val = getattr(tags, name, None)
            if val:
                try:
                    title = str(val[0]) if isinstance(val, (list, tuple)) else str(val)
                except Exception:
                    title = str(val)
                break
        for name in ("artist", "singer", "albumartist", "performer", "author"):
            val = getattr(tags, name, None)
            if val:
                try:
                    artist = str(val[0]) if isinstance(val, (list, tuple)) else str(val)
                except Exception:
                    artist = str(val)
                break
        if not title:
            stem = os.path.basename(os.path.splitext(audio_path)[0])
            if " - " in stem:
                a, t = stem.split(" - ", 1)
                artist = artist or a.strip()
                title = t.strip()
            else:
                title = stem.strip()
        return title.strip(), artist.strip()
    except Exception as e:
        logger.warning("[STATIC_COVER] read tags failed path=%s err=%s", audio_path, e)
        return "", ""


def _local_art_file(audio_path: str) -> str | None:
    """查音频同目录的 .cover.jpg / .cover.png / .jpg 封面文件。"""
    if not audio_path:
        return None
    stem = os.path.splitext(audio_path)[0]
    for name in (stem + ".cover.jpg", stem + ".cover.png", stem + ".jpg", stem + ".jpeg", stem + ".png"):
        if os.path.exists(name) and os.path.getsize(name) > 0:
            return name
    return None


_ART_EXT_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".bmp": "image/bmp",
}


def _local_sidecar_art_response(guid: str) -> Response | None:
    """本地音频同目录有封面文件时直接同源返回，不必打酷狗。"""
    audio_path = find_cache_file(guid)
    art_path = _local_art_file(audio_path) if audio_path else None
    if not art_path:
        return None
    try:
        data = open(art_path, "rb").read()
    except Exception as e:
        logger.warning("[STATIC_COVER] read sidecar art failed path=%s err=%s", art_path, e)
        return None
    if not data:
        return None
    mime = _ART_EXT_MIME.get(os.path.splitext(art_path)[1].lower(), "image/jpeg")
    logger.warning("[STATIC_COVER] sidecar art served guid=%s path=%s bytes=%d", guid, art_path, len(data))
    return Response(
        content=data,
        status_code=200,
        media_type=mime,
        headers={
            "Cache-Control": "public, max-age=86400",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


def _extract_artist_payload(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("name") or value.get("artist") or value.get("singer") or "").strip()
    if isinstance(value, (list, tuple)) and value:
        parts = [ _extract_artist_payload(item) for item in value ]
        return "/".join(x for x in parts if x)
    return str(value).strip()


def _extract_local_lyric_meta(payload: dict) -> tuple[str, str, float]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return "", "", 0.0
    title = str(data.get("title") or data.get("name") or "").strip()
    artist = _extract_artist_payload(data.get("artist") or data.get("singer") or data.get("artists") or data.get("albumArtist") or data.get("album_artists"))
    if not title or not artist:
        track = data.get("track")
        if isinstance(track, dict):
            title = title or str(track.get("title") or track.get("name") or "").strip()
            artist = artist or _extract_artist_payload(track.get("artist") or track.get("singer") or track.get("artists") or track.get("albumArtist"))
        inner = track.get("track") if isinstance(track, dict) else None
        if not artist and isinstance(inner, dict):
            artist = _extract_artist_payload(inner.get("artist") or inner.get("singer") or inner.get("artists") or inner.get("albumArtist"))
    if not artist and isinstance(data.get("album"), dict):
        artist = _extract_artist_payload(data["album"].get("artists") or data["album"].get("artist") or data["album"].get("singer"))
    duration = 0.0
    for path in (
        ["data", "duration_s"],
        ["data", "duration"],
        ["data", "durationMs"],
        ["data", "track", "duration_s"],
        ["data", "track", "duration"],
        ["data", "track", "durationMs"],
        ["track", "duration_s"],
        ["track", "duration"],
    ):
        raw = get_by_path(payload, ".".join(path))
        try:
            if raw is None or raw == "":
                continue
            val = float(raw)
            if val <= 0:
                continue
            if val > 10000:
                val = val / 1000.0
            duration = val
            break
        except (TypeError, ValueError):
            continue
    return title, artist, duration


async def fetch_local_lyric_for_guid(request: Request, client: httpx.AsyncClient, guid: str) -> str:
    """本地歌歌词只在 lyric/list 内获取：用 metadata 解析标题/歌手/时长后搜酷狗。"""
    if not guid:
        return ""
    meta_req = client.build_request(
        "GET",
        f"/music/api/v1/track/metadata?guid={quote(guid, safe='')}",
        headers=copy_incoming_headers(request),
    )
    meta_resp = await client.send(meta_req)
    if meta_resp.status_code != 200:
        logger.warning("[LYRIC_FALLBACK] lyric/list metadata probe failed guid=%s http=%s", guid, meta_resp.status_code)
        return ""
    try:
        meta_payload = meta_resp.json()
    except Exception:
        logger.warning("[LYRIC_FALLBACK] lyric/list metadata probe bad json guid=%s", guid)
        return ""
    if not isinstance(meta_payload, dict):
        return ""
    title, artist, duration = _extract_local_lyric_meta(meta_payload)
    if not (title and artist):
        logger.warning("[LYRIC_FALLBACK] lyric/list metadata no title/artist guid=%s title=%r artist=%r duration=%s", guid, title, artist, duration)
        return ""
    text = await fetch_local_lyric_by_keywords(title, artist, duration)
    if text:
        write_lyric_cache(guid, text, title=title, artist=artist)
        logger.warning("[LYRIC_FALLBACK] lyric/list fetched from metadata guid=%s title=%r artist=%r duration=%s len=%d", guid, title, artist, duration, len(text))
    else:
        logger.warning("[LYRIC_FALLBACK] lyric/list fetched empty from metadata guid=%s title=%r artist=%r duration=%s", guid, title, artist, duration)
    return text


def _existing_local_lyric(payload: dict) -> str:
    for path in (
        ["lyric"],
        ["data", "lyric"],
        ["data", "track", "lyric"],
        ["data", "track", "track", "lyric"],
        ["track", "lyric"],
        ["data", "list", "0", "lyric"],
        ["data", "items", "0", "lyric"],
        ["data", "track", "items", "0", "lyric"],
    ):
        val = get_by_path(payload, ".".join(path))
        if val:
            return str(val).strip()
    return ""


async def forward_upstream_with_local_lyric_fallback(
    request: Request,
    client: httpx.AsyncClient,
    local_cover_guid: str = "",
    on_local_payload: Callable[[dict], None] | None = None,
) -> Response:
    """透传上游；本地歌 metadata 强制 hasLyric=True，避免前端首次播放不请求歌词。

    local_cover_guid 非空时（本地曲目）同步补 data.track.coverId = 该 guid；
    歌词路由不传，行为不变。

    on_local_payload：上游 code==0 时回调原 payload（供本地缺封面时安排后台
    上传换官方 coverId）；回调异常不影响主流程。
    """
    payload_or_resp = await fetch_upstream_envelope(request, client)
    if isinstance(payload_or_resp, Response):
        return payload_or_resp
    payload = payload_or_resp
    headers = payload.pop("_ext_headers", {})
    if not isinstance(payload, dict) or payload.get("code") != 0:
        return JSONResponse(content=payload, status_code=payload_or_resp_status(payload), headers=headers or None)
    force_has_lyric_true(payload)
    if local_cover_guid:
        fill_local_metadata_cover_id(payload, local_cover_guid)
    if on_local_payload is not None:
        try:
            on_local_payload(payload)
        except Exception as e:
            logger.warning("[COVERUPLOAD] on_local_payload err=%s:%s", type(e).__name__, e)
    return JSONResponse(content=payload, status_code=payload_or_resp_status(payload), headers=headers or None)


def force_has_lyric_true(payload: dict) -> None:
    """把 metadata/lyric 上游响应里所有可能的 hasLyric 字段强制置为 true。"""
    payload["data"]["track"]["hasLyric"] = True


def fill_local_metadata_cover_id(payload: dict, guid: str) -> None:
    """本地曲目透传飞牛后补 data.track.coverId。

    本地 guid 无 online: 前缀，track_metadata 走上游分支；上游的
    data.track 不保证带 coverId，前端按 track.coverId 取封面时会拿不到，
    因此用歌曲自身 guid 兜底（本地封面链路本就按 guid 解析）。
    已有非空 coverId 时不覆盖，避免改掉上游返回的有效值。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return
    track = data.get("track")
    if not isinstance(track, dict):
        return
    if str(track.get("coverId") or "").strip():
        return
    # 优先用已上传换到的官方 coverId（前端用它请求 /static/cover 直接命中飞牛
    # 官方封面）；未换到则退回自身 guid（本地封面链路本就按 guid 解析）。
    track["coverId"] = cover_id_from_cache(guid) or guid


def _fill_cover_id(item: dict, prefix: str = "") -> bool:
    """把空 coverId 兜底为该项自身 guid（可带实体类型前缀）。返回是否写入。

    本地实体无封面/无内嵌封面标签时上游标 coverId=null（甚至直接缺键），
    前端按 coverId 取封面拿不到；用自身 guid 兜底（本地封面链路本就按
    guid 解析）。线上实体 guid 形如 online:kugou:track:<id>，同样能被封面
    路由识别，故不分线上/线下统一兜底。已有非空 coverId 时不覆盖。

    prefix：实体封面加类型前缀（artist: / album:），曲目留空。前缀让封面
    路由能区分同构的 32 位 hex guid 到底是曲目还是歌手/专辑。
    """
    guid = str(item.get("guid") or "").strip()
    if not guid:
        return False
    if item.get("coverId") in (None, ""):
        item["coverId"] = f"{prefix}{guid}"
        return True
    return False


def fill_local_track_list_cover_ids(payload: dict) -> None:
    """补 data.list[] 下空的 coverId，填为本项自身的 guid。

    track/list、play-history/list、track/genre-detail/list 共用（均为曲目
    列表，data.list[] 元素为 track）。本地曲目没有专辑封面/内嵌
    封面标签时上游标 coverId=null，前端按 coverId 取封面会拿不到；
    用歌曲自身 guid 兜底（本地封面链路本就按 guid 解析）。线上曲目
    guid 形如 online:kugou:track:<id>，同样能被封面路由识别，故不分
    线上/线下统一兜底。已有非空 coverId 时不覆盖。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return
    list_obj = data.get("list")
    if not isinstance(list_obj, list):
        return
    for item in list_obj:
        if isinstance(item, dict):
            _fill_cover_id(item)


def fill_detail_cover_id(payload: dict, kind: str = "track") -> None:
    """补 detail 接口顶层 data.coverId，填为 data.guid（按实体类型加前缀）。

    artist/detail 与 album/detail 的 data 是实体对象本身（非 list），
    无封面时上游标 coverId=null，歌手/专辑头像位空白。补法与 list 类
    接口一致：用实体自身 guid 兜底，非空不覆盖。

    kind 由调用方路由声明（artist / album / track），不再从返回体字段猜：
    歌手和专辑详情都可能带 trackCount，字段判定不可靠。kind=artist 写
    coverId=artist:<guid>，kind=album 写 album:<guid>，曲目不加前缀。
    同一 payload 的 data.list[]（如专辑详情内嵌曲目）永远是曲目，不加前缀。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return
    prefix = COVER_KIND_PREFIX.get(kind, "")
    _fill_cover_id(data, prefix=prefix)
    list_obj = data.get("list")
    if isinstance(list_obj, list):
        for item in list_obj:
            if isinstance(item, dict):
                _fill_cover_id(item)


def fill_artist_list_cover_ids(payload: dict) -> None:
    """补 /artist/list 的 data.list[] 空 coverId，填为 artist:<guid>。

    歌手列表项的实体 guid 与本地曲目 guid 都是 32 位 hex，格式同构。
    补成裸 guid 会让 /static/cover 按曲目链路解析（音频目录找封面，必空）；
    必须写 artist: 前缀，封面路由才能进 step2-entity 取歌手头像。
    已有非空 coverId 不覆盖（上游 10.7+ 自带 artist: 前缀时保持原样，
    也不会双重前缀，因为 _fill_cover_id 只在空值时写入）。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return
    list_obj = data.get("list")
    if not isinstance(list_obj, list):
        return
    for item in list_obj:
        if isinstance(item, dict):
            _fill_cover_id(item, prefix=_LOCAL_ARTIST_COVER_PREFIX)


def fill_album_list_cover_ids(payload: dict) -> None:
    """补 /album/list 的 data.list[] 空 coverId，填为 album:<guid>。

    与 fill_artist_list_cover_ids 同构：专辑实体 guid 与本地曲目 guid
    同为 32 位 hex，补成裸 guid 会被 /static/cover 按曲目链路解析。
    非空不覆盖，上游自带 album: 前缀时保持原样，不会双重前缀。
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return
    list_obj = data.get("list")
    if not isinstance(list_obj, list):
        return
    for item in list_obj:
        if isinstance(item, dict):
            _fill_cover_id(item, prefix=_LOCAL_ALBUM_COVER_PREFIX)


def payload_or_resp_status(payload: dict) -> int:
    return int(payload.get("_ext_status") or 200)


def set_by_path(d: dict, path: str, val: Any):
    parts = path.split(".")
    curr = d
    for p in parts[:-1]:
        if p not in curr or not isinstance(curr[p], dict):
            curr[p] = {}
        curr = curr[p]
    curr[parts[-1]] = val


def extract_keyword(request: Request) -> str:
    """前端打包用 q，部分调用/验收用 keyword。"""
    params = request.query_params
    return (params.get("keyword") or params.get("q") or params.get("query") or "").strip()


def online_guid_from_item(item: dict) -> str:
    raw_id = str(item.get("id") or "")
    src = str(item.get("source") or "")
    if raw_id.startswith("online:"):
        return raw_id
    if ":" in raw_id:
        return f"online:{raw_id}"
    return f"online:{src}:{raw_id}"


def song_id_from_online_guid(guid: str) -> str:
    # "online:kugou:HASH" -> "HASH"（剥掉 online: 和 source: 两层前缀）
    if not guid:
        return ""
    if guid.startswith("online:"):
        rest = guid[len("online:"):]
        if ":" in rest:
            rest = rest.split(":", 1)[-1]
        return rest
    # 无前缀时也兼容 "kugou:HASH"
    if guid.startswith("kugou:"):
        return guid.split(":", 1)[-1]
    return guid


# 本地实体封面 coverId 前缀。
#
# 本地歌手/专辑的实体 guid 与本地曲目 guid 都是 32 位 hex，格式完全同构，
# 无法靠格式或字段猜实体类型（靠 trackCount 猜在歌手详情上不稳定，已验证失效）。
# 用 entity: 前缀显式标记类型：fill_detail_cover_id 由路由声明实体类型后写前缀，
# 前端按普通字符串透传 coverId，代理内部即可确定性地选择封面链路。
#   artist:<guid>  -> 本地歌手头像
#   album:<guid>   -> 本地专辑封面
#   <guid>         -> 本地曲目（保持原有裸 guid 格式，行为不变）
_LOCAL_ARTIST_COVER_PREFIX = "artist:"
_LOCAL_ALBUM_COVER_PREFIX = "album:"
_LOCAL_ENTITY_COVER_PREFIXES = (_LOCAL_ARTIST_COVER_PREFIX, _LOCAL_ALBUM_COVER_PREFIX)




def is_local_artist_cover_id(cover_id: str | None) -> bool:
    """coverId 是否为本地歌手封面。"""
    return str(cover_id or "").startswith(_LOCAL_ARTIST_COVER_PREFIX)


def local_artist_guid_from_cover_id(cover_id: str) -> str:
    """从本地歌手 coverId 还原实体 guid；非该格式返回空串。"""
    raw = str(cover_id or "")
    return raw[len(_LOCAL_ARTIST_COVER_PREFIX):].strip() if is_local_artist_cover_id(raw) else ""


def is_local_album_cover_id(cover_id: str | None) -> bool:
    """coverId 是否为本地专辑封面。"""
    return str(cover_id or "").startswith(_LOCAL_ALBUM_COVER_PREFIX)


def local_album_guid_from_cover_id(cover_id: str) -> str:
    """从本地专辑 coverId 还原实体 guid；非该格式返回空串。"""
    raw = str(cover_id or "")
    return raw[len(_LOCAL_ALBUM_COVER_PREFIX):].strip() if is_local_album_cover_id(raw) else ""


COVER_KIND_PREFIX = {
    "artist": _LOCAL_ARTIST_COVER_PREFIX,
    "album": _LOCAL_ALBUM_COVER_PREFIX,
    "track": "",
}


def is_online_guid(guid: str) -> bool:
    return bool(guid) and guid.startswith("online:")


def source_from_online_guid(guid: str) -> str:
    parts = (guid or "").split(":")
    return parts[1] if len(parts) >= 3 else ""

async def fetch_kugou_artist_search(app_state, keyword: str, page: int = 1, size: int = 24) -> dict:
    """酷狗歌手搜索 -> 飞牛 /music/api/v1/search/artist。

    数据源：KuGouMusicApi /search?keywords=<keyword>&page=&pagesize=&type=author。

    字段映射（实测 q=本兮 total=10；本接口字段是**大写首字母**风格，
    和 type=album 的小写字段完全不同，不能复用 search_albums_raw）：
      AuthorId     -> guid = online:kugou:artist:<id>（拼接格式，不用 kugou_artist_guid 的 hash）
      AuthorName   -> name
      Avatar(240)  -> 不使用；coverId = guid，封面走 /static/cover 的
                     online:kugou:artist:<id> 解析链
      AudioCount   -> trackCount（歌曲数）
      AlbumCount   -> albumCount（专辑数）

    Heat/FansNum 不作为评分依据：飞牛的 score 是 0~10 的相关度分（例 9.74），
    Heat 是千万级热度、FansNum 是百万级粉丝数，直接归一会失真。
    改用「精确匹配加权 + 递减」的合成分，保证结果在 0~10 区间且单调不升。
    """
    kw = str(keyword or "").strip()
    if not kw:
        return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
    try:
        async with kugou_source._client() as c:
            r = await c.get(
                "/search",
                params={"keywords": kw, "page": page, "pagesize": size, "type": "author"},
            )
            if r.status_code != 200:
                logger.warning("[KUGOU_ARTIST_SEARCH] http=%s kw=%r body=%r",
                               r.status_code, kw, r.text[:200])
                return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
            body = r.json()
            # 先 error_code 后 status（status=0 是失败态），见 kugou_source.envelope_state
            if kugou_source.envelope_state(body) != "valid":
                logger.warning("[KUGOU_ARTIST_SEARCH] %s kw=%r errmsg=%r",
                               kugou_source.envelope_detail(body), kw, body.get("error_msg"))
                return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
            data = body.get("data") or {}
            lists = data.get("lists") or [] if isinstance(data, dict) else []
            lists = [x for x in lists if isinstance(x, dict)] if isinstance(lists, list) else []
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_SEARCH] error kw=%r err=%s", kw, e)
        return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}

    artist_list: list[dict[str, Any]] = []
    for idx, it in enumerate(lists):
        artist_id = str(it.get("AuthorId") or it.get("author_id")
                        or it.get("AuthorID") or "").strip()
        if not artist_id or artist_id == "0":
            continue
        name = str(it.get("AuthorName") or it.get("author_name") or "").strip()
        if not name:
            continue

        ts = int(time.time())
        try:
            track_count = int(it.get("AudioCount") or 0)
        except (TypeError, ValueError):
            track_count = 0
        try:
            album_count = int(it.get("AlbumCount") or 0)
        except (TypeError, ValueError):
            album_count = 0

        # 评分：精确同名满分 10.0；其余按位置递减，保留酷狗原始排序。
        # 前缀命中与无关命中不分支：idx=21 时 8.0-21*0.05=6.95 会与更高 idx 的
        # 8.0 分支产生交错，反而打乱位置顺序，故只用一条递减公式。
        score = 10.0 if name == kw else round(10.0 - (idx + 1) * 0.05, 6)
        score = round(max(0.1, min(10.0, score)), 6)

        artist_list.append({
            # 拼接格式，与 coverId 同值。不用 kugou_artist_guid()——那个返 hash，
            # 会导致 guid 与 coverId 不一致，飞牛侧无法用 coverId 反查同一歌手。
            "guid": kugou_artist_cover_guid(artist_id),
            "name": name,
            "coverId": kugou_artist_cover_guid(artist_id),
            "createdAt": ts,
            "updatedAt": ts,
            "trackCount": track_count,
            "albumCount": album_count,
            "score": score,
        })

    logger.warning("[KUGOU_ARTIST_SEARCH] kw=%r page=%d got=%d total=%d",
                   kw, page, len(artist_list), total)
    return {
        "code": 0,
        "msg": "",
        "data": {
            "list": artist_list,
            "total": total if total > 0 else len(artist_list),
        },
    }


async def fetch_kugou_album_search(app_state, keyword: str, page: int = 1, size: int = 24) -> dict:
    """酷狗专辑搜索 -> 飞牛 /music/api/v1/search/album。

    数据源：KuGouMusicApi /search?keywords=<keyword>&page=&pagesize=&type=album。
    字段映射（实测 张杰 total=500）：
      albumid      -> guid = online:kugou:album:<id>
      albumname    -> name
      img(240 URL) -> 不使用；coverId = guid，封面走 /static/cover 的
                     online:kugou:album:<id> 解析链（/album/detail sizable_cover）
      publish_time -> releaseDate（已是 YYYY-MM-DD）+ createdAt/updatedAt
      songcount    -> trackCount
      singers[]    -> artists[]（带真实歌手 ID）

    score：酷狗搜索不回传相关度分。给一个递减值，保证按 score 降序排序时
    酷狗自身的结果顺序不被打乱（前端若依赖 score 排序不至于跳序）。

    barcode：酷狗无 ISBN，固定 null（飞牛格式允许 null）。
    """
    try:
        result = await kugou_source.search_albums_raw(keyword, limit=size, page=page)
    except Exception as e:
        logger.warning("[KUGOU_ALBUM_SEARCH] search/type=album error kw=%r err=%s", keyword, e)
        return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}

    lists = result.get("lists") or []
    album_list: list[dict[str, Any]] = []
    for idx, it in enumerate(lists):
        if not isinstance(it, dict):
            continue
        album_id = str(it.get("albumid") or it.get("album_id") or "").strip()
        if not album_id:
            continue
        name = str(it.get("albumname") or it.get("album_name") or "").strip()
        if not name:
            continue

        release_date = str(it.get("publish_time") or it.get("publish_date") or "").strip() or None
        ts = parse_ts_to_unix(release_date or time.time())

        artists: list[dict[str, Any]] = []
        seen: set[str] = set()
        for sg in (it.get("singers") or it.get("Singers") or []):
            if not isinstance(sg, dict):
                continue
            aname = str(sg.get("name") or "").strip()
            if not aname or aname in seen:
                continue
            aid = str(sg.get("id") or "").strip()
            if aid in ("0", ""):
                aid = ""
            if aid:
                artists.append({
                    "guid": kugou_artist_guid(aid),
                    "name": aname,
                    "coverId": kugou_artist_cover_guid(aid),
                    "createdAt": ts,
                    "updatedAt": ts,
                })
            seen.add(aname)
        if not artists:
            singer_name = str(it.get("singer") or it.get("singername") or "").strip()
            if singer_name:
                artists = [{
                    "guid": "",
                    "name": singer_name,
                    "coverId": None,
                    "createdAt": ts,
                    "updatedAt": ts,
                }]

        try:
            track_count = int(it.get("songcount") or 0)
        except (TypeError, ValueError):
            track_count = 0

        album_list.append({
            "guid": kugou_album_guid(album_id),
            "name": name,
            "coverId": kugou_album_cover_guid(album_id),
            "releaseDate": release_date,
            "barcode": None,
            "createdAt": ts,
            "updatedAt": ts,
            "artists": artists,
            "trackCount": track_count,
            # 递减相关度分：idx=0 -> 1.0，缓慢衰减，保留酷狗原始排序。
            "score": round(1.0 / (1.0 + idx * 0.05), 6),
        })

    total = int(result.get("total") or 0)
    logger.warning("[KUGOU_ALBUM_SEARCH] kw=%r page=%d got=%d total=%d",
                   keyword, page, len(album_list), total)
    return {
        "code": 0,
        "msg": "",
        "data": {
            "list": album_list,
            "total": total if total > 0 else len(album_list),
        },
    }


async def fetch_kugou_playlist_search(app_state, keyword: str, page: int = 1, size: int = 24) -> dict:
    """酷狗专题歌单搜索 -> 飞牛 /music/api/v1/search/playlist。

    数据源：KuGouMusicApi /search?keywords=<kw>&page=&pagesize=&type=special。

    字段映射（实测 q=测试 total=480）：
      gid / suid   -> guid = online:kugou:playlist:<gid>
      specialid    -> 仅兜底 gid 为空时用
      specialname  -> name
      img(150)     -> 不使用；coverId = guid，封面走 /static/cover 的
                     online:kugou:playlist:<gid> 解析链（/playlist/detail pic）
      song_count   -> trackCount（字符串，需转 int）
      publish_time -> createdAt / updatedAt（"YYYY-MM-DD HH:MM:SS"）

    guid 必须取 gid 而不是 specialid：实测 /playlist/track/all 与 /playlist/detail
    传 specialid 均报 20010 "get other list file fail" 或返回空 data，只有传 gid
    （形如 collection_3_408871768_26_0，含 userid 与 listid）才能拿到歌曲与封面。
    gid 本身是下划线连接的安全字符串，直接当 guid 用不必再 sanitize。

    score：与 search/album 同一套递减公式，保证按 score 降序排序时不打乱酷狗原始顺序。
    """
    kw = str(keyword or "").strip()
    if not kw:
        return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
    try:
        async with kugou_source._client() as c:
            r = await c.get(
                "/search",
                params={"keywords": kw, "page": page, "pagesize": size, "type": "special"},
            )
            if r.status_code != 200:
                logger.warning("[KUGOU_PLAYLIST_SEARCH] http=%s kw=%r body=%r",
                               r.status_code, kw, r.text[:200])
                return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
            body = r.json()
            # 先 error_code 后 status（status=0 是失败态），见 kugou_source.envelope_state
            if kugou_source.envelope_state(body) != "valid":
                logger.warning("[KUGOU_PLAYLIST_SEARCH] %s kw=%r errmsg=%r",
                               kugou_source.envelope_detail(body), kw, body.get("error_msg"))
                return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}
            data = body.get("data") or {}
            lists = data.get("lists") or [] if isinstance(data, dict) else []
            lists = [x for x in lists if isinstance(x, dict)] if isinstance(lists, list) else []
            try:
                total = int(data.get("total") or 0)
            except (TypeError, ValueError):
                total = 0
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST_SEARCH] error kw=%r err=%s", kw, e)
        return {"code": 0, "msg": "", "data": {"list": [], "total": 0}}

    playlist_list: list[dict[str, Any]] = []
    for idx, it in enumerate(lists):
        gid = str(it.get("gid") or "").strip()
        specialid = str(it.get("specialid") or it.get("special_id") or "").strip()
        suid = str(it.get("suid") or "").strip()
        if not gid and not specialid and not suid:
            continue
        name = str(it.get("specialname") or it.get("name") or "").strip()
        if not name:
            continue

        # 优先 gid；缺失时回退 specialid/suid（旧格式，track/detail 会拿不到数据但 guid 仍可用）
        key = gid or specialid or suid
        guid = kugou_playlist_guid(key)

        release_ts = parse_ts_to_unix(it.get("publish_time") or it.get("create_time"))
        try:
            track_count = int(it.get("song_count") or 0)
        except (TypeError, ValueError):
            track_count = 0

        playlist_list.append({
            "guid": guid,
            "name": name,
            "coverId": guid,
            "createdAt": release_ts,
            "updatedAt": release_ts,
            "trackCount": track_count,
            "score": round(1.0 / (1.0 + idx * 0.05), 6),
        })

    logger.warning("[KUGOU_PLAYLIST_SEARCH] kw=%r page=%d got=%d total=%d",
                   kw, page, len(playlist_list), total)
    return {
        "code": 0,
        "msg": "",
        "data": {
            "list": playlist_list,
            "total": total if total > 0 else len(playlist_list),
        },
    }


async def fetch_kugou_album_detail(app_state, album_guid: str) -> dict | None:
    """酷狗专辑详情 -> 飞牛 /music/api/v1/album/detail。

    两步串行（keywords 依赖 detail 结果，无法并行）：
      1. /album/detail?id=<album_id> → album_name + author_name（keywords 必需，
         不能靠外部传入）+ sizable_cover + publish_date + type + language。
      2. /search?keywords=<歌手名+专辑名>&type=album → 按 albumid 精确匹配拿
         singers[{name,id}]（带真实歌手 ID）、songcount、publish_time、intro、company。

    只搜专辑名不行：keywords=小心思 → total=500 且首位是别的同名专辑。
    非 online:kugou:album: GUID 返回 None，由调用方转飞牛上游。
    """
    s = str(album_guid or "").strip()
    if not s.startswith("online:kugou:album:"):
        return None
    album_id = s[len("online:kugou:album:"):].strip()
    if not album_id:
        return None

    try:
        bundle = await kugou_source.get_album_detail_bundle(album_id)
    except Exception as e:
        logger.warning("[KUGOU_ALBUM_DETAIL] bundle error album_id=%s err=%s", album_id, e)
        return None

    detail = bundle.get("detail") or {}
    match = bundle.get("match") or {}
    logger.warning("[KUGOU_ALBUM_DETAIL] album_id=%s detail=%s match=%s",
                   album_id, bool(detail), bool(match))
    if not detail and not match:
        return None

    # 字段合并：search 命中优先（singers 带真实 ID、intro/company 更完整），
    # 落空时用 detail 字段。
    name = str(match.get("albumname") or detail.get("album_name")
               or detail.get("albumName") or detail.get("album") or "").strip()
    release_date = str(match.get("publish_time") or detail.get("publish_date")
                       or detail.get("publishDate") or "").strip() or None
    ts = parse_ts_to_unix(release_date or time.time())

    # 歌手：search 的 singers[] 直接带 name+id；没命中时回退 detail.authors[]。
    artists: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sg in match.get("singers") or []:
        if not isinstance(sg, dict):
            continue
        aname = str(sg.get("name") or "").strip()
        if not aname or aname in seen:
            continue
        aid = str(sg.get("id") or "").strip()
        if aid in ("0", ""):
            aid = ""
        artists.append({
            "guid": f"online:kugou:artist:{aid}" if aid else kugou_artist_guid(album_id),
            "name": aname,
            "coverId": kugou_artist_cover_guid(aid) if aid else kugou_artist_cover_guid(album_id),
            "createdAt": ts,
            "updatedAt": ts,
        })
        seen.add(aname)
    if not artists:
        for au in detail.get("authors") or []:
            if not isinstance(au, dict):
                continue
            aname = str(au.get("author_name") or au.get("authorName") or au.get("name") or "").strip()
            if not aname or aname in seen:
                continue
            aid = str(au.get("author_id") or au.get("authorId") or "").strip()
            if aid in ("0", ""):
                aid = ""
            artists.append({
                "guid": f"online:kugou:artist:{aid}" if aid else kugou_artist_guid(album_id),
                "name": aname,
                "coverId": kugou_artist_cover_guid(aid) if aid else kugou_artist_cover_guid(album_id),
                "createdAt": ts,
                "updatedAt": ts,
            })
            seen.add(aname)

    # songcount 取 search 命中值；缺失时用 0 而不是编造数字。
    try:
        track_count = int(match.get("songcount") or 0)
    except (TypeError, ValueError):
        track_count = 0

    intro = str(match.get("intro") or match.get("short_intro")
                or detail.get("intro") or "").strip() or None
    company = str(match.get("company") or detail.get("publish_company") or "").strip() or None
    language = str(match.get("language") or detail.get("language") or "").strip() or None
    album_type = str(detail.get("type") or detail.get("album_type") or "").strip() or None

    payload = {
        "code": 0,
        "msg": "",
        "data": {
            "guid": kugou_album_guid(album_id),
            "name": name,
            "coverId": kugou_album_cover_guid(album_id),
            "releaseDate": release_date,
            "barcode": None,
            "createdAt": ts,
            "updatedAt": ts,
            "artists": artists,
            "trackCount": track_count,
            "language": language,
            "albumType": album_type,
            "publishCompany": company,
            "intro": intro,
        },
    }
    return payload


async def fetch_kugou_album_tracks(app_state, album_guid: str, page: int = 1, size: int = 50) -> dict:
    """酷狗专辑歌曲列表 -> 飞牛 /track/album-detail/list。

    数据源：KuGouMusicApi /album/songs?id=<album_id>&page=&pagesize=。
    返回结构对齐 fetch_kugou_artist_tracks：{"items":[raw...], "total":n,...}。
    非 online:kugou:album: GUID 返回 None，由调用方转飞牛上游。
    """
    s = str(album_guid or "").strip()
    if not s.startswith("online:kugou:album:"):
        return None
    album_id = s[len("online:kugou:album:"):].strip()
    if not album_id:
        return None
    upstream_page_size = 40

    if size <= upstream_page_size:
        try:
            result = await kugou_source.get_album_songs(album_id, page=page, pagesize=size)
        except Exception as e:
            logger.warning("[KUGOU_ALBUM_TRACKS] album/songs error album=%s err=%s", album_id, e)
            return {"items": [], "total": 0, "page": page, "pagesize": size, "album_id": album_id}
        return result

    # 飞牛客户端 size=120 时，按上游 pagesize=40 聚合 3 页。
    # page=2 则从上游第 4 页开始，避免把上一页内容重复吐回去。
    pages_needed = (size + upstream_page_size - 1) // upstream_page_size
    start_page = 1 + (max(page, 1) - 1) * pages_needed
    all_items: list[dict] = []
    declared_total = 0

    for p in range(start_page, start_page + pages_needed):
        try:
            payload = await kugou_source.get_album_songs(album_id, page=p, pagesize=upstream_page_size)
        except Exception as e:
            logger.warning("[KUGOU_ALBUM_TRACKS] album_id=%s page=%s size=%s(err) err=%s", album_id, p, upstream_page_size, e)
            break

        items = payload.get("items") or []
        declared_total = int(payload.get("total") or declared_total)
        if not items:
            break
        all_items.extend(items)
        if len(all_items) >= size:
            break

    return {
        "items": all_items[:size],
        "total": declared_total or len(all_items),
        "page": page,
        "pagesize": size,
        "album_id": album_id,
    }


async def fetch_kugou_album_tracks_full(app_state, album_guid: str) -> dict:
    """酷狗专辑歌曲全量获取，供 /track/album-detail/list 在 size=-1 时一次拿全。

    /album/songs 单页 pagesize 硬上限 50，无法像歌手单曲那样用 2000 一次吐完；
    所以这里按 pagesize=50 翻页，取到 total 或空页为止。
    """
    s = str(album_guid or "").strip()
    if not s.startswith("online:kugou:album:"):
        return {"items": [], "total": 0, "page": 1, "pagesize": 50, "album_id": ""}
    album_id = s[len("online:kugou:album:"):].strip()
    if not album_id:
        return {"items": [], "total": 0, "page": 1, "pagesize": 50, "album_id": ""}

    page_size = 50
    all_items: list[dict] = []
    declared_total = 0
    page = 1

    while True:
        try:
            payload = await kugou_source.get_album_songs(album_id, page=page, pagesize=page_size)
        except Exception as e:
            logger.warning("[KUGOU_ALBUM_TRACKS] album_id=%s page=%s size=%s(err) err=%s",
                           album_id, page, page_size, e)
            break
        items = payload.get("items") or []
        declared_total = int(payload.get("total") or declared_total)
        logger.warning("[KUGOU_ALBUM_TRACKS] album_id=%s page=%s size=%s got=%s total=%s",
                       album_id, page, page_size, len(items), declared_total)
        if not items:
            break
        all_items.extend(items)
        if len(all_items) >= declared_total:
            break
        if len(items) < page_size:
            break
        page += 1
        if page > 200:
            break

    logger.warning("[KUGOU_ALBUM_TRACKS] album_id=%s 全量收工 got=%s total=%s pagesize=%s",
                   album_id, len(all_items), declared_total, page_size)
    return {
        "items": all_items,
        "total": declared_total or len(all_items),
        "page": 1,
        "pagesize": page_size,
    }


def _safe_int_or_none(v: Any) -> int | None:
    """Convert discNo/trackNo to int or None; 0/empty/non-numeric becomes None."""
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError):
        return None
    return n if n > 0 else None


def build_online_track(item: dict) -> dict:
    """对齐飞牛音乐列表标准格式：只返回飞牛标准字段。"""
    guid = online_guid_from_item(item)
    src = str(item.get("source") or source_from_online_guid(guid) or "")

    # 酷狗 track item 自带封面 URL 模板（cover_url / union_cover），
    # 在构建时预填缓存，后续 /static/cover 按 guid 查缓存直接命中，省去回源查询。
    cover_tpl = _cover_url_from_item(item)
    if cover_tpl:
        remember_local_cover_url(guid, cover_tpl)
    title = str(item.get("title") or item.get("name") or "")
    artist = str(item.get("artist") or "")
    album = str(item.get("album") or "")

    duration_out = item.get("duration_s") or 0
    try:
        duration_out = int(float(duration_out))
    except (TypeError, ValueError):
        duration_out = 0

    ext = str(item.get("ext") or "mp3") or "mp3"
    play_format = play_format_from_ext(ext)

    file_size = item.get("file_size") or 0
    try:
        file_size = int(file_size or 0)
    except (TypeError, ValueError):
        file_size = 0

    bitrate = item.get("bitrate") or 0
    try:
        bitrate = int(bitrate or 0)
    except (TypeError, ValueError):
        bitrate = 0
    if not bitrate:
        bitrate = 1411 if play_format in ("flac", "wav", "ape", "wv") else 320
    bitrate = bitrate * 1000

    spec_path = f"online/{src}/{guid}.{play_format}"
    album_guid = f"{guid}:album"
    created_at = int(item.get("createdAt") or time.time())
    updated_at = int(item.get("updatedAt") or created_at)
    album_id = item.get("album_id") or ""
    release_date = str(item.get("release_date") or "").strip()
    year: int | None = None
    if release_date:
        try:
            y = int(str(release_date)[:4])
            if 1900 <= y <= 2100:
                year = y
        except (TypeError, ValueError):
            year = None

    raw_artists = item.get("artists")
    artists_list: list[dict] = []
    if isinstance(raw_artists, list):
        for idx, raw_artist in enumerate(raw_artists):
            if not isinstance(raw_artist, dict):
                continue
            raw_name = str(raw_artist.get("name") or "").strip()
            if not raw_name:
                continue
            raw_id = str(
                raw_artist.get("id") or raw_artist.get("artist_id") or raw_artist.get("SingerID") or ""
            ).strip()
            artists_list.append({
                "guid": f"online:kugou:artist:{raw_id}" if raw_id else f"{guid}:artist:{idx + 1}",
                "name": raw_name,
                "coverId": f"online:kugou:artist:{raw_id}" if raw_id else f"{guid}:artist:{idx + 1}",
                "createdAt": created_at,
                "updatedAt": updated_at,
            })
    if not artists_list:
        singer_item = item
        if not singer_item.get("singername") and singer_item.get("singer_name"):
            singer_item = dict(item)
            singer_item["singername"] = singer_item.get("singer_name")
        fallback_artists = kugou_source._singers_from_any(singer_item)
        for idx, raw_artist in enumerate(fallback_artists):
            if not isinstance(raw_artist, dict):
                continue
            raw_name = str(raw_artist.get("name") or "").strip()
            if not raw_name:
                continue
            raw_id = str(raw_artist.get("id") or "").strip()
            artist_guid = f"online:kugou:artist:{raw_id}" if raw_id else f"{guid}:artist:{idx + 1}"
            artists_list.append({
                "guid": artist_guid,
                "name": raw_name,
                "coverId": artist_guid,
                "createdAt": created_at,
                "updatedAt": updated_at,
            })
    if not artists_list:
        artists_list = [{
            "guid": f"{guid}:artist",
            "name": "未知歌手",
            "coverId": f"{guid}:artist",
            "createdAt": created_at,
            "updatedAt": updated_at,
        }]

    # KuGouMusicApi 没有 album 详情接口，且 /static/cover 无法解析 kugou:album:<id>。
    # 酷狗单曲 cover 本身就是专辑封面（album/v8/<albumid>_{size}.jpg），
    # 复用曲目 guid 走 /static/cover 的 online:kugou:<hash> 解析链路。
    album_obj = {
        "guid": f"online:kugou:album:{album_id}" if album_id not in ("", None) else album_guid,
        "name": album,
        "coverId": guid,
        "releaseDate": release_date,
        "barcode": None,
        "createdAt": created_at,
        "updatedAt": updated_at,
    }

    audio_spec = {
        "bitDepth": 16,
        "sampleRate": 44100,
        "channel": 2,
        "bitrate": bitrate,
        "codec": play_format,
        "container": "",
        "duration": duration_out,
        "format": play_format,
        "path": spec_path,
        "size": file_size,
    }

    return {
        "guid": guid,
        "title": title,
        "coverId": guid,
        "year": year,
        "discNo": _safe_int_or_none(item.get("disc_no") or item.get("discNo")),
        "trackNo": _safe_int_or_none(item.get("track_no") or item.get("trackNo")),
        "isrc": None,
        "duration": duration_out,
        "isCue": False,
        "createdAt": created_at,
        "updatedAt": updated_at,
        "album": album_obj,
        "artists": artists_list,
        "genres": [],
        "audioSpec": audio_spec,
        "isFavorite": False,
        "accessStatus": 0,
    }


def save_timeout_s() -> float:
    """边播边存的网络超时（秒），取自 CONF["save_timeout_s"]。

    2.1.6 之前这里在调用点写死 60.0，而设置页的「单曲归档超时」写进 .env、
    回读白名单里也有、界面显示也对 —— 唯独归档不看它，是个纯空转的设置项。
    统一收口到本函数，改配置能真正生效。
    """
    try:
        val = float(CONF.get("save_timeout_s") or 0)
    except (TypeError, ValueError):
        val = 0.0
    return val if val > 0 else 300.0


def should_cache(range_header: str | None) -> bool:
    """完整拉取才落盘：无 Range，或 bytes=0-（开区间）。Safari bytes=0-1 探测不落盘。"""
    if not range_header:
        return True
    r = range_header.strip().lower()
    return bool(re.match(r"^bytes=0-$", r))


# ---------------------------------------------------------------------------
# 归档候选判定（v2.1.5）
#
# 2.1.4 及以前只认 should_cache：无 Range 或恰好 bytes=0-。实测飞牛【音乐】的
# 网页端/App 播放器是"分块随机读取"引擎（Range: bytes=<start>-<end>，含多
# worker 预取与 seek），**从不**发 bytes=0-，于是每一个流请求都被判为"非完整
# 拉取"，边播边存一条都不触发（可复现 0 条 [SAVE] 日志）。
#
# 新判定分两步：
#   1) should_consider_archive(range_header) —— 有无资格做归档候选。只挡掉
#      "明显不是整曲、也没有整曲意图"的请求（bytes=N-M 且 N>0、None 结尾或不
#      带总长的开放段），避免给每次 seek 白建状态。
#   2) 归档资格由"字节覆盖度"决定，见 ArchiveCoverage：把同一 guid 的多段
#      Range 合并成覆盖区间，只有**覆盖整个文件**（或客户端持续读取到流末尾）
#      才落盘。这样"顺序分块读完"会存，"拖到 1:30 只听后半段"不会存。
# ---------------------------------------------------------------------------
_COVERAGE_MAX_GUIDS = 64
_ARCHIVE_COVERAGE: dict[str, "ArchiveCoverage"] = {}


def parse_range_header(range_header: str | None) -> tuple[int, int | None] | None:
    """解析 Range 头 → (start, end_inclusive 或 None)。

    只支持单段 `bytes=<start>-<end?>`（客户端实际只发这种）。多段、语法错、
    start 为 0 以外的省略写法（`bytes=-N`，取末尾 N 字节）一律返回 None，
    让调用方退回纯播放路径——宁可少存，不可错存。
    """
    if not range_header:
        return None
    m = re.match(r"^\s*bytes\s*=\s*(\d+)\s*-\s*(\d*)\s*$", range_header.strip(), re.IGNORECASE)
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2)) if m.group(2) else None
    if end is not None and end < start:
        return None
    return start, end


def should_consider_archive(range_header: str | None) -> bool:
    """这个请求值不值得建归档候选（≠ 最终是否落盘）。

    只要 Range 是单段 `bytes=<start>-<end?>` 且 start 从 0 起，就建候选：
    客户端是分块读取，任何一块都可能是"整曲顺序读取"的一部分，最终是否落盘
    由覆盖度决定（见 ArchiveCoverage.is_complete）。

    - 无 Range：值得（整段下载）。
    - `bytes=0-`：值得。
    - `bytes=N-M` / `bytes=N-`（N≥0）：值得 —— 顺序读取的第 K 块。
    - 多段、`bytes=-N`（取末尾 N 字节）、无法解析：不值得，退回纯播放。
    """
    if not range_header:
        return True
    parsed = parse_range_header(range_header)
    if parsed is None:
        return False
    start, _end = parsed
    return start >= 0


def range_end_inclusive(start: int, end: int | None, total: int | None) -> int:
    """把 Range 的结束下标补全成闭区间末尾。

    ⚠️ 死代码，**刻意保留**。2.1.6 起本函数与配套的 `_RANGE_UNBOUNDED_SPAN`
    在本项目内已无调用点（`grep -n 'range_end_inclusive' app.py` 只剩定义
    处）。不删的理由（两条，缺一不可）：

    1. **兼容性是本包的首要取舍。** 这是社区扩展，`app.py` 是公开可 import
       的模块（包内同层还有 `app_socket_bridge.py` / `kugou_source.py`），
       第三方完全可能直接 `from app import range_end_inclusive` 或依赖
       `_RANGE_UNBOUNDED_SPAN` 做二次开发。删掉模块级公共符号 = 静默破坏
       别人的扩展，而保留的代价只是几行不可达代码。
    2. **归档侧已换算法，不再需要它，但换回来的可能性存在。** 归档路径
       现在由 `note_client_read` 解析上游 `Content-Range` 并**按实际送达
       字节收紧**，不需要"未知总长时先按一个巨大跨度记一段"这种近似做法。
       本函数正是那种近似做法的实现，留着可作为回退参照。

    → 结论：**保留 + 标注**，不进入清理清单。
    """
    if end is not None:
        return end
    if total is not None and total > 0:
        return total - 1
    return start + _RANGE_UNBOUNDED_SPAN - 1


# 见 range_end_inclusive 的详细说明。一句话：死代码，刻意保留
# （兼容性 > 清理，社区扩展可能有外部 import）。勿删。
_RANGE_UNBOUNDED_SPAN = 512 * 1024 * 1024


class ArchiveCoverage:
    """记录"某个 guid 被客户端读到了哪些字节"，用于判断是否已覆盖整文件。

    为什么需要它：客户端是分块随机读取，单个请求永远看不到"整曲"。把同一
    guid 的多次 Range 响应累积起来求并集，才能回答"用户是否把这首歌从头到尾
    读完了"。用并集（而不是累加长度）是因为分块边界会重叠、seek 会重读。
    """

    __slots__ = ("spans", "total", "last_ts", "consecutive_tail")

    def __init__(self) -> None:
        self.spans: list[tuple[int, int]] = []  # 闭区间 (start, end)，已合并、按 start 有序
        self.total: int | None = None
        self.last_ts: float = time.time()
        # 连续读到末尾的计数：完全不管 total 的兜底判据
        self.consecutive_tail: int = 0

    def note_total(self, total: int | None) -> None:
        if total and total > 0:
            if self.total != total:
                self.total = total
                self._clip_to_total()

    def _clip_to_total(self) -> None:
        if not self.total:
            return
        clipped: list[tuple[int, int]] = []
        for s, e in self.spans:
            if s >= self.total:
                continue
            s2 = min(s, self.total - 1)
            e2 = min(e, self.total - 1)
            if e2 >= s2:
                clipped.append((s2, e2))
        self.spans = clipped
        self._merge()

    def add(self, start: int, end_inclusive: int) -> None:
        """记入一段已读区间（闭区间）。"""
        if end_inclusive < start:
            return
        self.last_ts = time.time()
        lo, hi = start, end_inclusive
        # 分段：与既有区间重叠或相邻（差 1，视为连续）就并起来
        merged: list[tuple[int, int]] = []
        placed = False
        for s, e in self.spans:
            if e + 1 < lo:
                merged.append((s, e))
            elif hi + 1 < s:
                if not placed:
                    merged.append((lo, hi))
                    placed = True
                merged.append((s, e))
            else:
                lo = min(lo, s)
                hi = max(hi, e)
        if not placed:
            merged.append((lo, hi))
        merged.sort()
        self.spans = merged
        self._clip_to_total()

    def _merge(self) -> None:
        if not self.spans:
            return
        out: list[tuple[int, int]] = []
        for s, e in sorted(self.spans):
            if out and s <= out[-1][1] + 1:
                out[-1] = (out[-1][0], max(out[-1][1], e))
            else:
                out.append((s, e))
        self.spans = out

    def covered_bytes(self) -> int:
        return sum(e - s + 1 for s, e in self.spans)

    def covered_from_zero(self) -> int:
        """从 0 开始连续覆盖到多少字节。用于"读到流末尾"的判定。"""
        if self.spans and self.spans[0][0] == 0:
            return self.spans[0][1] + 1
        return 0

    def reaches_eof(self, tolerance: int = 16384) -> bool:
        """是否已覆盖到文件末尾（容忍末尾若干字节的探测缺失）。"""
        if not self.total:
            return False
        end = self.spans[-1][1] + 1 if self.spans else 0
        if self.spans and self.spans[0][0] == 0 and end >= self.total - tolerance:
            return True
        return False

    def is_complete(self, tolerance: int = 16384) -> bool:
        """判定"读完了整首"。

        两种情形都算：
        - 已覆盖前缀 0..N，且 N 到达文件末尾（顺序读完整曲的最常见形态）；
        - 覆盖并集长度 ≈ 总长（乱序/多段拼齐）。
        只有 total 已知时才能用第二种，否则仅认第一种。
        """
        if not self.total:
            return self.reaches_eof(tolerance)
        if self.reaches_eof(tolerance):
            return True
        need = self.total - tolerance
        if need <= 0:
            return self.covered_bytes() >= 1
        return self.covered_bytes() >= need


def _coverage_for(guid: str) -> ArchiveCoverage:
    """取出/新建某 guid 的覆盖状态，并顺手清理长期不活跃的条目。"""
    now = time.time()
    if len(_ARCHIVE_COVERAGE) >= _COVERAGE_MAX_GUIDS:
        for g in [g for g, c in _ARCHIVE_COVERAGE.items() if now - c.last_ts > 1800]:
            _ARCHIVE_COVERAGE.pop(g, None)
        while len(_ARCHIVE_COVERAGE) >= _COVERAGE_MAX_GUIDS:
            oldest = min(_ARCHIVE_COVERAGE, key=lambda k: _ARCHIVE_COVERAGE[k].last_ts)
            _ARCHIVE_COVERAGE.pop(oldest, None)
    cov = _ARCHIVE_COVERAGE.get(guid)
    if cov is None:
        cov = ArchiveCoverage()
        _ARCHIVE_COVERAGE[guid] = cov
    return cov


def cache_safe_guid(guid: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", guid)


def online_file_id(guid: str) -> str:
    """online:migu:600929… → 600929…，仅用于查找旧文件，不再写进文件名。"""
    return song_id_from_online_guid(guid).rsplit(":", 1)[-1]


def safe_basename_title(title: str) -> str:
    t = re.sub(r'[/\\:\0]', "_", (title or "").strip()) or "unknown"
    t = re.sub(r"\s+", " ", t).strip(" .")
    return t[:120]


def library_basename(title: str, artist: str = "") -> str:
    """曲库文件名：歌手 - 歌名（无源站 id）。飞牛无标签时会用文件名当标题。"""
    title_s = safe_basename_title(title)
    artist_s = safe_basename_title(artist) if (artist or "").strip() else ""
    if artist_s and artist_s.lower() != title_s.lower() and artist_s != "unknown":
        return f"{artist_s} - {title_s}"
    return title_s


def media_ref_path(guid: str) -> str:
    return os.path.join(CONF["cache_dir"], f"{cache_safe_guid(guid)}.ref")


def _path_stem(path: str) -> str:
    root, ext = os.path.splitext(path)
    known = set(CACHE_EXTS) | {"lrc", "part"}
    if ext.lstrip(".").lower() in known:
        return root
    return path


def remember_media_path(guid: str, media_path: str) -> None:
    """记住曲库里的文件词干（不含扩展名），音频和 .lrc 共用。"""
    try:
        os.makedirs(CONF["cache_dir"], exist_ok=True)
        with open(media_ref_path(guid), "w", encoding="utf-8") as f:
            f.write(_path_stem(media_path))
    except Exception as e:
        logger.warning("Failed to remember media path for %s: %s", guid, e)


def recalled_media_stem(guid: str) -> str | None:
    ref = media_ref_path(guid)
    if not os.path.exists(ref):
        return None
    try:
        with open(ref, encoding="utf-8") as f:
            stem = _path_stem(f.read().strip())
        if stem:
            return stem
    except Exception:
        return None
    return None


def recalled_media_path(guid: str) -> str | None:
    stem = recalled_media_stem(guid)
    if not stem:
        return None
    for ext in CACHE_EXTS:
        path = f"{stem}.{ext}"
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
    return None


def unique_library_path(directory: str, basename: str, ext: str) -> str:
    dest = os.path.join(directory, f"{basename}.{ext}")
    if not os.path.exists(dest):
        return dest
    n = 2
    while os.path.exists(os.path.join(directory, f"{basename} ({n}).{ext}")):
        n += 1
    return os.path.join(directory, f"{basename} ({n}).{ext}")




def shared_library_roots() -> list[str]:
    """飞牛 music.db 里登记的全部共享曲库根目录；读不到返回空列表。"""
    roots: list[str] = []
    db = str(CONF.get("music_db") or "")
    if not db or not os.path.exists(db):
        return roots
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            rows = con.execute("SELECT path FROM shared_library ORDER BY id").fetchall()
        finally:
            con.close()
        for (path,) in rows:
            path = str(path or "").strip()
            if path and os.path.isdir(path) and path not in roots:
                roots.append(path)
    except Exception as e:
        logger.warning("Failed to read shared_library path: %s", e)
    return roots


def detect_library_dir() -> str:
    """优先环境变量，否则读飞牛 music.db 的共享库路径，最后回退到仓库 cache/。"""
    explicit = str(CONF.get("library_dir") or "").strip()
    if explicit:
        return explicit
    roots = shared_library_roots()
    if roots:
        return roots[0]
    return CONF["cache_dir"]



def iter_media_dirs() -> list[str]:
    dirs: list[str] = []
    lib = detect_library_dir()
    for d in (lib, CONF["cache_dir"]):
        if d and d not in dirs:
            dirs.append(d)
    return dirs


def adopt_library_perms(path: str) -> None:
    try:
        parent = os.path.dirname(path) or "."
        st = os.stat(parent)
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, 0o644)
    except Exception:
        pass


def adopt_library_dir_perms(path: str) -> None:
    """目录版：对齐父目录属主，权限给 0755。

    不能复用 adopt_library_perms —— 它按文件写死 0644，用在目录上会把
    w/x 位抹掉，之后连自己都写不进去（mkdir 成功、写标记却 EACCES）。
    """
    try:
        parent = os.path.dirname(path) or "."
        st = os.stat(parent)
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, 0o755)
    except Exception:
        pass


# ============================================================
# 边播边存：在线曲目完整播放后归档到曲库
# ============================================================
#
# 历史状态：`library_basename` / `unique_library_path` / `adopt_library_perms` /
# `remember_media_path` 四个函数写好了却没有任何调用点——manifest 和 wizard 都
# 宣称支持"边播边存"，实际只在内存 tee 缓存（重启即失效），设置项形同虚设。
# 本段把它们接上，并把"写进曲库"做成可配置、可关闭、失败不影响播放。

# 归档串行化：单次只写一个文件，避免一片全下完、十几路并发同时往同一块
# 机械盘灌数据，把播放路径的 IO 也拖慢。
_ARCHIVE_LOCK = asyncio.Lock()
_ARCHIVE_INFLIGHT: set[str] = set()
# 与 _ARCHIVE_INFLIGHT 分开：本集合表示"正在做 finalize（补歌词/封面→落盘）"。
# 不能复用 _ARCHIVE_INFLIGHT —— archive_online_track_async 会拿它做去重，
# finalize 若把自己先登记进去，它下游的 archive_online_track_async 就会判定
# "已有同 guid 在写"而直接返回，归档被静默跳过。
_FINALIZE_INFLIGHT: set[str] = set()


def guess_meta_from_filename(guid: str) -> tuple[str, str]:
    """从已归档文件名倒推歌名/歌手，作为元数据缺失时的兜底。"""
    path = recalled_media_path(guid)
    if not path:
        return "", ""
    stem = os.path.basename(os.path.splitext(path)[0])
    if " - " in stem:
        artist, title = stem.split(" - ", 1)
        return title.strip(), artist.strip()
    return stem.strip(), ""


def _kugou_cover_template_for(song_id: str, info: dict) -> str:
    """取酷狗封面 URL 模板：优先本次 info，其次内存搜索索引里记住的那份。"""
    cover = str(_cover_url_from_item(info) or "").strip()
    if cover:
        return cover
    cached = kugou_source.get_search_index(song_id) or {}
    return str(_cover_url_from_item(cached) or "").strip()


def _cover_size_for_archive() -> int:
    """归档封面分辨率：复用 cover_upload_size（默认 1600），上限 3000 防呆。"""
    try:
        size = int(CONF.get("cover_upload_size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size <= 0:
        return 1600
    return min(size, 3000)


async def _cover_bytes_for_archive(guid: str, info: dict) -> bytes:
    """取封面字节用于内嵌/同目录图片；任何失败都返回空，不阻断归档。

    封面走 CDN 直链，不能带 Authorization（带了反而 403），所以这里用与
    /static/cover 同一条路径的 _cover_http()，而不是上游 unix client。
    """
    if not CONF.get("save_write_cover", True):
        return b""
    try:
        # 1) 本地同目录封面文件（若是本地曲目重存）
        audio_path = find_cache_file(guid)
        if audio_path:
            art = _local_art_file(audio_path)
            if art:
                with open(art, "rb") as f:
                    data = f.read()
                if data:
                    return data

        # 2) 酷狗封面模板：{size} 占位符按配置分辨率填，拿大图入库
        song_id = song_id_from_online_guid(guid)
        tpl = _kugou_cover_template_for(song_id, info)
        if not tpl:
            return b""
        target = _cover_size_for_archive()
        url = tpl.replace("{size}", str(target)).replace("{SIZE}", str(target))
        url = _KUGOU_SIZE_SEG_RE.sub(lambda m: f"{m.group(1)}{target}", url, count=1)
        url = re.sub(r"([?&]size=)\d+", lambda m: f"{m.group(1)}{target}", url)
        # _cover_http() 是协程、返回共享 client，必须 await 后直接用；
        # 写成 `async with _cover_http()` 会拿到未 await 的 coroutine 对象
        # （"'coroutine' object does not support the asynchronous context
        # manager protocol"），封面永远取不到。共享 client 也不能在这里
        # close，否则会连坐其它封面请求。
        client = await _cover_http()
        r = await client.get(url)
        if r.status_code != 200 or not r.content:
            logger.warning("[SAVE_COVER] http=%s guid=%s url=%s", r.status_code, guid, url[:160])
            return b""
        data = r.content
        if len(data) > int(CONF.get("cover_upload_max_bytes") or 4 * 1024 * 1024):
            # 太大就退回原模板尺寸（最小档），宁可小图也不要把曲库塞爆
            small = tpl.replace("{size}", "240").replace("{SIZE}", "240")
            r2 = await client.get(small)
            if r2.status_code == 200 and r2.content:
                data = r2.content
        logger.warning("[SAVE_COVER] ok guid=%s bytes=%d", guid, len(data))
        return data
    except Exception as e:
        logger.warning("[SAVE_COVER] fetch failed guid=%s err=%s", guid, e)
        return b""


def _abs_no_symlink(path: str) -> str:
    """规范化并解掉路径里的符号链接，用于校验落点是否真在曲库根下。

    realpath 会把不存在的尾部也解析（只要父级存在），所以先 realpath 再校验，
    可以挡住 share/music/../../etc 这类穿越。
    """
    return os.path.realpath(os.path.abspath(path))


def resolve_save_dir() -> tuple[str, str]:
    """确定归档落点，返回 (绝对目录, 错误信息)。

    校验两件事，任一不过就拒绝写盘（宁可存不下来也不乱写）：
      1. 落点必须在飞牛共享曲库根目录之内（飞牛只扫这些目录，写到别处
         音乐 App 看不见；同时防止配置错误把文件撒到系统目录）；
      2. 必须能解析到真实路径，不穿过符号链接逃出根目录。
    """
    raw = str(CONF.get("save_dir") or "").strip() or str(detect_library_dir() or "").strip()
    if not raw:
        return "", "未配置保存目录，且无法自动探测飞牛共享曲库路径"
    target = _abs_no_symlink(raw)

    roots = [_abs_no_symlink(r) for r in shared_library_roots()]
    explicit_lib = str(CONF.get("library_dir") or "").strip()
    if explicit_lib:
        roots.append(_abs_no_symlink(explicit_lib))
    cache_root = _abs_no_symlink(str(CONF.get("cache_dir") or _HOME))
    if not roots:
        # 探测不到共享库时，退一步允许写到本应用数据目录内（用户自己指定时）
        roots = [cache_root]

    inside = any(target == r or target.startswith(r.rstrip("/") + "/") for r in roots)
    if not inside:
        return "", (
            f"保存目录 {target} 不在飞牛共享曲库内（允许的根：{', '.join(roots)}）。"
            "写到曲库外飞牛音乐扫不到，且为避免误写系统目录已拒绝。"
        )
    try:
        os.makedirs(target, exist_ok=True)
    except Exception as e:
        return "", f"保存目录无法创建: {target}: {e}"
    if not os.path.isdir(target):
        return "", f"保存目录不可用: {target}"
    return target, ""


def _save_marker_path(guid: str) -> str:
    return os.path.join(resolve_marker_dir(), f"{cache_safe_guid(guid)}.saved")


# 去重标记放在落盘目录下的隐藏子目录名。隐藏是为了不让飞牛音乐把 .saved
# 当成待扫描的媒体文件（它只认音频扩展名，这里再保险一层）。
SAVE_MARKER_SUBDIR = ".fnmusic_save_index"
_marker_dir_cache: dict[str, str] = {}


def default_marker_dir(save_dir: str) -> str:
    """落盘目录下的隐藏标记目录。"""
    return os.path.join(save_dir, SAVE_MARKER_SUBDIR) if save_dir else ""


def resolve_marker_dir() -> str:
    """确定去重标记目录；尽量落在曲库里，实在不行才退回安装目录。

    标记丢了的后果不是丢文件，而是"已归档的歌被当成没存过"→ 重播时重下一次
    并落成「歌名 (2).flac」。所以默认策略是跟着落盘目录走（与音频同生共死），
    用户在设置页填了显式路径时以用户的为准。

    任何一步失败都不抛异常：本函数在 already_saved() 的热路径上，返回值只用于
    拼路径；目录会在 mark_saved() 写标记时才 mkdir。失败退回到旧行为
    （_HOME/save_index），宁可标记可能丢，也不能让专辑/收藏等其它功能受影响。
    """
    explicit = str(CONF.get("save_marker_dir") or "").strip()
    if explicit:
        return explicit

    save_dir, _err = resolve_save_dir()
    # 缓存键：成功时按落盘目录缓存；失败时用 "" 记住"退回过"_HOME"，避免每个
    # guid 都把 realpath + shared_library_roots()（一次 sqlite 读）重做一遍。
    cache_key = save_dir or ""
    cached = _marker_dir_cache.get(cache_key)
    if cached is not None:
        return cached

    if save_dir:
        derived = default_marker_dir(save_dir)
        try:
            os.makedirs(derived, exist_ok=True)
            # 与音频文件同属主；目录要 0755（不能套用文件的 0644）
            adopt_library_dir_perms(derived)
            _marker_dir_cache[cache_key] = derived
            return derived
        except Exception as e:
            logger.warning("[SAVE] 标记目录不可用 %s: %s，退回安装目录", derived, e)

    # 退回持久运行数据目录（不是 _HOME —— 那是安装目录，升级会被清）。
    fallback = os.path.join(_VAR_DIR, "save_index")
    _marker_dir_cache[cache_key] = fallback
    return fallback


def saved_file_path(guid: str) -> str:
    """已归档音频的本地路径；没有 / 已失效则返回空串。

    「存过」的判据只有这一处：标记文件里记着路径，且目标文件仍在且非空。
    already_saved() 是它的布尔版 —— 两者共用同一套校验，避免出现「说存过
    但读不到」。顺带修正一处旧行为：以前用 os.path.exists()，若标记里存的
    是个目录也会返回 True、getsize(目录) 通常 > 0，于是被当成"已存"。
    改成 os.path.isfile() 才是真的"有文件可播"。
    """
    if not guid:
        return ""
    try:
        with open(_save_marker_path(guid), encoding="utf-8") as f:
            path = f.read().strip()
    except Exception:
        return ""
    if not path or not os.path.isfile(path):
        return ""
    try:
        return path if os.path.getsize(path) > 0 else ""
    except OSError:
        return ""


def already_saved(guid: str) -> bool:
    """是否已归档过（标记文件 + 目标文件真的还在，防止被用户删了却不再补存）。"""
    return bool(saved_file_path(guid))


def saved_file_playable(guid: str) -> str:
    """可以作为本地播放源时返回路径，否则返回空串（调用方应回落 CDN）。

    比 saved_file_path() 多一步「试读首块」。理由是：文件大小正常但内容读不
    出来（坏道、被截断、所在挂载点掉线、权限被改）这种情况，只看 size 是看不出
    来的；而一旦进了 serve_file_with_range 就已经 return 了 Response，没法再
    中途改成回落 CDN，客户端只会看到播放中断。

    宁可多一次 64 KiB 的本地读，也不要"本来能播的歌播不了"。
    """
    path = saved_file_path(guid)
    if not path:
        return ""
    try:
        with open(path, "rb") as f:
            if not f.read(64 * 1024):
                return ""
    except Exception as e:
        logger.warning("[LOCAL-FIRST] 试读失败，回落 CDN path=%s err=%s", path, e)
        return ""
    return path


def mark_saved(guid: str, path: str) -> None:
    marker = _save_marker_path(guid)
    try:
        os.makedirs(os.path.dirname(marker) or ".", exist_ok=True)
        tmp = f"{marker}.{uuid4().hex[:8]}.part"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(path)
        # 标记只是"这首存过"的索引，不该带可执行位。此前落成了 0755
        # （音频/歌词/封面都是 0644），与同目录其它产物不一致。
        # 真实原因**不是** umask：飞牛 /vol1 用的是 btrfs + `trimacl` 挂载参数，
        # 实测"新建文件的权限位直接照抄父目录"，umask 与 open() 请求的 mode
        # 都被忽略（父 700→新文件 700，父 755→755，父 644→644；
        # 显式 os.chmod 之后才生效）。而标记目录自己是 0755
        # （adopt_library_dir_perms 设的），于是标记文件跟着成了 0755。
        # 音频/歌词/封面之所以是对的 0644，靠的正是 adopt_library_perms 的
        # 显式 chmod —— 也就是说这里以前没有任何 chmod，才是唯一的漏网之鱼。
        adopt_library_perms(tmp)
        os.replace(tmp, marker)
        adopt_library_perms(marker)
    except Exception as e:
        logger.warning("[SAVE] mark failed guid=%s err=%s", guid, e)


def sniff_audio_ext(body: bytes, fallback: str) -> str:
    """按文件头判断真实格式，纠正酷狗返回的 ext（flac 当 mp3 存会放不出来）。"""
    if not CONF.get("save_sniff_ext", True) or not body:
        return (fallback or "mp3").lower()
    head = body[:16]
    if head[:4] == b"fLaC":
        return "flac"
    if head[:4] == b"OggS":
        return "ogg"
    if head[:4] == b"RIFF" and body[8:12] == b"WAVE":
        return "wav"
    if head[:4] in (b"MAC ",):
        return "ape"
    if head[:4] == b"wvpk":
        return "wv"
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"):
        return "mp3"
    return (fallback or "mp3").lower()


def _ascii_safe(text: str, limit: int = 80) -> str:
    """把标题/歌手压成尽量 ASCII 的安全文件名片段。

    保留中日韩等直接可读字符（飞牛与文件系统都支持 UTF-8），只把控制字符、
    路径分隔符、Windows 保留字符换成下划线；纯符号或全空时退回 _ 保证非空。
    """
    raw = (text or "").strip()
    raw = re.sub(r"[\x00-\x1f\x7f]", " ", raw)
    raw = re.sub(r'[/\\:*?"<>|]', "_", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" .")
    if len(raw) > limit:
        raw = raw[:limit].rstrip(" .")
    return raw or "_"


def _write_tags_to_file(path: str, info: dict) -> None:
    """用 mutagen 写入标题/歌手/专辑等基本标签；失败静默（文件本身已经可用）。"""
    if not CONF.get("save_write_tags", True):
        return
    try:
        from mutagen import File as MutagenFile
        from mutagen.easyid3 import EasyID3
        from mutagen.id3 import ID3NoHeaderError
    except Exception:
        return

    ext = os.path.splitext(path)[1].lower().lstrip(".")
    title = str(info.get("title") or "").strip()
    artist = str(info.get("artist") or "").strip()
    album = str(info.get("album") or "").strip()
    album_artist = str(info.get("album_artist") or artist or "").strip()
    cover = info.get("_cover_bytes") or b""
    track_no = info.get("track_no") or info.get("trackNo") or 0
    year = str(info.get("release_date") or "")[:4]
    try:
        track_no = int(track_no or 0)
    except (TypeError, ValueError):
        track_no = 0

    def _easy(obj):
        for key, val in (
            ("title", title), ("artist", artist), ("album", album),
            ("albumartist", album_artist), ("date", year),
        ):
            if val:
                try:
                    obj[key] = [val]
                except Exception:
                    pass
        if track_no:
            try:
                obj["tracknumber"] = [str(track_no)]
            except Exception:
                pass

    try:
        if ext == "mp3":
            # MP3：ID3 要在同一对象上先写 easy 标签再挂封面，否则会互相覆盖
            try:
                audio = MutagenFile(path, easy=True)
            except Exception:
                audio = None
            if audio is not None:
                if getattr(audio, "tags", None) is None:
                    try:
                        audio.add_tags()
                    except Exception:
                        pass
                if getattr(audio, "tags", None) is not None:
                    _easy(audio)
            if cover:
                try:
                    from mutagen.id3 import APIC, ID3
                    try:
                        tags = ID3(path)
                    except ID3NoHeaderError:
                        tags = ID3()
                    tags.delall("APIC")
                    tags.add(APIC(
                        encoding=3,
                        mime=_guess_image_mime(cover),
                        type=3,  # Cover (front)
                        desc="Cover",
                        data=cover,
                    ))
                    tags.save(path)
                except Exception as e:
                    logger.warning("[SAVE] id3 cover failed path=%s err=%s", path, e)
            elif audio is not None and getattr(audio, "tags", None) is not None:
                audio.save()
            return

        # 非 MP3（flac/m4a/ogg…）：mutagen 通用接口，标签与封面同一对象落盘
        audio = MutagenFile(path, easy=False)
        if audio is None:
            return
        if getattr(audio, "tags", None) is None:
            try:
                audio.add_tags()
            except Exception:
                pass
        if getattr(audio, "tags", None) is not None:
            _set_vorbis_like_tags(audio, title, artist, album, album_artist, track_no, year)
            if cover:
                _attach_cover(audio, cover)
        try:
            audio.save()
        except Exception as e:
            logger.warning("[SAVE] save tags failed path=%s err=%s", path, e)
    except Exception as e:
        logger.warning("[SAVE] write tags failed path=%s err=%s", path, e)


def _guess_image_mime(data: bytes) -> str:
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


def _set_vorbis_like_tags(audio, title, artist, album, album_artist, track_no, year) -> None:
    tags = audio.tags
    pairs = [
        ("title", title), ("artist", artist), ("album", album),
        ("albumartist", album_artist), ("date", year),
        ("tracknumber", str(track_no) if track_no else ""),
    ]
    for key, val in pairs:
        if not val:
            continue
        try:
            tags[key] = [val]
        except Exception:
            pass


def _attach_cover(audio, cover: bytes) -> None:
    try:
        from mutagen.flac import FLAC, Picture
    except Exception:
        FLAC = Picture = None
    try:
        from mutagen.mp4 import MP4Cover
    except Exception:
        MP4Cover = None

    try:
        if FLAC is not None and isinstance(audio, FLAC):
            pic = Picture()
            pic.type = 3
            pic.mime = _guess_image_mime(cover)
            pic.desc = "Cover"
            pic.data = cover
            audio.clear_pictures()
            audio.add_picture(pic)
            return
        if MP4Cover is not None and audio.__class__.__name__ == "MP4":
            fmt = MP4Cover.FORMAT_PNG if cover.startswith(b"\x89PNG") else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover, imageformat=fmt)]
            return
    except Exception as e:
        logger.warning("[SAVE] attach cover failed err=%s", e)


def _write_lyric_sidecar(media_path: str, lyric: str) -> None:
    """把歌词写成同名 .lrc（与音频同目录，飞牛按曲目目录扫 sidecar）。"""
    if not lyric or not CONF.get("save_write_lyric", True):
        return
    lrc_path = os.path.splitext(media_path)[0] + ".lrc"
    try:
        tmp = f"{lrc_path}.{uuid4().hex[:8]}.part"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(lyric if lyric.endswith("\n") else lyric + "\n")
        os.replace(tmp, lrc_path)
        adopt_library_perms(lrc_path)
    except Exception as e:
        logger.warning("[SAVE] write lrc failed path=%s err=%s", lrc_path, e)


def _write_cover_sidecar(media_path: str, cover: bytes) -> None:
    """把封面另存为同名图片（与音频同目录）。

    内嵌封面只有部分格式/播放器认（DSD、APE、部分 WAV 都写不进去），
    飞牛的前端也会直接找同目录同名图，所以两种都写一份。写入前若同名
    .jpg/.png 已存在则不覆盖（可能是用户自己的图）。
    """
    if not cover or not CONF.get("save_write_cover", True):
        return
    stem = os.path.splitext(media_path)[0]
    existing = [p for p in (stem + ".jpg", stem + ".jpeg", stem + ".png", stem + ".webp")
                if os.path.exists(p) and os.path.getsize(p) > 0]
    if existing:
        return
    ext = {b"image/png": ".png", b"image/webp": ".webp", b"image/gif": ".gif"}.get(
        _guess_image_mime(cover).encode(), ".jpg")
    img_path = stem + ext
    try:
        tmp = f"{img_path}.{uuid4().hex[:8]}.part"
        with open(tmp, "wb") as f:
            f.write(cover)
        os.replace(tmp, img_path)
        adopt_library_perms(img_path)
    except Exception as e:
        logger.warning("[SAVE] write cover failed path=%s err=%s", img_path, e)


def archive_online_track_blocking(guid: str, body: bytes, info: dict, lyric: str, cover: bytes) -> str:
    """同步归档：命名 → 原子写 → 打标签 → .lrc → 权限 → 标记。返回最终路径或空串。

    全程遵循"先写临时文件再 rename"：飞牛的音乐扫描器可能正在扫这个目录，
    半截文件会被当成坏文件入库。
    """
    if not body or len(body) < 1024:
        return ""
    # 总开关必须在本函数里判定，不能只靠 archive_online_track_async 的上游拦截：
    # 这里才是唯一真正写盘的入口，直接把函数当 API 用（脚本/测试/未来的其它调用方）
    # 时也要尊重 save_enabled=0。
    if not CONF.get("save_enabled"):
        return ""
    # 已归档过就不再写：同样必须在本层兜住，否则绕过 async 包装就会写出
    # 「歌名 (2).flac」这种重复文件。
    if already_saved(guid):
        logger.warning("[SAVE] skip already-saved guid=%s", guid)
        return ""
    max_bytes = int(CONF.get("save_max_bytes") or 0)
    if max_bytes and len(body) > max_bytes:
        logger.warning("[SAVE] skip oversize guid=%s bytes=%d > %d", guid, len(body), max_bytes)
        return ""

    directory, err = resolve_save_dir()
    if not directory:
        logger.warning("[SAVE] skip guid=%s reason=%s", guid, err)
        return ""

    title = str(info.get("title") or "").strip()
    artist = str(info.get("artist") or "").strip()
    if not title:
        f_title, f_artist = guess_meta_from_filename(guid)
        title = title or f_title
        artist = artist or f_artist
    if not title:
        title = f"未知曲目-{song_id_from_online_guid(guid)[:8]}"
    if not artist:
        artist = str(CONF.get("save_artist_fallback") or "未知歌手")

    ext = sniff_audio_ext(body, str(info.get("ext") or "mp3"))
    basename = _ascii_safe(library_basename(title, artist), limit=120)

    dest = unique_library_path(directory, basename, ext)
    tmp = f"{dest}.{uuid4().hex[:8]}.part"
    try:
        with open(tmp, "wb") as f:
            f.write(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, dest)
    except Exception as e:
        logger.warning("[SAVE] write failed dest=%s err=%s", dest, e)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return ""

    info_for_tags = dict(info)
    info_for_tags["_cover_bytes"] = cover
    _write_tags_to_file(dest, info_for_tags)
    adopt_library_perms(dest)
    _write_lyric_sidecar(dest, lyric)
    _write_cover_sidecar(dest, cover)
    remember_media_path(guid, dest)
    mark_saved(guid, dest)
    logger.warning(
        "[SAVE] archived guid=%s -> %s bytes=%d ext=%s cover=%d lyric=%d",
        guid, dest, len(body), ext, len(cover or b""), len(lyric or ""),
    )
    return dest


async def archive_online_track_async(guid: str, body: bytes, ext: str, info: dict,
                                     lyric: str, cover: bytes) -> str:
    """异步包装：串行化 + 丢线程池，别让写盘和大文件标签解析卡住事件循环。"""
    if already_saved(guid) or guid in _ARCHIVE_INFLIGHT:
        return ""
    _ARCHIVE_INFLIGHT.add(guid)
    try:
        async with _ARCHIVE_LOCK:
            merged = dict(info or {})
            if ext and not merged.get("ext"):
                merged["ext"] = ext
            return await asyncio.to_thread(
                archive_online_track_blocking, guid, body, merged, lyric, cover
            )
    finally:
        _ARCHIVE_INFLIGHT.discard(guid)


def find_cache_file(guid: str) -> str | None:
    recalled = recalled_media_path(guid)
    if recalled:
        return recalled
    file_id = online_file_id(guid)
    safe = cache_safe_guid(guid)
    for d in iter_media_dirs():
        if not os.path.isdir(d):
            continue
        for ext in CACHE_EXTS:
            exact = os.path.join(d, f"{safe}.{ext}")
            if os.path.exists(exact) and os.path.getsize(exact) > 0:
                return exact
            pattern = os.path.join(d, f"* - {glob.escape(file_id)}.{ext}")
            for path in glob.glob(pattern):
                if os.path.getsize(path) > 0:
                    return path
    return None










def read_lyric_cache(guid: str) -> str:
    """歌词纯内存缓存；不再读取或要求磁盘 .lrc。"""
    return get_stream_lyric(guid)


def write_lyric_cache(guid: str, text: str, title: str = "", artist: str = "") -> None:
    """歌词纯内存缓存；不落盘，避免写 .lrc/.ref/.part。"""
    text = (text or "").strip()
    if not text:
        return
    if text == read_lyric_cache(guid):
        return
    remember_stream_lyric(guid, text)


async def resolve_online_lyric(request: Request, guid: str) -> str:
    """内存缓存优先；没有再向源站要，拿到就写回内存（不落盘）。"""
    cached = read_lyric_cache(guid)
    if cached:
        return cached

    src = source_from_online_guid(guid)
    if src == "kugou":
        raw_song_id = song_id_from_online_guid(guid)
        text = await resolve_kugou_lyric(raw_song_id)
        if text:
            write_lyric_cache(guid, text)
        return text

    data = await _online_info(request, guid)
    text = str((data or {}).get("lyric") or "").strip()
    if text:
        write_lyric_cache(
            guid,
            text,
            title=str((data or {}).get("title") or ""),
            artist=str((data or {}).get("artist") or ""),
        )
    return text


def media_type_for_ext(ext: str) -> str:
    return {
        "mp3": "audio/mpeg",
        "flac": "audio/flac",
        "wav": "audio/wav",
        "ogg": "audio/ogg",
        "opus": "audio/ogg",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ape": "audio/x-ape",
        "wv": "audio/x-wavpack",
        "dsf": "audio/x-dsd",
        "dff": "audio/x-dff",
        "tta": "audio/x-tta",
        "wma": "audio/x-ms-wma",
        "aiff": "audio/aiff",
    }.get(ext.lower(), "application/octet-stream")


def ext_from_content_type(content_type: str) -> str:
    ct = (content_type or "").lower()
    if "flac" in ct:
        return "flac"
    if "wavpack" in ct or "x-wv" in ct:
        return "wv"
    if "wav" in ct or "wave" in ct:
        return "wav"
    if "opus" in ct:
        return "opus"
    if "ogg" in ct:
        return "ogg"
    if "ape" in ct:
        return "ape"
    if "aiff" in ct:
        return "aiff"
    if "mp4" in ct or "m4a" in ct:
        return "m4a"
    if "aac" in ct:
        return "aac"
    if "mpeg" in ct or "mp3" in ct:
        return "mp3"
    return play_format_from_ext(ct.split("/")[-1] if "/" in ct else "mp3")


_RANGE_UNIT_RE = re.compile(r"\s*bytes\s*=\s*(\d*)\s*-\s*(\d*)\s*\Z", re.I)

RANGE_IGNORE = "ignore"
RANGE_UNSAT = "unsatisfiable"
RANGE_OK = "ok"


def parse_single_byte_range(range_header: str | None, file_size: int) -> tuple[str, int, int]:
    """严格解析单段 byte-range（RFC 7233 §2.1 / §3.1 / §4.4）。三态返回。

    这是个**语义**问题，不只是代码风格：原来的 parse_http_range() 用 None 同时
    表示"没有 Range 头"和"范围不可满足"，调用方没法区分，只能一律当成"没带
    Range"处理 —— 于是越界请求会拿到 200 + 整个文件，播放器一拖进度条就往回
    拉全量。RFC 7233 §4.4 要求这种情况回 416。

    - RANGE_IGNORE : 没有 Range / 语法无效 / 多段 / 未知单位 → §3.1 要求**忽略**
                     Range，回 200 全量（不是 416：能解析单段才谈得上满足与否）
    - RANGE_UNSAT  : 语法合法但整段落在文件之外（start >= size，或 bytes=-0）
                     → 416 + Content-Range: bytes */<size>
    - RANGE_OK     : 可满足的闭区间 [start, end]
    """
    if not range_header:
        return RANGE_IGNORE, 0, 0
    m = _RANGE_UNIT_RE.match(range_header.strip())
    if not m:
        # 多段（bytes=0-1,5-6）我们只服务单段；未知单位（items=0-）同理。
        # 按 RFC 宁可忽略也不要假装满足其中一段。
        return RANGE_IGNORE, 0, 0
    start_s, end_s = m.group(1), m.group(2)
    if start_s == "" and end_s == "":
        return RANGE_IGNORE, 0, 0
    if start_s == "":
        suffix = int(end_s)
        if suffix <= 0:                     # bytes=-0 永远不可满足
            return RANGE_UNSAT, 0, 0
        return RANGE_OK, max(file_size - suffix, 0), file_size - 1
    start = int(start_s)
    if start >= file_size:                  # 起点已在文件之外
        return RANGE_UNSAT, 0, 0
    end = int(end_s) if end_s else file_size - 1
    end = min(end, file_size - 1)
    if start > end:
        return RANGE_UNSAT, 0, 0
    return RANGE_OK, start, end


def etag_matches(if_none_match: str, etag: str) -> bool:
    """If-None-Match 的匹配规则（RFC 7232 §3.2）。弱比较：W/"x" 与 "x" 视为相同。"""
    if not if_none_match:
        return False
    cand = if_none_match.strip()
    if cand == "*":
        return True

    def _norm(v: str) -> str:
        v = v.strip()
        return v[2:].strip() if v.startswith("W/") else v

    target = _norm(etag)
    return any(_norm(part) == target for part in cand.split(","))



def _bytes_cache_headers(body: bytes) -> dict:
    """为内存缓存的音频生成 ETag + Last-Modified + Cache-Control。

    ETag 用内容哈希生成（内容稳定），Last-Modified 用当前时间（首次缓存时刻近似）。

    ⚠ 这里**只把 ETag 提供给客户端**用于缓存，服务端并不据此判 304：
    内存版的 ETag 每来一个请求都要对整首算一遍 md5，"判 304"比"直接把数据发出去"
    还贵。真正的 304 在本地文件版 serve_file_with_range() 里 —— 那里用
    size-mtime 弱 ETag，几乎零成本，所以判得起。
    """
    etag = hashlib.md5(body).hexdigest()
    now_ts = time.time()
    mtime_str = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(now_ts))
    return {
        "ETag": f'"{etag}"',
        "Last-Modified": mtime_str,
        "Cache-Control": "private, max-age=86400, must-revalidate",
        "Access-Control-Expose-Headers": "Accept-Ranges, Content-Range, Content-Length, ETag, Last-Modified",
    }


def serve_bytes_with_range(body: bytes, range_header: str | None, media_type: str) -> Response:
    """纯内存响应：不落盘，仅在当前进程内缓存的音频上支持 Range。

    越界 Range 与本地文件版共用 parse_single_byte_range()，两处给出同一个答案。
    这不是洁癖：同一首歌在"刚播过、还在内存缓存"和"已落盘"两种状态下，对同一个
    越界 Range 若一个回 200、一个回 416，问题就变成"时好时坏"，几乎无法复现。

    这里**不做** 304：内存版的 ETag 是内容 md5（_bytes_cache_headers 里现算），
    每来一个请求都要对整首算一遍，比省下的那点流量贵得多。留待 1.0.3。
    """
    file_size = len(body)
    kind, start, end = parse_single_byte_range(range_header, file_size)
    cache_hdrs = _bytes_cache_headers(body)

    def iter_bytes(offset: int, length: int) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            stop = offset + length
            while pos < stop:
                yield body[pos:min(pos + 64 * 1024, stop)]
                pos += 64 * 1024

        return gen()

    if kind == RANGE_UNSAT:
        logger.info(
            "[RANGE] 内存版不可满足 → 416 size=%d range=%r", file_size, range_header
        )
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{file_size}",
                "Accept-Ranges": "bytes",
                **cache_hdrs,
            },
        )

    if kind == RANGE_IGNORE:
        return StreamingResponse(
            iter_bytes(0, file_size),
            status_code=200,
            headers={
                "Content-Type": media_type,
                "Content-Length": str(file_size),
                "Accept-Ranges": "bytes",
                **cache_hdrs,
            },
        )

    length = end - start + 1
    return StreamingResponse(
        iter_bytes(start, length),
        status_code=206,
        headers={
            "Content-Type": media_type,
            "Content-Length": str(length),
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Accept-Ranges": "bytes",
            **cache_hdrs,
        },
    )


async def serve_file_with_range(
    path: str,
    range_header: str | None,
    media_type: str,
    request: Request | None = None,
) -> Response:
    """从本地文件服务音频：200 / 206 / 304 / 416。

    与 serve_bytes_with_range 的区别：内容来自磁盘，**流式读**，绝不把整首
    flac（高音质常见几十上百 MB）读进内存 —— 内存里那份缓存有 48 MiB 上限，
    而这里必须能服务任意大小的本地文件。
    """
    try:
        st = os.stat(path)
        file_size = st.st_size
    except OSError as e:
        logger.warning("[LOCAL-FIRST] stat 失败 path=%s err=%s", path, e)
        return JSONResponse(
            content={"code": 404, "msg": "local file unavailable", "data": None},
            status_code=404,
        )
    if file_size <= 0:
        return JSONResponse(
            content={"code": 404, "msg": "local file empty", "data": None},
            status_code=404,
        )

    # 本地文件存完就固定，size-mtime 做弱 ETag 足够，比内存版算 md5 便宜得多。
    etag = f'"{file_size:x}-{int(st.st_mtime):x}"'
    last_mod = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(st.st_mtime))
    base_hdrs = {
        "ETag": etag,
        "Last-Modified": last_mod,
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=86400",
        "Access-Control-Expose-Headers": (
            "Accept-Ranges, Content-Range, Content-Length, ETag, Last-Modified"
        ),
    }

    # 条件请求：命中就直接 304，连文件都不打开（RFC 7232 §4.1）。
    # 304 不带正文，也不带 Content-Length —— 带上会让部分播放器误判成"0 字节"。
    if request is not None and etag_matches(request.headers.get("if-none-match") or "", etag):
        logger.info("[LOCAL-FIRST] 304 not-modified path=%s size=%d", path, file_size)
        return Response(status_code=304, headers=base_hdrs)

    kind, start, end = parse_single_byte_range(range_header, file_size)
    if kind == RANGE_UNSAT:
        # 只回 416 + Content-Range: bytes */size。绝不回落成 200 ——
        # 那会让"拖一下进度条"变成"重新下载整个文件"。
        logger.info(
            "[LOCAL-FIRST] range 不可满足 → 416 path=%s size=%d range=%r",
            path, file_size, range_header,
        )
        return Response(
            status_code=416,
            headers={**base_hdrs, "Content-Range": f"bytes */{file_size}"},
        )

    def iter_file(offset: int, length: int) -> AsyncGenerator[bytes, None]:
        async def gen() -> AsyncGenerator[bytes, None]:
            pos = offset
            stop = offset + length
            try:
                with open(path, "rb") as f:
                    f.seek(pos)
                    while pos < stop:
                        chunk = f.read(min(256 * 1024, stop - pos))
                        if not chunk:
                            break
                        pos += len(chunk)
                        yield chunk
            except Exception as e:
                # 生成器已经交给 StreamingResponse，此时无法改成回落 CDN；
                # 只能记日志 + 结束流（客户端表现为播放中断，可重试）。
                logger.warning("[LOCAL-FIRST] 读文件失败 path=%s pos=%s err=%s", path, pos, e)

        return gen()

    if kind == RANGE_IGNORE:
        return StreamingResponse(
            iter_file(0, file_size),
            status_code=200,
            headers={
                **base_hdrs,
                "Content-Type": media_type,
                "Content-Length": str(file_size),
            },
        )

    length = end - start + 1
    return StreamingResponse(
        iter_file(start, length),
        status_code=206,
        headers={
            **base_hdrs,
            "Content-Type": media_type,
            "Content-Length": str(length),
            "Content-Range": f"bytes {start}-{end}/{file_size}",
        },
    )
def get_upstream_client(fastapi_app: FastAPI) -> httpx.AsyncClient:
    client = getattr(fastapi_app.state, "upstream_client", None)
    if client is None:
        transport = httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"])
        client = httpx.AsyncClient(transport=transport, base_url="http://unix", timeout=30.0)
        fastapi_app.state.upstream_client = client
    return client


def _is_get_request(request: Request) -> bool:
    """代理只接管 GET 请求，其他方法一律透传上游。

    音乐端（/music/api/v1）所有被接管路由统一走此闸门：POST/PUT/DELETE/
    PATCH/HEAD/OPTIONS 等不进入本代理的处理逻辑，直接原样转上游，避免
    代理改动非 GET 请求语义、请求体或返回体。
    """
    return request.method.upper() == "GET"


# 1.3.8 转码兜底：在线 guid 的 POST 不再透传给 trim-music。
# 依据（真机日志 2026-12-22）：透传给 trim-music 只得 200/401（401 是飞牛本体鉴权），
# 客户端每首都跳过；随后 GET /track/stream 走本地在线源 206 正常播放。
# 所以在线 guid 直接回"转码就绪"，本地/未知 guid 仍原样透传。
# 只拦"开转码"（body 的 output 为非空 dict/list）；关转码（output 空/缺省）保持透传，
# 实测那是 1 次 401 INVALID TOKEN，客户端随后 GET /track/stream 206 正常播。
# 日志限频：同一 guid 每进程只记一次，总量封顶 _ONLINE_FALLBACK_LOG_MAX 条。
_ONLINE_FALLBACK_LOGGED: set[str] = set()
_ONLINE_FALLBACK_LOG_MAX = 50
_ONLINE_FALLBACK_LOCK = threading.Lock()

# 兜底后客户端是否改走 GET /track/stream：命中时记 guid -> 时间戳，stream 入口
# 60 秒内配对一次。容量封顶 200，超了丢最旧的。只放 guid 与时间，不碰凭据。
_FALLBACK_STREAM_PENDING: "OrderedDict[str, float]" = OrderedDict()
# 配对日志要带命中时的 body_len/output_keys；与上面同生同灭。
_FALLBACK_HIT_DETAIL: dict[str, tuple[int, tuple[str, ...]]] = {}
_FALLBACK_STREAM_MAX = 200
_FALLBACK_STREAM_WINDOW_S = 60.0


def _log_online_transcode_fallback(
    route: str, guid: str, body_len: int = 0, output_keys: tuple[str, ...] = (),
) -> None:
    with _ONLINE_FALLBACK_LOCK:
        if guid in _ONLINE_FALLBACK_LOGGED or len(_ONLINE_FALLBACK_LOGGED) >= _ONLINE_FALLBACK_LOG_MAX:
            return
        _ONLINE_FALLBACK_LOGGED.add(guid)
    _record_fallback_stream_pending(guid, body_len, output_keys)
    logger.warning(
        "online transcode fallback route=%s guid=%s body_len=%d output_keys=%s "
        "(客户端应改走 GET /track/stream)",
        route, guid[:28], body_len, list(output_keys),
    )


def _record_fallback_stream_pending(
    guid: str, body_len: int = 0, output_keys: tuple[str, ...] = (),
) -> None:
    now = time.time()
    with _ONLINE_FALLBACK_LOCK:
        older = [g for g, ts in _FALLBACK_STREAM_PENDING.items()
                 if now - ts >= _FALLBACK_STREAM_WINDOW_S]
        for g in older:
            del _FALLBACK_STREAM_PENDING[g]
            _FALLBACK_HIT_DETAIL.pop(g, None)
        _FALLBACK_STREAM_PENDING.pop(guid, None)
        _FALLBACK_STREAM_PENDING[guid] = now
        _FALLBACK_HIT_DETAIL[guid] = (body_len, tuple(output_keys))
        while len(_FALLBACK_STREAM_PENDING) > _FALLBACK_STREAM_MAX:
            old_guid, _ = _FALLBACK_STREAM_PENDING.popitem(last=False)
            _FALLBACK_HIT_DETAIL.pop(old_guid, None)


def _pop_fallback_stream_pending(guid: str) -> bool:
    """guid 在 60 秒内兜底命中过则删掉配对并返回 True（每次命中只配对一次）。"""
    if not guid:
        return False
    with _ONLINE_FALLBACK_LOCK:
        ts = _FALLBACK_STREAM_PENDING.pop(guid, None)
    fresh = ts is not None and time.time() - ts < _FALLBACK_STREAM_WINDOW_S
    if not fresh:
        with _ONLINE_FALLBACK_LOCK:
            _FALLBACK_HIT_DETAIL.pop(guid, None)
    return fresh


def _transcode_output_summary(body: bytes) -> tuple[bool, tuple[str, ...]]:
    """读请求体里的 output 字段：返回 (是否非空 dict/list, 键名列表)。

    未开转码时客户端发的 output 是 {} / [] / 缺省 —— 这些都算"没开"，调用方
    必须保持原透传。JSON 解析失败时按表单看一下（text/plain 的 output=aac 也算开）。
    """
    if not body:
        return False, ()
    try:
        obj = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        obj = None
    if obj is None:
        text = body.decode("utf-8", "replace")
        if text.isprintable() and "=" in text:
            form = parse_qs(text, keep_blank_values=True)
            return bool(form.get("output") and form["output"][0]), ()
        return False, ()
    if not isinstance(obj, dict):
        return False, ()
    output = obj.get("output")
    if isinstance(output, dict) and output:
        return True, tuple(sorted(str(k) for k in output.keys()))
    if isinstance(output, list) and output:
        return True, ()
    return False, ()


async def _online_transcode_fallback_hit(request: Request, guid: str) -> tuple[bool, int, tuple[str, ...]]:
    """在线 guid 且 output 非空才算命中兜底。返回 (是否命中, body 长度, output 键名)。

    判定**只看 body**：GET 查询串里的 guid/output 不算（线上实测形态都在 body 里，
    只看 body 才不会把别处的 output 参数误当成开转码）。
    """
    if not is_online_guid(guid):
        return False, 0, ()
    body = await request.body()
    is_open, output_keys = _transcode_output_summary(body)
    return is_open, len(body), output_keys


def _transcode_online_guid(body: bytes) -> str:
    """非 GET 的转码请求：guid 取自 body（JSON / 表单），不读查询串。"""
    if not body:
        return ""
    try:
        obj = json.loads(body.decode("utf-8", "replace"))
    except Exception:
        obj = None
    if isinstance(obj, dict):
        for k in _DIAG_GUID_KEYS:
            v = obj.get(k)
            if isinstance(v, str) and v:
                return v
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return str(v)
        return ""
    text = body.decode("utf-8", "replace")
    if text.isprintable() and "=" in text:
        form = parse_qs(text, keep_blank_values=True)
        for k in _DIAG_GUID_KEYS:
            if form.get(k) and form[k][0]:
                return form[k][0]
    return ""


async def forward_to_upstream(request: Request, client: httpx.AsyncClient) -> Response:
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"

    headers = copy_incoming_headers(request)
    body = await request.body()

    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req, stream=True)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})

    async def body_stream() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        body_stream(),
        status_code=resp.status_code,
        headers=resp_headers,
    )


# ---------------------------------------------------------------- P0-2 取证
# 事故现象：飞牛【音乐】偶尔发 `POST /music/api/v1/track/transcode`，代理按
# "非 GET 一律透传"转给上游，上游回 401，之后播放就没了下文。
#
# 之所以定不了案：日志里只有一行状态码，看不到
#   ① 请求体长什么样（App 发的是在线 guid 还是本地 guid？）
#   ② 请求头带了哪些鉴权字段（cookie / token 到底有没有带）
#   ③ 上游的 401 正文说了什么（酷狗上游会把业务错误也返回成 5xx，只看状态码
#      分不清"没带凭证"还是"凭证不对"还是"参数错"，得读 error_code）
# 所以下面这段只加**观测**，不改任何转发行为。
#
# 注意两点：
#  1. **不新增配置键**。给诊断日志加一个 FNMUSIC_DIAG_* 开关看似合理，但按
#     MEMORY 里那条"配置写得进、读不回"的教训，新键要同时改 CONF、.env 写入、
#     启动回读白名单、文档四处，漏一处就是"设置不生效"的老毛病。诊断日志固定
#     打开（路径只覆盖非 GET 的少量请求），要关就删代码，不留半开的开关。
#  2. **只记长度不记值**。cookie/token 一律不落日志，防止凭据进文件
#     （proxy.log 是 0644）。guid 是曲目哈希不是凭据，可记，但截断。

_DIAG_GUID_KEYS = ("guid", "trackGUID", "trackGuid", "coverId", "id", "trackId")
_DIAG_AUTH_KEYS = ("cookie", "authorization", "x-trim-music-temp-token")


def _diag_auth_summary(request: Request) -> str:
    """鉴权头摘要：只记"有没有、多长"，绝不记值。"""
    parts = []
    for k in _DIAG_AUTH_KEYS:
        v = request.headers.get(k)
        parts.append(f"{k}:{len(v)}" if v else f"{k}:-")
    return ",".join(parts)


def _diag_body_summary(raw: bytes) -> tuple[str, str]:
    """请求体摘要。返回 (描述, 其中像 guid 的那个字段值)。"""
    if not raw:
        return "empty", ""
    ctype = ""
    guid_val = ""
    # JSON 优先（飞牛前端大多发 JSON）
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        obj = None
    if isinstance(obj, dict):
        ctype = "json"
        keys = sorted(obj.keys())
        for k in _DIAG_GUID_KEYS:
            if isinstance(obj.get(k), str) and obj[k]:
                guid_val = obj[k]
                break
        return f"json keys={keys} len={len(raw)}", guid_val
    # 退一步当表单看。
    # **必须只对"看起来真是文本"的体做这一步**：body 里混进二进制是常事
    # （客户端塞压缩数据、截断的多字节序列）。parse_qs 对不可打印字符照收，
    # 会把 `\x00\x01\x02binary-garbage` 原样当成键名返回 —— 那就等于把二进制
    # 灌进 0644 的日志文件。宁可只记 "other len=N"。
    text = raw.decode("utf-8", "replace")
    if text.isprintable() and "=" in text:
        form = parse_qs(text, keep_blank_values=True)
        for k in _DIAG_GUID_KEYS:
            if form.get(k) and form[k][0]:
                guid_val = form[k][0]
                break
        return f"form keys={sorted(form.keys())} len={len(raw)}", guid_val
    return f"other len={len(raw)}", ""


async def forward_to_upstream_diag(
    request: Request, client: httpx.AsyncClient, tag: str,
) -> Response:
    """forward_to_upstream 的"带取证"版本，转发语义逐字节相同。

    与 forward_to_upstream 的差别只有观测：
      - 转发前打一条 `[DIAG]` 日志（方法/路径/query、请求体里的字段、
        鉴权头长度、是否在线 guid）
      - 上游回 4xx/5xx 时把**错误体**也读下来记日志（错误体通常很小；
        成功路径仍走流式，不缓冲、不换响应对象）
    """
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"

    headers = copy_incoming_headers(request)
    body = await request.body()
    body_desc, guid_val = _diag_body_summary(body)
    is_online = "yes" if (guid_val and is_online_guid(guid_val)) else ("no" if guid_val else "-")
    logger.warning(
        "[DIAG] %s %s %s query=%s body=(%s) guid=%s is_online=%s auth=[%s]",
        tag, request.method.upper(), request.url.path,
        dict(request.query_params) or "-",
        body_desc,
        (guid_val[:28] + ("…" if len(guid_val) > 28 else "")) if guid_val else "-",
        is_online,
        _diag_auth_summary(request),
    )

    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req, stream=True)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})

    # 4xx/5xx：把错误体先读下来记日志（错误体通常很小，且 `error_code` 就藏在
    # 这里面 —— 上游把"未登录/参数错/分页越界"都返回成 4xx/5xx，只看状态码分不清。
    # 读完仍用 **StreamingResponse** 原样吐回去：与 forward_to_upstream 的响应类型
    # 保持一致（都不带 content-length），确保这层观测不改变任何响应语义。
    # 2xx 不预读：保持流式，避免把整段音频缓冲进内存。
    pre_read: bytes | None = None
    if resp.status_code >= 400:
        try:
            pre_read = await resp.aread()
            await resp.aclose()
            snippet = pre_read[:512].decode("utf-8", "replace")
            logger.warning(
                "[DIAG] %s upstream_status=%s bytes=%d body=%r",
                tag, resp.status_code, len(pre_read), snippet,
            )
        except Exception as e:  # pragma: no cover - 网络异常时不阻断转发
            logger.warning("[DIAG] %s 读取错误体失败 err=%s", tag, e)
            pre_read = None
    else:
        logger.warning("[DIAG] %s upstream_status=%s", tag, resp.status_code)

    async def body_stream() -> AsyncGenerator[bytes, None]:
        if pre_read is not None:
            yield pre_read
            return
        try:
            async for chunk in resp.aiter_bytes():
                yield chunk
        finally:
            await resp.aclose()

    return StreamingResponse(
        body_stream(),
        status_code=resp.status_code,
        headers=resp_headers,
    )


async def fetch_upstream_envelope(request: Request, client: httpx.AsyncClient) -> Response | dict:
    """透传上游并解析 JSON 信封。失败时返回 Response，成功返回 dict。"""
    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)
    body = await request.body()
    req = client.build_request(
        method=request.method,
        url=url_path,
        headers=headers,
        content=body if body else None,
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    if not isinstance(payload, dict):
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    payload["_ext_headers"] = resp_headers
    payload["_ext_status"] = resp.status_code
    return payload


async def fetch_upstream_envelope_at(
    request: Request, client: httpx.AsyncClient, path: str,
    params: dict | None = None,
) -> Response | dict:
    """按指定路径请求飞牛上游并解析 JSON 信封。

    fetch_upstream_envelope 透传的是 request.url.path（当前请求路径），
    在 /static/cover 处理过程中调用它去取歌手/专辑名字，实际请求的还是
    /static/cover，上游返回图片流导致 JSON 解析失败、名字取不到。
    本函数固定请求 path（如 /music/api/v1/artist/detail?guid=<g>），
    鉴权头仍透传当前请求（上游靠 token 判断调用方身份）。
    """
    headers = copy_incoming_headers(request)
    req = client.build_request(
        method="GET",
        url=path,
        params=params,
        headers=headers,
    )
    resp = await client.send(req)
    resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
    if resp.status_code != 200:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    try:
        payload = resp.json()
    except Exception:
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    if not isinstance(payload, dict):
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    payload["_ext_headers"] = resp_headers
    payload["_ext_status"] = resp.status_code
    return payload


def ensure_search_list(upstream_json: dict) -> list:
    """保证 data.list 存在，本地 0 条时仍能追加在线条目。"""
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {}
        upstream_json["data"] = data
    target = get_by_path(upstream_json, CONF["search_list_path"])
    if isinstance(target, list):
        return target
    for key in ("list", "items", "tracks", "records"):
        if isinstance(data.get(key), list):
            if key != "list":
                data["list"] = data[key]
            return data["list"]
    data["list"] = []
    if "total" not in data:
        data["total"] = 0
    return data["list"]


def _search_data_root(upstream_json: dict) -> dict:
    parts = CONF["search_list_path"].split(".")
    parent = upstream_json
    for p in parts[:-1]:
        if isinstance(parent, dict) and p in parent:
            parent = parent[p]
    if isinstance(parent, dict):
        return parent
    data = upstream_json.get("data")
    if isinstance(data, dict):
        return data
    return {}


def _read_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


def _kugou_page_params(cap: int, step: int) -> list[tuple[int, int, int]]:
    """生成酷狗分页序列，末页用「剩余条数」当 size，避免越界。

    酷狗 /search 有结果条数上限 cap（歌曲/歌单 480，专辑/歌手 500），且末页
    必须满足 from + size <= cap，否则返回 149 "Out Page Range"（HTTP 502，
    body 里 error_code=149 / from / size）。

    关键：酷狗的 from 是按**本次请求的 size** 算的，不是固定步长：
        from = (page - 1) * size
    所以末页的 size 变小了，页号也必须跟着重算：page = offset // size + 1，
    否则 from 会偏到错误区间（例：cap=480 step=50 时末页若取 (10,30)，
    from=(10-1)*30=270，实际取的是 270~300，不是想要的 450~480）。

    步长 step 固定；前若干页各取 step 条，最后一页用 remainder = cap -
    offset 当 size，页号取 offset // remainder + 1，使 from + size 恰好等于
    cap，不越界。数据覆盖无缝：前段 0~offset，末页 offset~cap。

    例：cap=480, step=50 -> (1,50)...(9,50) 后接 (16,30)：from=450, 450+30=480。
        cap=500, step=50 -> 正好 (1,50)...(10,50)，450+50=500 同样不越界。
        cap=99,  step=50 -> (1,50) 后接 (3,25)(6,12)(37,2)：remainder 不整除
        offset 时逐步降级 size，保证 from 始终精确落在 offset，不丢不重。

    返回 [(page, size, page_total), ...]，page_total = from + size。
    """
    step = max(1, int(step))
    out: list[tuple[int, int, int]] = []
    offset = 0
    while offset < cap:
        s = min(step, cap - offset)
        if offset > 0:
            # from = (page-1)*size，要精确落在 offset 必须 size 整除 offset；
            # 否则页号算出来 from 会错位（如 offset=50 时 size=49 -> from=49）。
            while offset % s != 0:
                s -= 1
        page = offset // s + 1
        out.append((page, s, offset + s))
        offset += s
    return out



def merge_online_tracks(
    upstream_json: dict,
    online_data: dict | list[dict] | None,
    page: int = 1,
    size: int | None = 50,
) -> dict:
    target_list = ensure_search_list(upstream_json)
    for item in target_list:
        if isinstance(item, dict) and not is_online_guid(str(item.get("guid") or "")):
            if item.get("coverId") in (None, ""):
                item["coverId"] = str(item.get("guid") or "")
    if isinstance(online_data, dict):
        online_result = online_data
        raw_items = online_data.get("items", [])
    elif isinstance(online_data, list):
        online_result = None
        raw_items = online_data
    else:
        online_result = None
        raw_items = []

    parent = _search_data_root(upstream_json)
    official_total = _read_int(parent.get("total"), len(target_list))

    if not raw_items:
        logger.warning(
            "[SEARCH_MERGE] official_count=%d official_total=%d online_items=%d online_total=%d page=%d size=%d",
            len(target_list), official_total, 0, 0, page, size,
        )
        return upstream_json

    # 官方在前、酷狗在后，原样全部追加，不做跨源去重（与 meta 侧口径一致）。
    # 同名的官方曲目与酷狗曲目是不同的可播放对象，全部保留由用户自选。
    added_online = 0
    for online_item in raw_items:
        if isinstance(online_item, dict):
            target_list.append(build_online_track(online_item))
            added_online += 1

    # total 恒等于实际返回条数，绝不使用两侧的「声明总数」。
    #
    # 旧逻辑 total = official_total + online_total 用的是两边的声明总数，与
    # 列表实际条数无关：早期版本 本兮 官方声明 22 + 酷狗声明 480 = 502，
    # 而列表因去重只剩 316 项，客户端按 502 算出十页，翻到第三页就空
    # ——表现为「没有返回所有结果」。去掉去重后 502 与实际条数一致，
    # 但酷狗 total 仍是结果上限值而非实际计数（周杰伦只有 99 首同样报
    # 480），所以 total 只能取合并后的真实条数。
    online_total = added_online

    # PC 端按 page/size 切片；手机端不传 page/size 时 page=1/size=50 由路由
    # 层改写为全量（见 search_track），故此处切片是安全的。
    # 切片前记录 total 作为「全量条数」，切片后写回 parent，前端据此算页数。
    total = len(target_list)
    # 官方实际合并条数：在切片前就算好，切片后列表变短不能再用 len 倒推。
    official_items = total - added_online
    if size is not None and total > 0:
        # 整表换成「本页那一段」。必须用全量快照切片后再赋回：
        # target_list 是原列表的引用，就地删改会把 data.list 本身弄坏。
        # 不能用 [start:] = [] 这种「删到末尾」写法——page=1 时 start=0，
        # 会把整张表清空（实测 page=1 returned=0、page=2 只剩 50 条）。
        full = list(target_list)
        start = max(0, (page - 1) * size)
        del target_list[:]
        target_list.extend(full[start:start + size])
        parent["total"] = total
    elif total > 0:
        parent["total"] = total
    logger.warning(
        "[SEARCH_MERGE] official_items=%d official_declared=%d online_items=%d online_declared=%d total=%d page=%d size=%d returned=%d",
        official_items, official_total, added_online,
        _read_int((online_result or {}).get("total"), 0), total, page, size,
        len(target_list),
    )

    return upstream_json


def _slice_meta_list(target_list: list, total: int, page: int, size: int | None) -> None:
    """把合并后的全量列表就地换成目标页那一段（不切片则原样保留）。

    target_list 是原列表的引用，不能用 [start:] = [] 这种「删到末尾」写法
    ——page=1 时 start=0 会把整表清空。正确做法是先取全量快照再切片赋回。
    越界页（page 超出范围）返回空列表，不报错。
    """
    if size is None or total <= 0:
        return
    full = list(target_list)
    start = max(0, (page - 1) * size)
    del target_list[:]
    target_list.extend(full[start:start + size])


def merge_search_meta(
    upstream_json: dict,
    kugou_payload: dict | None,
    tag: str = "meta",
) -> dict:
    """歌手 / 歌单 / 专辑搜索：官方（本地+飞牛线上）结果在前，酷狗结果在后。

    此前三个 /search/{artist,playlist,album} 路由只要有酷狗结果就直接
    整包返回 kugou_payload，官方搜索结果被整个替换掉（本地歌手被覆盖）；
    且请求上游的这一步从未发生过。

    - 不去重：本地/飞牛线上与酷狗是不同数据源，同名歌手/专辑/歌单是
      不同的可播放对象，全部保留，官方在前、酷狗在后；由用户自行选择
      点哪一个（与 /search/track 的行为一致）
    - 空 coverId 一律兜底为本项自身 guid（本地/线上均同）：
      本地曲目无专辑封面时上游标 coverId=null；酷狗侧 guid 形如
      online:kugou:{artist|album|playlist}:<id>，封面路由本身就该按
      guid 解析，不能因带 online: 前缀就跳过
    - 酷狗侧失败/为空时原样返回官方结果（切片口径不变）
    - total 恒等于实际合并条数（切片前算好再写回），不用两侧声明总数；
      客户端传 page/size 时只回该页那一段，未传则回合并全量
    """
    target_list = ensure_search_list(upstream_json)

    def _fill_cover(item: dict) -> None:
        """空 coverId 兜底为本项自身 guid（本地/线上/酷狗项均适用）。

        酷狗 item 的 guid 形如 online:kugou:{artist|album|playlist}:<id>，
        封面路由本就按 guid 解析，不能因带 online: 前缀就跳过。
        """
        guid = str(item.get("guid") or "").strip()
        if guid and item.get("coverId") in (None, ""):
            item["coverId"] = guid

    # 官方（本地+飞牛线上）项先补一遍；酷狗项在 append 时补。
    for item in target_list:
        if isinstance(item, dict):
            _fill_cover(item)

    kugou_list: list[dict] = []
    kugou_total = 0
    if isinstance(kugou_payload, dict):
        if isinstance(kugou_payload.get("code"), int) and kugou_payload.get("code") != 0:
            kugou_list = []
        else:
            kd = kugou_payload.get("data")
            if isinstance(kd, dict) and isinstance(kd.get("list"), list):
                kugou_list = [x for x in kd["list"] if isinstance(x, dict)]
                kugou_total = _read_int(kd.get("total"), len(kugou_list))

    official_total = _read_int(_search_data_root(upstream_json).get("total"), len(target_list))

    if not kugou_list:
        total = len(target_list)
        official_items = total
        _search_data_root(upstream_json)["total"] = total
        logger.warning(
            "[SEARCH_%s] official_count=%d official_declared=%d kugou_items=0 kugou_declared=0 total=%d",
            tag.upper(), official_items, official_total, total,
        )
        return upstream_json

    # 酷狗项按原序全部追加（不去重）
    merged = []
    for item in kugou_list:
        _fill_cover(item)
        merged.append(item)

    # 官方实际合并条数：此刻尚未 extend，target_list 就是官方条目本身。
    # 不能减 len(merged)（那是酷狗条数），官方为 0 时会算出负数。
    official_items = len(target_list)

    target_list.extend(merged)
    # total 恒等于实际合并条数，不用两侧的声明总数：
    # 酷狗的 total 是结果条数上限值（歌手/专辑 500、歌单 480）而非实际计数，
    # 相加会让前端按虚高页数翻页、翻到空页。
    total = len(target_list)
    _search_data_root(upstream_json)["total"] = total

    logger.warning(
        "[SEARCH_%s] official_count=%d official_declared=%d kugou_items=%d kugou_declared=%d total=%d",
        tag.upper(), official_items, official_total, len(kugou_list), kugou_total, total,
    )
    return upstream_json


def _apply_meta_page(envelope: dict, page: int, size: int | None) -> dict:
    """把已合并的全量 envelope 就地切成目标页那一段，返回同一对象。

    必须由调用方先 deepcopy 再传入：_slice_meta_list 是就地替换 list 内容，
    直接切缓存里的对象会让第二次请求拿到已被切短的全量（第 2 页变成空表）。
    size 为 None（手机端）时不切，返回合并全量。
    """
    target_list = ensure_search_list(envelope)
    total = _read_int(_search_data_root(envelope).get("total"), len(target_list))
    _slice_meta_list(target_list, total, page, size)
    return envelope


async def _upstream_search_envelope(
    request: Request, client: httpx.AsyncClient
) -> dict | None:
    """拉取官方搜索结果（内存分页：剥掉客户端 page/size，取官方全量）。

    只有 merged_search_meta 一个调用方，它恒按「取全量 + 内存切片」处理，
    故这里固定剥掉分页参数——否则官方只回单页，合并后官方条目数少于真实
    条数（歌手/专辑/歌单本地库普遍有上百条，单页只回 24/50 条）。
    非 200 / 非 JSON / code!=0 一律返回 None，调用方决定回退。
    """
    params = dict(request.query_params)
    params.pop("page", None)
    params.pop("size", None)
    url_path = f"{request.url.path}?{urlencode(params)}" if params else request.url.path
    headers = copy_incoming_headers(request)
    req = client.build_request("GET", url_path, headers=headers)
    resp = await client.send(req)
    if resp.status_code != 200:
        logger.warning("[SEARCH_META_UPSTREAM] http=%s path=%s", resp.status_code, request.url.path)
        return None
    try:
        payload = resp.json()
    except Exception:
        logger.warning("[SEARCH_META_UPSTREAM] non-json path=%s", request.url.path)
        return None
    if not isinstance(payload, dict) or payload.get("code") != 0:
        logger.warning(
            "[SEARCH_META_UPSTREAM] bad envelope path=%s code=%r",
            request.url.path, payload.get("code") if isinstance(payload, dict) else None,
        )
        return None
    return payload


async def merged_search_meta(
    request: Request,
    fetcher: Callable[..., Awaitable[dict | None]],
    tag: str,
    cap: int = 500,
) -> Response:
    """歌手/歌单/专辑搜索的统一处理：官方在前，酷狗在后。

    空关键词原样透传上游（官方默认列表），不发酷狗请求。
    酷狗侧失败时不影响官方结果；上游侧失败时用酷狗结果兜底，
    两者都拿不到则再透传上游原始响应。

    内存分页：官方侧与酷狗侧都取全量，合并后按客户端 page/size 切片。
    - 客户端传 page/size（PC 网页，飞牛每页 50）：合并全量后只回该页那一段，
      total 保留全量条数，前端据此算页数。
    - 客户端未传 page/size（手机端）：合并全量整体返回，客户端不需要翻页。
      酷狗 /search 不支持一次全量，只能按余数末页法循环翻页。
    """
    if not CONF.get("merge_search_meta", True):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    keyword = extract_keyword(request)
    if not keyword:
        return await forward_to_upstream(request, upstream_client)

    # page/size 只用于内存切片，酷狗侧恒按全量轮询。
    try:
        page = max(1, int(request.query_params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    size_str = request.query_params.get("size")
    try:
        # 没传 size = 手机端：返回合并全量，不切片（size=None）。
        size = int(size_str) if size_str else None
    except (TypeError, ValueError):
        size = None
    if size is not None and size < 1:
        size = None

    # 1.0.8：防抖 + 世代号（同 /search/track）。首次搜索才等待，翻页不延迟。
    scope = _search_scope(request)
    gen = await _wait_search_debounce(scope, keyword, first_page=(page <= 1))
    if _search_stale(scope, gen):
        logger.warning("[SEARCH_META_DEBOUNCE_STALE] tag=%s keyword=%r gen=%d", tag, keyword, gen)
        return JSONResponse(content=_empty_search_envelope())

    # 缓存命中：直接对深拷贝切片返回，不再发任何上游 / 酷狗请求。
    # 酷狗全量轮询要 10 次请求，每次翻页都重跑会让同一关键词的翻页代价
    # 线性放大（线上实测翻 3 页触发 90 次酷狗请求）。
    cache_key = f"meta:{tag}:{keyword}"
    now = _SEARCH_CLOCK()
    entry = _META_CACHE.get(cache_key)
    if entry is not None and now - entry.get("ts", 0) < _search_ttl(entry):
        # 先切片再打日志：切片前算 len 会把全量条数当返回条数，误导排查。
        envelope = _apply_meta_page(copy.deepcopy(entry["payload"]), page, size)
        logger.warning(
            "[SEARCH_%s] cache hit keyword=%r total=%d page=%d size=%s returned=%d",
            tag.upper(), keyword, _read_int(_search_data_root(envelope).get("total"), 0),
            page, size, len(ensure_search_list(envelope)),
        )
        return JSONResponse(content=envelope)

    # 未命中：酷狗全量轮询 + 官方全量并发拉取，合并后缓存，再切片返回。
    # 酷狗 /search 不支持一次全量，按余数末页法轮询全部结果再合并。
    async def _fetch_and_merge() -> Response:
        kugou_task = asyncio.create_task(_fetch_kugou_all_pages(fetcher, request.app, keyword, tag=tag, cap=cap))
        upstream_task = asyncio.create_task(_upstream_search_envelope(request, upstream_client))
        try:
            kugou_payload, upstream_json = await asyncio.gather(kugou_task, upstream_task)
        except asyncio.CancelledError:
            for t in (kugou_task, upstream_task):
                if not t.done():
                    t.cancel()
            raise
        except Exception:
            for t in (kugou_task, upstream_task):
                if not t.done():
                    t.cancel()
            raise

        if not isinstance(upstream_json, dict):
            if isinstance(kugou_payload, dict):
                return JSONResponse(content=kugou_payload, status_code=200)
            return await forward_to_upstream(request, upstream_client)

        # 返回前再查一次 stale：旧请求不写缓存、不返回旧结果（覆盖新结果）。
        if _search_stale(scope, gen):
            logger.warning("[SEARCH_META_STALE_DROP] tag=%s keyword=%r gen=%d", tag, keyword, gen)
            return JSONResponse(content=_empty_search_envelope())

        envelope = merge_search_meta(upstream_json, kugou_payload, tag=tag)
        # 分级缓存分类：total 用合并后真实条数；complete 用酷狗是否取全（取满上限
        # 或自然翻完/空页提前停，见 _fetch_kugou_all_pages 的 complete 信号）。
        kugou_complete = False
        if isinstance(kugou_payload, dict):
            kd = kugou_payload.get("data") or {}
            if isinstance(kd, dict):
                kugou_complete = bool(kd.get("complete"))
        merged_total = _read_int(_search_data_root(envelope).get("total"), 0)
        _set_meta_cache(cache_key, envelope, total=merged_total, complete=kugou_complete)
        envelope = _apply_meta_page(copy.deepcopy(envelope), page, size)
        logger.warning(
            "[SEARCH_%s] cache miss keyword=%r total=%d page=%d size=%s returned=%d",
            tag.upper(), keyword, _read_int(_search_data_root(envelope).get("total"), 0),
            page, size, len(ensure_search_list(envelope)),
        )
        return JSONResponse(content=envelope)


    # 并发闸：同 (tag, scope, keyword, page, size) 只发一次上游，其余复用同一 Future。
    # tag 必须参与 key：track/album/artist/playlist 共用同一个 _SEARCH_INFLIGHT，
    # 缺 tag 会让不同搜索类型并发时互相复用 Future，串回错误类型的结果（1.0.9）。
    gate_key = (tag, scope, keyword, page, size)
    _gate_fut = _SEARCH_INFLIGHT.get(gate_key)
    if _gate_fut is not None:
        try:
            return await _gate_fut
        except asyncio.CancelledError:
            raise
        except Exception:
            _SEARCH_INFLIGHT.pop(gate_key, None)
    _gate_fut = asyncio.get_event_loop().create_future()
    _SEARCH_INFLIGHT[gate_key] = _gate_fut
    try:
        response = await _fetch_and_merge()
    except asyncio.CancelledError:
        _SEARCH_INFLIGHT.pop(gate_key, None)
        _gate_fut.cancel()
        raise
    except Exception:
        _SEARCH_INFLIGHT.pop(gate_key, None)
        _gate_fut.cancel()
        raise
    _SEARCH_INFLIGHT.pop(gate_key, None)
    if not _gate_fut.done():
        _gate_fut.set_result(response)
    return response

def extract_guid(request: Request, path_guid: str | None = None) -> str:
    if path_guid:
        return path_guid
    return (
        request.query_params.get("guid")
        or request.query_params.get("trackGUID")
        or request.query_params.get("trackGuid")
        or request.query_params.get("coverId")
        or request.query_params.get("id")
        or request.query_params.get("trackId")
        or ""
    )


async def extract_guid_from_body(request: Request) -> str:
    guid = extract_guid(request)
    if guid:
        return guid
    try:
        body = await request.json()
    except Exception:
        return ""
    if isinstance(body, dict):
        return str(
            body.get("guid")
            or body.get("trackGUID")
            or body.get("trackGuid")
            or body.get("id")
            or body.get("trackId")
            or ""
        )
    return ""


def empty_ok() -> JSONResponse:
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {}})


_EMPTY_PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c62f8cfc0f01f00050001009a444a970000000049454e44ae426082"
)


def _static_cover_placeholder_response() -> Response:
    return Response(
        content=_EMPTY_PNG,
        status_code=200,
        media_type="image/png",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


# 兜底封面：酷狗官方无封面图，所有解析不到的封面统一走这张。
# 通过 /music/api/v1/static/cover 同源输出，避免 COEP 跨域拦截。
_STATIC_COVER_FALLBACK_URL = "https://singerimg.kugou.com/uploadpic/softhead/none.jpg"
_COVER_FALLBACK_CACHE: dict[str, tuple[bytes, str]] = {}

# P1: 共享连接池。原来每个封面请求都新建 AsyncClient —— DNS + TCP + TLS
# 握手每次重做，这是日志里耗时从 p50 0.5s 拉到 max 16.8s 的主因之一。
# 复用后 keepalive 连接在池里挂着，同域后续请求直接命中热连接。
# asyncio.Lock 防止并发首次创建出多个 client 实例（泄漏连接池）。
_COVER_HTTP_TIMEOUT = httpx.Timeout(
    connect=3.0,    # 原来 10s 共用。连不上就等满 10 秒才退兜底，白等
    read=8.0,       # 图最大 500KB，慢网络仍给足
    write=5.0,
    pool=3.0,
)
_COVER_HTTP_LIMITS = httpx.Limits(
    max_connections=50,
    max_keepalive_connections=20,
    keepalive_expiry=30.0,
)
_COVER_HTTP: httpx.AsyncClient | None = None
_COVER_HTTP_LOCK = asyncio.Lock()

# 磁盘缓存：酷狗图片 URL 对同一歌曲恒定不变（stdmusic/160/...），同一张图
# 被反复下载十几次，批量刷列表时 10+ 并发同刷又把连接池顶爆 -> 超时 ->
# fallback 默认图。缓存后首次回源，后续全走本地。
# ============================================================
# 本地曲目缺封面：代理主动上传换官方 coverId，并主动 POST 回写。
#
# 触发条件（严格）：GET /track/metadata 上游返回 data.track.coverId 为空 且
# guid 是本地曲目（无 online:/artist:/album: 前缀）。其余场景（线上曲目、
# 歌单、歌手/专辑实体、已有封面）一律不触碰。
#
# 关键约束：所有内部 POST 必须走 get_upstream_client() 直连上游 unix socket。
# 代理自身有 GET 闸门（0ce5f94），非 GET 会被透传回上游；若内部 POST 走
# self.app.state.upstream_client 之外的自路径则形成自回环。
# ============================================================
import json as _json

_COVER_UPLOAD_LOCK = threading.Lock()
# guid -> 官方 coverId 磁盘映射（懒加载）。
_COVER_ID_CACHE: dict[str, str] = {}
_COVER_ID_CACHE_LOADED = False
# guid -> 开始时间，避免同一首歌并发重复上传（封面批量刷新时并发请求多）。
_COVER_UPLOAD_INFLIGHT: dict[str, float] = {}
_INFLIGHT_STALE_SEC = 600.0
# 失败冷却：上传/回写失败后不再重试，避免坏请求反复打上游。
_COVER_UPLOAD_FAILED: dict[str, float] = {}
_FAILED_COOLDOWN_SEC = 1800.0


async def _trigger_local_cover_upload(
    request: Request,
    app_state,
    guid: str,
    image_bytes: bytes = None,
    fetch: Callable[[], Awaitable[bytes]] = None,
) -> None:
    """本地曲目缺封面时的完整链路：预检 -> 上传换官方 coverId -> POST 回写 -> 缓存。

    严格边界：仅本地曲目 + 上游 track.coverId 为空才上传。线上曲目/歌单/
    歌手专辑实体不进入此函数；已有封面时不产生任何上游写入。
    全程静默失败，不影响当前封面响应。

    image_bytes 为空时可传 fetch(url) 供本函数抓取（例如按 cover_upload_size
    回源酷狗大图）。缓存命中/冷却/配置关闭的检查都在抓取之前，
    保证不会为了拿一张用不上的图而浪费一次网络。

    内部请求必须带音乐端鉴权头（copy_incoming_headers）：上游 socket 的
    track/metadata 无鉴权会回 401。
    """
    global _COVER_UPLOAD_FAILED
    if not guid:
        return
    if not CONF.get("cover_upload_enabled", True):
        return
    now = time.monotonic()
    try:
        if cover_id_from_cache(guid):
            return
        with _COVER_UPLOAD_LOCK:
            if guid in _COVER_UPLOAD_FAILED and now - _COVER_UPLOAD_FAILED[guid] < _FAILED_COOLDOWN_SEC:
                return
            if guid in _COVER_UPLOAD_INFLIGHT:
                return
            _COVER_UPLOAD_INFLIGHT[guid] = now
            # 清理过期条目，避免 dict 无限增长。
            _COVER_UPLOAD_FAILED = {k: t for k, t in _COVER_UPLOAD_FAILED.items() if now - t < _FAILED_COOLDOWN_SEC}
            for g in [k for k, t in _COVER_UPLOAD_INFLIGHT.items() if now - t > _INFLIGHT_STALE_SEC]:
                _COVER_UPLOAD_INFLIGHT.pop(g, None)
        headers = copy_incoming_headers(request)
        # 预检：上游 track.coverId 已存在则直接退出，不给已有封面的歌重复上传。
        client = get_upstream_client(app_state)
        req = client.build_request(
            "GET",
            f"/music/api/v1/track/metadata?guid={quote(guid, safe='')}",
            headers=headers,
            timeout=10.0,
        )
        resp = await client.send(req)
        if resp.status_code != 200:
            logger.warning("[COVERUPLOAD] precheck http=%d guid=%s -> skip", resp.status_code, guid)
            return
        upstream_data = resp.json()
        _data = upstream_data.get("data") if isinstance(upstream_data, dict) else None
        _track = _data.get("track") if isinstance(_data, dict) else None
        if not isinstance(_track, dict):
            _track = {}
        if str(_track.get("coverId") or "").strip():
            return  # 已有封面，不动
        # 强制用酷狗专辑名覆盖 upstream track.album：官方 /track/metadata
        # 支持 album 字段更新，但 upstream 对冷门歌曲经常刮不到，
        # 直接提交 null 官方会忽略。用 title+artist+duration 匹配酷狗候选
        # （与歌词回落同一套评分逻辑），命中后取其 album 字段覆盖。
        # 酷狗匹配失败降级用 upstream 原值，不阻断上传。
        inner_data = _data if isinstance(_data, dict) else {}
        try:
            # _track 在 _data.track 不是 dict 时会被重绑为 {}，对 {} 赋值不会反映到
            # inner_data 里。所以取专辑名时读 _track，写回时直接写 inner_data["track"]。
            _t = str(_track.get("title") or "").strip()
            _a = str(_track.get("artist") or "").strip()
            if isinstance(_track.get("artist"), dict):
                _a = _a or str(_track["artist"].get("name") or "").strip()
            _d = 0.0
            for _dk in ("duration", "durationMs", "duration_ms"):
                if _track.get(_dk):
                    try:
                        _d = float(_track[_dk])
                        if _d > 1000:  # ms 转 s
                            _d /= 1000.0
                        break
                    except (TypeError, ValueError):
                        pass
            _up_album = str(_track.get("album") or "").strip()
            _kugou_album = await fetch_kugou_album_for_local_track(_t, _a, _d)
            if _kugou_album:
                logger.warning(
                    "[COVERUPLOAD] album-override guid=%s upstream=%r kugou=%r title=%r artist=%r",
                    guid, _up_album, _kugou_album, _t, _a
                )
                if not isinstance(inner_data.get("track"), dict):
                    inner_data["track"] = dict(_track)
                inner_data["track"]["album"] = _kugou_album
        except Exception as _e:
            logger.warning(
                "[COVERUPLOAD] album-override err guid=%s err=%s:%s",
                guid, type(_e).__name__, _e
            )
        # 未直接给出图字节时，用调用方提供的 fetch 回源（例如按 cover_upload_size
        # 拉酷狗大图）。抓取失败不阻断：降级为空字节，upload 内部会直接返回空。
        if image_bytes is None and fetch is not None:
            try:
                image_bytes = await fetch() or b""
            except Exception as e:
                logger.warning("[COVERUPLOAD] fetch-err guid=%s err=%s:%s",
                               guid, type(e).__name__, e)
                image_bytes = b""
        cid = await upload_cover_to_official(app_state, image_bytes, headers)
        if not cid:
            _COVER_UPLOAD_FAILED[guid] = time.monotonic()
            return
        # 换到官方 coverId 就先落缓存：即使回写失败，用户下次请求也能看到封面，
        # 不能因为回写没成就把已取得的 coverId 丢掉。
        remember_cover_id(guid, cid)
        if await post_official_cover_id(app_state, guid, cid, inner_data, headers):
            _COVER_UPLOAD_FAILED.pop(guid, None)
        else:
            # 回写失败设上传冷却：coverId 已缓存，下次请求缓存命中会早退，
            # 不会重复上传；冷却过后仍可重试回写。
            _COVER_UPLOAD_FAILED[guid] = time.monotonic()
    except Exception as e:
        logger.warning("[COVERUPLOAD] err guid=%s err=%s:%s", guid, type(e).__name__, e)
        _COVER_UPLOAD_FAILED[guid] = time.monotonic()
    finally:
        _COVER_UPLOAD_INFLIGHT.pop(guid, None)


def _cover_id_cache_path() -> str:
    return CONF.get("cover_id_cache_file") or os.path.join(CONF["cache_dir"], "cover_ids.json")


def _load_cover_id_cache() -> dict:
    global _COVER_ID_CACHE_LOADED
    if _COVER_ID_CACHE_LOADED:
        return _COVER_ID_CACHE
    _COVER_ID_CACHE_LOADED = True
    try:
        with open(_cover_id_cache_path(), "r", encoding="utf-8") as f:
            data = _json.load(f)
        if isinstance(data, dict):
            _COVER_ID_CACHE.clear()
            for k, v in data.items():
                if isinstance(k, str) and isinstance(v, str) and v:
                    _COVER_ID_CACHE[k] = v
    except (OSError, ValueError):
        pass
    except Exception as e:
        logger.warning("[COVERUPLOAD] cache-load err=%s", e)
    return _COVER_ID_CACHE


def remember_cover_id(guid: str, cover_id: str) -> None:
    """记本地 guid -> 官方 coverId 映射并落盘（tmp + os.replace 原子替换）。"""
    if not guid or not cover_id:
        return
    _COVER_ID_CACHE[guid] = cover_id
    path = _cover_id_cache_path()
    tmp = path + ".tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            _json.dump(_COVER_ID_CACHE, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError as e:
        logger.warning("[COVERUPLOAD] cache-write-err err=%s", e)
        try:
            os.unlink(tmp)
        except OSError:
            pass
    except Exception as e:
        logger.warning("[COVERUPLOAD] cache-write-err err=%s", e)


def cover_id_from_cache(guid: str) -> str:
    """取已换到的官方 coverId；无记录返回空串（空串表示未命中，调用方保留 guid 兜底）。"""
    if not guid:
        return ""
    return _load_cover_id_cache().get(guid, "")


async def upload_cover_to_official(app_state, image_bytes: bytes, headers: dict) -> str:
    """POST /music/api/v1/static/cover/track (multipart/form-data, name=file) 换官方 coverId。

    headers 必须带音乐端鉴权（cookie / authorization / x-trim-music-temp-token），
    否则飞牛回 401。
    """
    if not image_bytes or len(image_bytes) > int(CONF.get("cover_upload_max_bytes") or 4 * 1024 * 1024):
        return ""
    if image_bytes.startswith(b"\x89PNG"):
        ext = "png"
    elif image_bytes[:3] == b"\xff\xd8\xff":
        ext = "jpg"
    elif image_bytes[:6] in (b"GIF87a", b"GIF89a"):
        ext = "gif"
    elif image_bytes[:4] == b"RIFF":
        ext = "webp"
    else:
        ext = "jpg"
    mime = {"jpg": "image/jpeg", "png": "image/png", "gif": "image/gif",
            "webp": "image/webp"}[ext]
    # 直接用 bytes 当 multipart 内容，不落临时文件、不持文件句柄。
    # 注意：build_request() 只记录 content，真正读取发生在 send()；
    # 若用 with open() 包住 build_request，退出 with 时会先关文件再读，报
    # "seek of closed file"。字节内容无此问题。
    try:
        client = get_upstream_client(app_state)
        req = client.build_request(
            "POST",
            "/music/api/v1/static/cover/track",
            files={"file": (f"cover.{ext}", image_bytes, mime)},
            headers=headers,
            timeout=float(CONF.get("cover_upload_timeout") or 15),
        )
        resp = await client.send(req)
        if resp.status_code != 200:
            logger.warning("[COVERUPLOAD] http=%d body=%s", resp.status_code, resp.text[:200])
            return ""
        data = resp.json()
        d = data.get("data") or {}
        cid = str(d.get("coverId") or "").strip()
        if not cid and isinstance(d, dict):
            cid = str(d.get("guid") or "").strip()
        logger.warning("[COVERUPLOAD] code=%s coverId=%s bytes=%d", data.get("code"), cid or "(empty)", len(image_bytes))
        return cid if data.get("code") == 0 else ""
    except Exception as e:
        logger.warning("[COVERUPLOAD] err=%s:%s", type(e).__name__, e)
        return ""


async def post_official_cover_id(app_state, guid: str, cover_id: str, data: dict, headers: dict) -> bool:
    """POST /music/api/v1/track/metadata 回写官方 coverId，用户无感。

    官方接口要求**所有字段必带**，无值时按类型留占位：
      数组 -> []，其他（含字符串） -> null。
    只有 title 完全为空才放弃回写（metadata 不全时官方无意义）。
    历史上只提交有值字段的写法会触发 code=100001。
    """
    track = data.get("track") if isinstance(data, dict) else None
    track = track if isinstance(track, dict) else {}

    def _scalar(key: str):
        v = track.get(key)
        return data.get(key) if v is None else v

    def _str_or_null(key: str):
        v = _scalar(key)
        # upstream 的 album 是 {guid, name, ...} 对象而非字符串；酷狗匹配失败
        # 时会保留这个 dict，直接 str() 会变成 Python repr 大杂烩，官方也会
        # 拒绝。这里把 dict 的 name 字段提出来当专辑名。
        if isinstance(v, dict):
            v = v.get("name") or v.get("title") or v.get("album")
        if v is None:
            return None
        s = str(v).strip()
        return s if s else None

    def _guid_list(key: str) -> list[str] | None:
        """从 upstream 的 {artists, genres} 对象数组提取 guid 列表。

        upstream 回参里歌手/风格不是扁平 GUID 数组，而是对象数组：
          track.artists = [{guid, name, ...}, ...]
          track.genres  = [{guid, name, ...}, ...]
        官方 POST /track/metadata 要求 artistGUIDs/genreGUIDs 为字符串数组，
        故在此转换。取不到时返回 None（不 fallback 到 []——空数组会被官方
        当作"清空歌手"，历史 bug 根因）。调用方收到 None 时不写该字段，
        让官方保留原值。
        """
        v = _scalar(key)
        if not isinstance(v, list) or not v:
            return None
        guids: list[str] = []
        for item in v:
            if isinstance(item, dict):
                g = str(item.get("guid") or "").strip()
                if g:
                    guids.append(g)
            elif isinstance(item, str):
                g = item.strip()
                if g:
                    guids.append(g)
        return guids if guids else None

    title = _str_or_null("title")
    if not title:
        logger.warning("[COVERWRITE] skip-no-title guid=%s (metadata incomplete)", guid)
        return False

    # 从 upstream 对象数组提取 GUID 列表（artists/genres）。None 表示取不到，
    # 调用方不写该字段，让官方保留原值，避免历史 bug：fallback [] 会清空歌手。
    _artist_guids = _guid_list("artists") or _guid_list("artistGUIDs")
    _genre_guids = _guid_list("genres") or _guid_list("genreGUIDs")

    payload: dict[str, Any] = {
        "guid": guid,
        "coverId": cover_id,
        # coverGUID 是去掉 track_/album_ 前缀的原始 32 位 hash。
        # 官方接口要求两字段分开提交，不是同一个值。
        "coverGUID": cover_id.split("_", 1)[1] if "_" in cover_id else cover_id,
        "title": title,
        "album": _str_or_null("album"),
        # 年/discNo/trackNo 在 upstream track 顶层就是数字，_scalar 直接取值。
        "year": _scalar("year"),
        "discNo": _scalar("discNo"),
        "trackNo": _scalar("trackNo"),
    }
    # 仅在拿到非空列表时写入；None 时跳过，让官方保留原歌手/风格。
    if _artist_guids is not None:
        payload["artistGUIDs"] = _artist_guids
    if _genre_guids is not None:
        payload["genreGUIDs"] = _genre_guids
    logger.warning(
        "[COVERWRITE] payload guid=%s artistGUIDs=%r genreGUIDs=%r year=%r discNo=%r trackNo=%r",
        guid, _artist_guids, _genre_guids,
        payload.get("year"), payload.get("discNo"), payload.get("trackNo"),
    )
    try:
        client = get_upstream_client(app_state)
        req = client.build_request(
            "POST",
            "/music/api/v1/track/metadata",
            json=payload,
            headers={**headers, "Content-Type": "application/json"},
            timeout=20.0,
        )
        resp = await client.send(req)
        if resp.status_code != 200:
            logger.warning("[COVERWRITE] http=%d body=%s guid=%s", resp.status_code, resp.text[:200], guid)
            return False
        r = resp.json()
        ok = r.get("code") == 0
        logger.warning("[COVERWRITE] %s code=%s guid=%s coverId=%s", "OK" if ok else "FAIL", r.get("code"), guid, cover_id)
        return ok
    except Exception as e:
        logger.warning("[COVERWRITE] err=%s:%s", type(e).__name__, e)
        return False


_COVER_DISK_TTL = 24 * 3600
_COVER_DISK_MAX_FILES = 500
# 防驱逐：淘汰时优先删小于该字节的缓存，保护大图不被小缩略图挤掉。
# 实测同一首歌不同尺寸请求并存（120/160/400/800px），缓存内容 2.3KB~738KB，
# 纯 LRU 会让 2KB 缩略图把 800px 大图挤掉，下次回源成本远高于重取缩略图。
_COVER_DISK_PROTECT_BYTES = _env_int("FNMUSIC_COVER_PROTECT_BYTES", 20 * 1024)


def _cover_disk_dir() -> str:
    return CONF["cache_dir"]


def _cover_disk_file(url: str) -> str:
    return os.path.join(
        _cover_disk_dir(),
        hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + ".cover",
    )


def _cover_disk_get(url: str) -> Response | None:
    """读磁盘缓存；不存在/过期/读失败均返回 None。"""
    path = _cover_disk_file(url)
    try:
        st = os.stat(path)
        if time.time() - st.st_mtime > _COVER_DISK_TTL:
            return None
        with open(path, "rb") as f:
            body = f.read()
        if not body:
            return None
    except (FileNotFoundError, OSError):
        return None
    except Exception as e:
        logger.warning("[COVERCACHE] read-fail path=%s err=%s", path, e)
        return None
    return Response(
        content=body,
        status_code=200,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "public, max-age=86400",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


def _cover_disk_put(url: str, body: bytes) -> None:
    """写磁盘缓存。tmp + os.replace 原子替换，防并发写半截文件。"""
    path = _cover_disk_file(url)
    tmp = path + ".tmp"
    try:
        os.makedirs(_cover_disk_dir(), exist_ok=True)
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, path)
    except Exception as e:
        logger.warning("[COVERCACHE] write-fail path=%s err=%s", path, e)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _cover_disk_cleanup() -> None:
    """超限时按 mtime 清旧，避免缓存无限增长。

    防驱逐：候选集中先删小于 _COVER_DISK_PROTECT_BYTES 的，全删光后才会动大图。
    同一首歌 120/160/400/800px 多尺寸请求并存，内容跨度 2KB~738KB；纯 LRU
    会让 2KB 缩略图把 800px 大图挤掉，下次回源成本远高于重取缩略图。
    注意不同尺寸的 URL 在 CDN 上是不同分辨率文件，不能共用字节（缓存 240 回给
    700 的请求会分辨率错乱），所以只能做淘汰策略优化，不能合并缓存。
    """
    try:
        entries = []
        for n in os.listdir(_cover_disk_dir()):
            if not n.endswith(".cover"):
                continue
            p = os.path.join(_cover_disk_dir(), n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            entries.append((st.st_mtime, st.st_size, p))
        if len(entries) <= _COVER_DISK_MAX_FILES:
            return
        to_remove = len(entries) - _COVER_DISK_MAX_FILES
        # 小图按时间旧优先；大图同样按时间旧，但排在后面。
        small = [e for e in entries if e[1] < _COVER_DISK_PROTECT_BYTES]
        large = [e for e in entries if e[1] >= _COVER_DISK_PROTECT_BYTES]
        small.sort(key=lambda e: e[0])
        large.sort(key=lambda e: e[0])
        removed = 0
        for _mt, _sz, p in small + large:
            if removed >= to_remove:
                break
            try:
                os.unlink(p)
                removed += 1
            except OSError:
                pass
    except Exception as e:
        logger.warning("[COVERCACHE] cleanup-fail err=%s", e)


async def _cover_http() -> httpx.AsyncClient:
    """进程内共享的封面下载 client；关闭/异常后按请求重建。"""
    global _COVER_HTTP
    if _COVER_HTTP is not None and not _COVER_HTTP.is_closed:
        return _COVER_HTTP
    async with _COVER_HTTP_LOCK:
        if _COVER_HTTP is None or _COVER_HTTP.is_closed:
            _COVER_HTTP = httpx.AsyncClient(
                timeout=_COVER_HTTP_TIMEOUT,
                limits=_COVER_HTTP_LIMITS,
                follow_redirects=True,
                headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.kugou.com/"},
            )
    return _COVER_HTTP


# 同一 URL 的并发兜底请求只让第一个真回源，其余等它 —— singleflight。
# 冷启动时 N 个封面同时失败，会同时触发 N 个兜底回源，而缓存要等第一个
# 回源成功后才写入；日志实锤 7 个并发各自回源、全超时、全退 1x1。
_COVER_FALLBACK_LOCK = asyncio.Lock()


async def _fetch_cover_fallback_response() -> Response:
    """兜底封面响应：优先内存缓存，回源一次后常驻；拉取失败退回 1x1 透明 PNG。

    进程生命周期内只回源一次，避免每个 guid 的兜底请求都打一次网络。
    并发请求共用同一次回源结果，避免冷启动时重复打同一个 URL。
    """
    hit = _COVER_FALLBACK_CACHE.get("resp")
    if hit is not None:
        body, ct = hit
        logger.warning("[COVERFALLBACK] cache-hit bytes=%d ct=%s", len(body), ct)
        return Response(
            content=body,
            status_code=200,
            media_type=ct,
            headers={
                "Cache-Control": "public, max-age=86400",
                "Cross-Origin-Resource-Policy": "same-origin",
            },
        )
    async with _COVER_FALLBACK_LOCK:
        # 抢到锁后再查一次：可能前一个持有者刚写入缓存
        hit = _COVER_FALLBACK_CACHE.get("resp")
        if hit is not None:
            body, ct = hit
            logger.warning("[COVERFALLBACK] cache-hit-after-wait bytes=%d ct=%s", len(body), ct)
            return Response(
                content=body,
                status_code=200,
                media_type=ct,
                headers={
                    "Cache-Control": "public, max-age=86400",
                    "Cross-Origin-Resource-Policy": "same-origin",
                },
            )
        resp = await _fetch_cover_image_response(_STATIC_COVER_FALLBACK_URL)
        if resp is not None:
            _COVER_FALLBACK_CACHE["resp"] = (resp.body, resp.media_type or "image/jpeg")
            logger.warning("[COVERFALLBACK] origin-ok bytes=%d ct=%s url=%s",
                           len(resp.body), resp.media_type, _STATIC_COVER_FALLBACK_URL)
            return resp
        # 兜底图本身也拉不下来，退回 1x1 透明 PNG —— 用户看到的 1x1 就是这一路
        logger.warning("[COVERFALLBACK] origin-FAILED -> 1x1 PLACEHOLDER url=%s", _STATIC_COVER_FALLBACK_URL)
        return _static_cover_placeholder_response()


def build_lyric_list_payload(guid: str, lyric_text: str) -> dict:
    """对齐飞牛 $n.lyric.list → xr(list, preferred)。

    每条需有非空 content；source=2 表示 EXTERNAL_LRC（非内嵌，不强制 offset）。
    """
    text = (lyric_text or "").strip()
    if not text:
        return {"code": 0, "msg": "ok", "data": {"list": [], "preferred": ""}}
    lyric_guid = f"{guid}:lyric"
    now = int(time.time())
    item = {
        "guid": lyric_guid,
        "content": text,
        "source": 2,
        "isLRC": True,
        "offset": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {"list": [item], "preferred": lyric_guid},
    }


def stub_online_info(guid: str) -> dict:
    song_id = song_id_from_online_guid(guid)
    return {
        "id": song_id,
        "source": source_from_online_guid(guid),
        "title": "",
        "artist": "",
        "album": "",
        "duration_s": 0,
        "ext": "mp3",
        "file_size": 0,
        "cover_url": "",
        "lyric": "",
    }


def build_metadata_payload(guid: str, data: dict | None) -> dict:
    """飞牛 resolveTrackPlayback._h() 会无防护读取 data.track.genres.join / album / artists。

    缺 genres 或 album 不是对象时直接抛错，播放器跳过且不会请求 stream。
    """
    info = dict(data or {})
    info.setdefault("id", song_id_from_online_guid(guid))
    info.setdefault("source", source_from_online_guid(guid))
    cover_url = str(info.get("cover_url") or info.get("coverUrl") or "").strip()
    vo = build_online_track(info)
    album_obj = vo["album"] if isinstance(vo.get("album"), dict) else {
        "name": str(vo.get("album") or ""),
        "guid": f"{guid}:album",
        "artists": vo.get("artists") or [],
        "coverId": guid,
    }
    track = {
        "guid": guid,
        "id": guid,
        "title": vo.get("title") or "",
        "artists": vo.get("artists") or [],
        "album": album_obj,
        "genres": list(vo.get("genres") or []),
        "duration": int(vo.get("duration") or 0),
        "coverId": guid,
        "coverUrl": cover_url,
        "format": vo.get("format") or "mp3",
        "hasLyric": True,
        "isFavorite": False,
        "isCue": False,
        "accessStatus": 0,
        "audioSpec": vo["audioSpec"],
    }
    return {
        "code": 0,
        "msg": "ok",
        "data": {
            **vo,
            "guid": guid,
            "id": guid,
            "album": album_obj,
            "audioSpec": vo["audioSpec"],
            "track": track,
        },
    }


def _conf_log_value(key: str, value: Any) -> Any:
    lowered = key.lower()
    if any(part in lowered for part in _REDACT_KEY_PARTS):
        return "***" if value else ""
    return value


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    logger.info("=== fnmusic-pro configuration ===")
    for k, v in CONF.items():
        logger.info("  %s = %s", k, _conf_log_value(k, v))
    logger.info("==================================")

    created_upstream = False

    # 1.0.0 起：这里不再做"升级后第一次启动把 .env 从安装目录搬到配置目录"。
    # 已删除 —— 本分支以 2.1.0 为基线，.env 一开始就在配置目录，无迁移义务。

    if getattr(fastapi_app.state, "upstream_client", None) is None:
        fastapi_app.state.upstream_client = httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"]),
            base_url="http://unix",
            timeout=30.0,
        )
        created_upstream = True

    try:
        yield
    finally:
        if created_upstream and getattr(fastapi_app.state, "upstream_client", None):
            await fastapi_app.state.upstream_client.aclose()
            fastapi_app.state.upstream_client = None

app = FastAPI(title="fnmusic-pro", lifespan=lifespan)


def _probe_target(url: str) -> str:
    """日志/响应里只暴露 host:port，不带 path、query、userinfo。"""
    try:
        u = urlsplit(url)
        port = u.port or (443 if u.scheme.lower() == "https" else 80)
        host = u.hostname or ""
    except ValueError:
        return ""
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}"


async def _quiet_httpx_log(make_coro, *args, **kwargs):
    """临时压掉 httpx 的 INFO 访问日志，只给这次探测请求。

    app.py 的 logging.basicConfig 把根日志级别设成 INFO，httpx 会把请求行
    （完整 URL，含 query/userinfo）打印出来 —— 与「探测日志只记 host:port」
    的要求冲突。这里按 logger 对象（而不是全局级别）临时抬门槛，finally 还原。
    传工厂而不是现成协程：什么都不发时不会留下「never awaited」协程。
    """
    hx = logging.getLogger("httpx")
    prev = hx.level
    hx.setLevel(logging.WARNING)
    try:
        return await make_coro(*args, **kwargs)
    finally:
        hx.setLevel(prev)


async def probe_kugou_url(url: str, timeout: float = 3.0) -> tuple[dict, httpx.AsyncClient | None]:
    """探测某个地址是不是 KuGouMusicApi（任务 3）。

    返回 (结果, 用于探测的客户端)。客户端非 None 时调用方负责 aclose()：
    单测借此把请求接到 mock transport 上，不依赖真机。

    判据与 healthz 一致：`<url>/login/qr/key` 返回 200 且是含 code/data 的
    JSON 对象 → ok；有响应但 404 / 非 JSON / 结构不符 → not_kugou（带状态码）；
    其余 4xx/5xx → not_kugou；连不上（超时/拒绝/DNS）→ unreachable；
    地址为空 → unconfigured。日志只记 host:port 与状态码，不记 query 与响应体。
    """
    raw = str(url or "").strip()
    if not raw:
        return {"state": "unconfigured", "detail": "未配置地址", "target": ""}, None
    target = _probe_target(raw)
    clean = _sanitize_kugou_url(raw)
    if not clean or not target:
        return {"state": "not_kugou", "detail": "地址不是合法的 http/https URL", "target": target}, None

    client = httpx.AsyncClient(timeout=timeout)

    async def _fetch() -> httpx.Response:
        return await client.get(clean.rstrip("/") + "/login/qr/key")

    try:
        r = await _quiet_httpx_log(_fetch)
    except Exception as e:
        logger.info("[PROBE] target=%s state=unreachable 连接失败（%s）", target, type(e).__name__)
        return {"state": "unreachable", "detail": f"连接失败（{type(e).__name__}）", "target": target}, client

    code = r.status_code
    ct = (r.headers.get("content-type") or "").lower()
    if code == 200:
        looks_json = "json" in ct
        try:
            body = r.json()
        except Exception:
            body = None
            looks_json = False
        ok = looks_json and isinstance(body, dict) and ("code" in body or "data" in body)
        if ok:
            logger.info("[PROBE] target=%s state=ok status=%s", target, code)
            return {"state": "ok", "detail": "HTTP 200", "target": target}, client
        logger.info("[PROBE] target=%s state=not_kugou status=%s（响应不是 KuGouMusicApi 的 JSON）", target, code)
        return {"state": "not_kugou", "detail": "HTTP 200，但响应不是 KuGouMusicApi 的 JSON", "target": target}, client
    if code == 404:
        logger.info("[PROBE] target=%s state=not_kugou status=%s（没有 /login/qr/key 接口）", target, code)
        return {"state": "not_kugou", "detail": "HTTP 404（没有 /login/qr/key 接口）", "target": target}, client
    logger.info("[PROBE] target=%s state=not_kugou status=%s", target, code)
    return {"state": "not_kugou", "detail": f"HTTP {code}", "target": target}, client


@app.get("/_ext/probe")
async def ext_probe(request: Request, url: str | None = None):
    """地址探测（任务 3）：不填 url 就用当前生效的 CONF["kugou_url"]。

    日志由 probe_kugou_url 负责，只记 host:port 与状态码。
    """
    target_url = CONF.get("kugou_url", "") if url is None else url
    result, client = await probe_kugou_url(target_url)
    if client is not None:
        try:
            await client.aclose()
        except Exception:
            pass
    return JSONResponse(result)


@app.get("/_ext/healthz")
async def ext_healthz(request: Request):
    upstream_client = get_upstream_client(request.app)

    upstream_status = "fail"
    kugou_status = "fail"

    try:
        r = await upstream_client.get("/music/api/v1/search/track?keyword=healthz_probe", timeout=2.0)
        if r.status_code < 500:
            upstream_status = "ok"
    except Exception as e:
        logger.debug("Upstream health check failed: %s", e)

    # 优先级：disabled → unconfigured → 探测。音源关闭时不发任何探测请求。
    if not CONF.get("kugou_enabled", True):
        kugou_status = "disabled"
    elif not str(CONF.get("kugou_url", "") or "").strip():
        kugou_status = "unconfigured"
    else:
        probe, client = await probe_kugou_url(CONF.get("kugou_url", ""))
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass
        kugou_status = probe["state"]
        if kugou_status == "unreachable":
            # 展示沿用旧值口径（探测失败 = fail）；IPv6 字面量地址的探测口径另见 probe_kugou_url
            kugou_status = "fail"
    source_ok = kugou_status == "ok"

    return {
        "ok": upstream_status == "ok" and source_ok,
        "upstream": upstream_status,
        "kugou": kugou_status,
        # 应用名只用于"自己人认自己"：cmd/main 判活时会拿它确认 socket 上
        # 跑的是本应用而不是别的音源扩展（上游扩展的 healthz 也有 upstream/
        # kugou 两个键，光看那两个会认错人）。纯新增字段，前端不依赖它。
        "app": _APP_NAME,
    }


@app.get("/_ext/playlist_map")
async def ext_playlist_map(request: Request):
    """歌单映射自检：配置是否生效、当前用户命中哪条规则。

    只读诊断。**不返回 Authorization、不返回 token、不返回缓存哈希**；
    guid 只给前 8 位（它是用户标识，不是凭据，但没必要全给）。
    """
    path = playlist_map_path()
    try:
        exists = os.path.exists(path)
        raw_size = os.path.getsize(path) if exists else 0
    except OSError:
        exists, raw_size = False, 0
    cfg = load_playlist_map()

    def _brief(rule: dict) -> dict:
        return {"mode": rule.get("mode"), "ids": sorted(rule.get("ids") or [])}

    users = {k: _brief(v) for k, v in (cfg.get("users") or {}).items()}
    default = _brief(cfg.get("default") or {"mode": "all", "ids": frozenset()})

    user_guid, user_name = "", ""
    try:
        user_guid, user_name = await resolve_playlist_user(request, get_upstream_client(request.app))
    except Exception as e:
        logger.debug("playlist_map 自检：用户探测失败 %s", e)

    rule, hit = playlist_rule_for(user_guid, user_name)
    return {
        "active": bool(users),
        "file": path,
        "exists": exists,
        "bytes": raw_size,
        "users": users,
        "default": default,
        "current": {
            "user": user_name or None,
            "guid": (user_guid[:8] + "…") if user_guid else None,
            "matched": hit,
            "mode": rule.get("mode"),
        },
    }


@app.get("/app/fnmusic_kugou_pro/_ext/playlist_map")
async def ext_playlist_map_gateway(request: Request):
    # 网关前缀别名：与 healthz / settings 一样两条路由指同一个实现
    return await ext_playlist_map(request)


@app.get("/_ext/playlist_map/catalog")
async def ext_playlist_map_catalog(request: Request):
    """设置页用：列出飞牛用户、可选酷狗歌单与当前规则。

    users 只返回 guid 前 8 位；写入接口要求完整 guid 或唯一用户名，
    绝不把 guid_short 当作可回写的用户键。
    """
    if not CONF.get("kugou_enabled", True):
        return JSONResponse(
            {"status": "error", "code": "kugou_disabled",
             "message": "酷狗源已停用，请先在设置页启用 KuGou 音源"},
            status_code=409,
        )
    if not CONF.get("kugou_token"):
        return JSONResponse(
            {"status": "error", "code": "kugou_not_logged_in",
             "message": "酷狗未登录，请先在设置页扫码登录"},
            status_code=401,
        )
    try:
        probe = await kugou_source.probe_login_state()
    except Exception as e:  # noqa: BLE001
        logger.warning("[PLAYLIST_MAP] catalog 登录探活失败：%s", e)
        return JSONResponse(
            {"status": "error", "code": "kugou_login_unknown",
             "message": "无法确认酷狗登录状态，请稍后重试"},
            status_code=503,
        )
    state = str((probe or {}).get("state") or "unknown")
    if state == "invalid":
        return JSONResponse(
            {"status": "error", "code": "kugou_login_invalid",
             "message": "酷狗登录已失效，请重新扫码登录"},
            status_code=401,
        )
    if state != "valid":
        return JSONResponse(
            {"status": "error", "code": "kugou_login_unknown",
             "message": "无法确认酷狗登录状态，请检查 KuGouMusicApi 后重试"},
            status_code=503,
        )

    now = time.time()
    cache_key = hashlib.sha256(
        f"{CONF.get('kugou_token') or ''}\x1f{CONF.get('kugou_userid') or ''}".encode("utf-8")
    ).hexdigest()[:16]
    cached = _PM_CATALOG_CACHE.get("data")
    if (cached is not None and _PM_CATALOG_CACHE.get("key") == cache_key
            and now - float(_PM_CATALOG_CACHE.get("ts") or 0) < _PM_CATALOG_TTL):
        return JSONResponse({**cached, "cached": True})

    bundles = await fetch_kugou_user_playlist_bundles()
    cfg = load_playlist_map()

    users = []
    for row in _user_table_rows():
        guid = str(row.get("guid") or "").strip()
        if not guid:
            continue
        name = str(row.get("name") or "").strip()
        rule, _hit = playlist_rule_for(guid, name)
        users.append({
            "guid_short": guid[:8],
            "name": name,
            "rule": _pm_brief_rule(rule),
        })

    playlists = []
    for bundle in bundles:
        raw_guid = str(bundle.get("guid") or "")
        is_feed = is_kugou_feed_guid(raw_guid)
        pid = str(bundle.get("id") or "") if is_feed else kugou_playlist_id_from_guid(raw_guid)
        if not pid:
            logger.warning("[PLAYLIST_MAP] catalog 跳过无法解析 id 的歌单")
            continue
        try:
            track_count = int(bundle.get("trackCount") or bundle.get("count") or 0)
        except (TypeError, ValueError):
            track_count = 0
        playlists.append({
            "id": pid,
            "name": str(bundle.get("name") or ""),
            "track_count": max(0, track_count),
            "is_feed": bool(is_feed),
        })

    payload = {
        "status": "ok",
        "users": users,
        "playlists": playlists,
        "default": _pm_brief_rule(cfg.get("default") or {"mode": "all", "ids": frozenset()}),
    }
    _PM_CATALOG_CACHE.update({"ts": now, "data": payload, "key": cache_key})
    return JSONResponse({**payload, "cached": False})


@app.get("/_ext/playlist_map/stats")
async def ext_playlist_map_stats():
    """只读统计：filter_playlist_bundles 入口调用次数。"""
    return JSONResponse({
        "filter_playlist_bundles_calls": int(_PM_FILTER_CALLS),
        "calls": int(_PM_FILTER_CALLS),
    })


@app.post("/_ext/playlist_map")
async def ext_playlist_map_save(request: Request):
    """保存单个用户规则或 default 规则；无鉴权，与 POST /_ext/settings 同级别。"""
    if not _pm_same_origin(request):
        return JSONResponse(
            {"status": "error", "code": "cross_site_rejected",
             "message": "拒绝跨站来源的写入请求"},
            status_code=403,
        )
    try:
        payload = await _pm_parse_save_payload(request)
        _pm_apply_save_payload(payload)
    except _PMWriteError as e:
        return JSONResponse(
            {"status": "error", "code": e.code, "message": e.message},
            status_code=e.status_code,
        )
    return JSONResponse({"status": "ok", "message": "已生效（无需重启）"})


@app.get("/app/fnmusic_kugou_pro/_ext/playlist_map/catalog")
async def ext_playlist_map_catalog_gateway(request: Request):
    return await ext_playlist_map_catalog(request)


@app.get("/app/fnmusic_kugou_pro/_ext/playlist_map/stats")
async def ext_playlist_map_stats_gateway():
    return await ext_playlist_map_stats()


@app.post("/app/fnmusic_kugou_pro/_ext/playlist_map")
async def ext_playlist_map_save_gateway(request: Request):
    return await ext_playlist_map_save(request)


@app.get("/music/api/v1/search/track")
@app.get("/music/api/v1/search/track/{subpath:path}")
async def search_track(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    upstream_client = get_upstream_client(request.app)
    keyword = extract_keyword(request)

    page_str = request.query_params.get("page")
    try:
        page = int(page_str) if page_str else 1
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1

    size_str = request.query_params.get("size")
    try:
        size = int(size_str) if size_str else None
    except (TypeError, ValueError):
        size = None
    # 没传 size = 手机端：返回合并全量，不切片（size=None）。
    # 传了 size = PC 端：按客户端 size 切片（飞牛 PC 每页 50），由
    # merge_online_tracks 按 page/size 切合并全量列表。
    if size is not None and size < 1:
        size = 50

    if not keyword:
        return await forward_to_upstream(request, upstream_client)

    logger.warning("[SEARCH] keyword=%r page=%d size=%d kugou_enabled=%s token_len=%d userid=%s",
                   keyword, page, size, CONF.get("kugou_enabled"),
                   len(CONF.get("kugou_token") or ""), CONF.get("kugou_userid") or "(none)")

    # 1.0.8：防抖 + 世代号。首次搜索（page<=1）等待 debounce 窗口；期间
    # 来了新关键词就让旧请求 stale（不发上游、不覆盖新结果）。
    scope = _search_scope(request)
    gen = await _wait_search_debounce(scope, keyword, first_page=(page <= 1))
    if _search_stale(scope, gen):
        logger.warning("[SEARCH_DEBOUNCE_STALE] keyword=%r scope=%r gen=%d", keyword, scope, gen)
        return JSONResponse(content=_empty_search_envelope())

    now = _SEARCH_CLOCK()
    cached_entry = _SEARCH_CACHE.get(keyword)
    is_valid_cache = cached_entry is not None and (now - cached_entry.get("ts", 0) < _search_ttl(cached_entry))

    if not (is_valid_cache and cached_entry is not None):
        cached_entry: dict[str, Any] = {"ts": _SEARCH_CLOCK(), "official_total": None, "online": {}}
        _set_search_cache(keyword, cached_entry)
    entry = cached_entry
    entry.setdefault("online", {})

    async def _get_online_result(kugou_page: int, page_size: int) -> dict | None:
        # 缓存键必须带页大小：同一页号在不同 pagesize 下内容不同，
        # 只按页号存会在步长调整后串数据。
        key = (kugou_page, page_size)
        cache = entry.setdefault("online", {})
        cached = cache.get(key)
        if isinstance(cached, dict):
            return cached

        # in-flight 去重：同一 (page, size) 并发请求共享同一个 Future，
        # 避免第二个请求在第一个还没返回时重复 fetch。
        in_flight = entry.setdefault("_in_flight", {})
        fut = in_flight.get(key)
        if fut is not None:
            try:
                return await fut
            except (asyncio.CancelledError, Exception):
                return None

        fut = asyncio.get_event_loop().create_future()
        in_flight[key] = fut
        try:
            kugou_res = await asyncio.wait_for(
                fetch_kugou_search(keyword, page_size, page=kugou_page), timeout=min(float(CONF["search_timeout"]), 8.0)
            )
        except Exception as exc:
            logger.warning("kugou search failed keyword=%r page=%d: %s", keyword, kugou_page, exc)
            fut.set_result(None)
            in_flight.pop(key, None)
            return None
        if not isinstance(kugou_res, dict):
            fut.set_result(None)
            in_flight.pop(key, None)
            return None
        result = {
            **kugou_res,
            "items": [i for i in kugou_res.get("items", []) if isinstance(i, dict)],
            "pagesize": page_size,
        }
        cache[key] = result
        fut.set_result(result)
        in_flight.pop(key, None)
        return result

    async def _fetch_online_pages() -> dict | None:
        """歌曲搜索：余数末页法轮询酷狗，取满上限后交给上层按 page/size 切片。

        酷狗 /search 有结果条数上限（歌曲/歌单 480）且末页必须满足
        from + size <= 上限，否则返回 149 "Out Page Range"（HTTP 502）。
        步长固定 50，最后一页用剩余条数当 size 并把页号对齐到
        offset // step + 1，使 from + size 恰好等于上限，不越界。
        例：上限 480 -> (1,50)...(9,50) 后接 (16,30)，from=450, 450+30=480。

        不做跨页去重：酷狗 /search 的结果集本身可能含跨页重复条目，这里原样
        保留，让 total 对齐酷狗声明的上限值（480），前端页数与实际条目一致。

        终止判据按分页序列走完即止：序列里最后一页 from + size 恰好等于上限，
        取到即收工。不用「本页条数 < page_size」判末页（末页第 16 页恰好满
        30 条，按条数判会误判为继续翻），也不用「本轮新增」（不去重后恒为
        满页）。total 是上限值而非实际计数，不能拿来判断取满。
        """
        step = max(1, int(CONF.get("kugou_step") or 50))
        cap = int(CONF.get("kugou_search_limit") or 480)
        deadline = time.time() + 25.0
        items: list[dict] = []
        declared_total = 0
        cache = entry.setdefault("online", {})
        params = _kugou_page_params(cap, step)
        pages_fetched = 0
        expect_pages = len(params)

        for p, step_size, step_total in params:
            pages_fetched = p
            cached = cache.get((p, step_size))
            if not isinstance(cached, dict):
                cached = await _get_online_result(p, step_size)
                if not isinstance(cached, dict):
                    logger.warning("[SEARCH_KUGOU_PAGE_FAIL] keyword=%r kugou_page=%d size=%d", keyword, p, step_size)
                    break
            page_items = cached.get("items", [])
            if not isinstance(page_items, list):
                page_items = []
            # 原样保留本页条目，不跨页去重（见函数说明）。
            items.extend(item for item in page_items if isinstance(item, dict))
            added = len(page_items)
            declared = _read_int(cached.get("total"), 0)
            if declared > declared_total:
                declared_total = declared
            logger.warning(
                "[SEARCH_KUGOU_PAGE_FETCH] keyword=%r kugou_page=%d size=%d page_items=%d added=%d merged_items=%d cap=%d declared=%d",
                keyword, p, step_size, len(page_items), added, len(items), cap, declared,
            )
            if len(items) >= cap:
                break
            if len(items) >= 5000:
                break
            if time.time() >= deadline:
                break
            # 序列走到最后一页即止（末页 from + size == 上限，取到就收工）
            if pages_fetched >= expect_pages:
                break

        # 取满上限即 complete。total 保留酷狗声明值仅供日志与前端「结果上限」
        # 提示；实际返回条数由上层 merge_online_tracks 计算并写回 parent。
        result = {
            "items": items,
            "total": declared_total if declared_total > 0 else len(items),
            "page": pages_fetched,
            "pagesize": step,
            "pages": pages_fetched,
            "fetched_pages": pages_fetched,
            "fetched_items": len(items),
            "complete": len(items) >= cap or pages_fetched >= expect_pages,
        }
        cache["__all__"] = result
        logger.warning("[SEARCH_KUGOU_ALL] keyword=%r items=%d cap=%d complete=%s",
                       keyword, len(result.get("items", [])), cap, result["complete"])
        return result

    async def _fetch_and_merge() -> Response:
        url_path = request.url.path
        params = dict(request.query_params)
        params.pop("size", None)
        params.pop("page", None)
        url_path = f"{url_path}?{urlencode(params)}" if params else url_path
        headers = copy_incoming_headers(request)
        req = upstream_client.build_request("GET", url_path, headers=headers)
        upstream_task = asyncio.create_task(upstream_client.send(req))
        kugou_prefetch_task = asyncio.create_task(_fetch_online_pages()) if CONF.get("kugou_enabled", True) else None

        upstream_resp = await upstream_task
        resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

        if upstream_resp.status_code != 200:
            if kugou_prefetch_task is not None and not kugou_prefetch_task.done():
                kugou_prefetch_task.cancel()
            return Response(
                content=upstream_resp.content,
                status_code=upstream_resp.status_code,
                headers=resp_headers,
                media_type=upstream_resp.headers.get("content-type"),
            )

        try:
            upstream_json = upstream_resp.json()
        except Exception:
            if kugou_prefetch_task is not None and not kugou_prefetch_task.done():
                kugou_prefetch_task.cancel()
            return Response(
                content=upstream_resp.content,
                status_code=upstream_resp.status_code,
                headers=resp_headers,
                media_type=upstream_resp.headers.get("content-type"),
            )

        if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
            if kugou_prefetch_task is not None and not kugou_prefetch_task.done():
                kugou_prefetch_task.cancel()
            return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

        online_all: dict | None = None
        if kugou_prefetch_task is not None:
            try:
                online_all = await asyncio.wait_for(kugou_prefetch_task, timeout=float(CONF.get("search_timeout", 15)))
            except asyncio.TimeoutError:
                logger.warning("[SEARCH_KUGOU_ALL_TIMEOUT] keyword=%r timeout=%s", keyword, CONF.get("search_timeout", 15))
                kugou_prefetch_task.cancel()
                online_all = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[SEARCH_KUGOU_ALL_ERROR] keyword=%r err=%s", keyword, exc)
                online_all = None
        else:
            online_all = None

        # 飞牛官方 total 在首页更稳定；后续页官方结果可能已空，沿用已缓存的官方 total。
        parent = _search_data_root(upstream_json)
        current_official_total = _read_int(parent.get("total"), len(ensure_search_list(upstream_json)))
        cached_official_total = entry.get("official_total")
        if cached_official_total is None or current_official_total > _read_int(cached_official_total, 0):
            entry["official_total"] = current_official_total
        official_total = _read_int(entry.get("official_total"), current_official_total)

        logger.warning("[SEARCH_KUGOU_PAGE] keyword=%r official_total=%d kugou_pages=%s fetched_pages=%s online_items=%d online_total=%s",
                       keyword, official_total, ((online_all or {}).get("page")), ((online_all or {}).get("fetched_pages")), len((online_all or {}).get("items", [])), (online_all or {}).get("total"))

        merged = merge_online_tracks(upstream_json, online_all, page=page, size=size)

        # 返回前再查一次 stale：旧请求被新关键词取代后，不写缓存、不把旧结果
        # 返回给前端（否则旧结果会覆盖新结果，前端闪烁/回退）。
        if _search_stale(scope, gen):
            logger.warning("[SEARCH_STALE_DROP] keyword=%r gen=%d", keyword, gen)
            return JSONResponse(content=_empty_search_envelope())

        # 分级缓存分类：total 用合并后真实条数；complete 用酷狗是否取满。
        entry["total"] = _read_int(_search_data_root(merged).get("total"), 0)
        entry["complete"] = bool(online_all and online_all.get("complete"))
        logger.warning("[SEARCH_CACHE_WRITE] keyword=%r total=%d complete=%s ttl=%s",
                       keyword, entry["total"], entry["complete"], _search_ttl(entry))
        return JSONResponse(content=merged, status_code=upstream_resp.status_code, headers=resp_headers)

    # 并发闸：同 (tag, scope, keyword, page, size) 只发一次上游，其余复用同一 Future。
    # tag 必须参与 key：track/album/artist/playlist 共用同一个 _SEARCH_INFLIGHT，
    # 缺 tag 会让不同搜索类型并发时互相复用 Future，串回错误类型的结果（1.0.9）。
    gate_key = ("track", scope, keyword, page, size)
    _gate_fut = _SEARCH_INFLIGHT.get(gate_key)
    if _gate_fut is not None:
        try:
            return await _gate_fut
        except asyncio.CancelledError:
            raise
        except Exception:
            _SEARCH_INFLIGHT.pop(gate_key, None)
    _gate_fut = asyncio.get_event_loop().create_future()
    _SEARCH_INFLIGHT[gate_key] = _gate_fut
    try:
        response = await _fetch_and_merge()
    except asyncio.CancelledError:
        _SEARCH_INFLIGHT.pop(gate_key, None)
        _gate_fut.cancel()
        raise
    except Exception:
        _SEARCH_INFLIGHT.pop(gate_key, None)
        _gate_fut.cancel()
        raise
    _SEARCH_INFLIGHT.pop(gate_key, None)
    if not _gate_fut.done():
        _gate_fut.set_result(response)
    return response


@app.get("/music/api/v1/search/artist")
@app.get("/music/api/v1/search/artist/{subpath:path}")
async def search_artist(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/search/artist：酷狗歌手搜索；空关键词走飞牛上游。

    飞牛请求形如 /music/api/v1/search/artist?q=%E6%9C%AC%E5%85%AE&page=1&size=24。
    数据源：KuGouMusicApi /search?keywords=<kw>&page=&pagesize=&type=author。

    响应结构对齐飞牛原生 /search/artist（{"code":0,"data":{"list":[...],"total":n}}），
    artist 项字段：guid/name/coverId/createdAt/updatedAt/trackCount/albumCount/score。
    本地与酷狗结果合并，官方在前、酷狗在后（见 merged_search_meta）。
    """
    return await merged_search_meta(request, fetch_kugou_artist_search, tag="artist")

@app.get("/music/api/v1/search/album")
@app.get("/music/api/v1/search/album/{subpath:path}")
async def search_album(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/search/album：酷狗专辑搜索；空关键词走飞牛上游。

    飞牛请求形如 /music/api/v1/search/album?q=%E5%BC%A0%E6%9D%B0&page=1&size=24。
    数据源：KuGouMusicApi /search?keywords=<kw>&page=&pagesize=&type=album。

    响应结构对齐飞牛原生 /search/album（{"code":0,"data":{"list":[...],"total":n}}），
    album 项字段：guid/name/coverId/releaseDate/barcode/createdAt/updatedAt/
    artists/trackCount/score。本地与酷狗结果合并，官方在前、酷狗在后。
    """
    return await merged_search_meta(request, fetch_kugou_album_search, tag="album")


async def _fetch_kugou_all_pages(
    fetcher: Callable[..., Awaitable[dict | None]],
    app_state,
    keyword: str,
    tag: str = "meta",
    cap: int = 500,
) -> dict:
    """歌手/专辑/歌单：余数末页法轮询酷狗，汇总全部结果。

    歌手/专辑搜索上限 500，步长 50 正好整除，末页 (10,50) 时
    from=450, 450+50=500 同样不越界。歌单走同一上限（480）时末页
    自动降级为 (16,30)，from=450, 450+30=480。

    不做跨页去重：原样保留酷狗返回的全部条目，让 total 对齐声明上限值。
    终止判据按分页序列走完即止——末页 from + size 恰好等于上限，取到即收工；
    不用「本轮新增」判停（不去重后每页都是满页），也不用「本页条数」。
    """
    step = max(1, int(CONF.get("kugou_step") or 50))
    # cap 由调用方指定（专辑/歌手 500，歌单 480）；未传时回落到配置默认值。
    cap = int(cap or CONF.get("kugou_meta_limit") or 500)
    per_page_timeout = float(CONF.get("meta_full_poll_page_timeout") or 8)

    all_items: list[dict] = []
    declared_total = 0
    pages_fetched = 0
    params = _kugou_page_params(cap, step)
    expect_pages = len(params)
    # 是否「自然取全」：翻到最后一页，或某页已空（酷狗没有更多结果）。
    # 结果不足 cap 时不能只靠 len>=cap 判 complete，否则小众歌手/专辑/歌单
    # （结果 < 上限）会被误判成 partial，缓存 30s 就过期，与「完整结果
    # 长 TTL」的意图相悖。
    completed = False

    for p, step_size, _step_total in params:
        pages_fetched = p
        try:
            res = await asyncio.wait_for(
                fetcher(app_state, keyword, page=p, size=step_size),
                timeout=per_page_timeout,
            )
        except Exception as exc:
            logger.warning("[SEARCH_%s] full poll page=%d size=%d failed: %s",
                           tag.upper(), p, step_size, exc)
            break

        if not isinstance(res, dict):
            break
        data = res.get("data") or {}
        if not isinstance(data, dict):
            break
        items = data.get("list") or []
        if not isinstance(items, list):
            items = []
        declared = _read_int(data.get("total"), 0)
        if declared > declared_total:
            declared_total = declared

        # 原样保留本页条目，不跨页去重（见函数说明）。
        all_items.extend(it for it in items if isinstance(it, dict))
        got = len(items)

        logger.warning(
            "[SEARCH_%s] full poll page=%d size=%d got=%d items=%d cap=%d declared=%d",
            tag.upper(), p, step_size, got, len(all_items), cap, declared,
        )
        if len(all_items) >= cap:
            break
        if len(all_items) >= 5000:
            break
        if pages_fetched >= expect_pages:
            completed = True
            break
        if not items:
            completed = True
            break

    logger.warning(
        "[SEARCH_%s] full poll done pages=%d items=%d cap=%d declared=%d",
        tag.upper(), pages_fetched, len(all_items), cap, declared_total,
    )
    return {
        "code": 0,
        "msg": "",
        "data": {
            "list": all_items,
            "total": len(all_items),
            "pages": pages_fetched,
            "pagesize": step,
            # 内部信号（merge_search_meta 读它判缓存分级，不影响酷狗结构消费方）。
            "complete": len(all_items) >= cap or completed,
        },
    }

@app.get("/music/api/v1/search/suggest")
@app.get("/music/api/v1/search/suggest/{subpath:path}")
async def search_suggest(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    if not CONF["merge_suggest"]:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    upstream_client = get_upstream_client(request.app)
    keyword = extract_keyword(request)

    url_path = request.url.path
    if request.url.query:
        url_path = f"{url_path}?{request.url.query}"
    headers = copy_incoming_headers(request)

    kugou_task: asyncio.Task | None = None
    if keyword and CONF.get("kugou_enabled", True):
        kugou_task = asyncio.create_task(fetch_kugou_search(keyword, 8, page=1))

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        if kugou_task:
            kugou_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        if kugou_task:
            kugou_task.cancel()
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        if kugou_task:
            kugou_task.cancel()
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    kugou_data: dict | list[dict] | None = None
    if kugou_task:
        try:
            # 先向上游响应，再等 Kugou；Kugou 重试可能 2-3s，给 15s 余量
            kugou_data = await asyncio.wait_for(
                asyncio.shield(kugou_task), timeout=15.0
            )
        except asyncio.TimeoutError:
            logger.warning("[suggest] kugou task timeout keyword=%r", keyword)
        except Exception as e:
            logger.warning("Suggest kugou error: %s", e)
            kugou_task.cancel()
        else:
            logger.info("[suggest] keyword=%r kugou items=%d", keyword, len((kugou_data or {}).get("items", []) if isinstance(kugou_data, dict) else (kugou_data or [])))

    data_field = upstream_json.get("data")
    logger.warning("[SUGGEST] keyword=%r upstream data type=%s keys=%s",
                   keyword, type(data_field).__name__,
                   list(data_field.keys())[:10] if isinstance(data_field, dict) else (len(data_field) if isinstance(data_field, list) else 'N/A'))

    # 自动探测：支持多种 data 结构
    # 飞牛 suggest 实际结构：data = {track:{total,items[]}, album:{...}, artist:{...}, playlist:{...}}
    # 把 Kugou 歌曲追加到 track.items
    target_list = None
    target_type_key = None  # 记录追加到的顶层 key，以便同步更新 total
    if isinstance(data_field, list):
        target_list = data_field
    elif isinstance(data_field, dict):
        # 优先探测 track(飞牛 suggest 标准结构，单数)，再试常见变体
        for k in ("track", "tracks", "songs", "items", "list", "results", "searchResults"):
            v = data_field.get(k)
            if isinstance(v, list):
                target_list = v
                target_type_key = k
                break
            elif isinstance(v, dict) and isinstance(v.get("items"), list):
                # v = {total, items[]}，追到 items
                target_list = v["items"]
                target_type_key = k
                break
        if target_list is None:
            # 无匹配时新建 track 结构，方便前端也能读到
            data_field["track"] = {"total": 0, "items": []}
            target_list = data_field["track"]["items"]
            target_type_key = "track"

    if isinstance(kugou_data, dict):
        kugou_list = kugou_data.get("items", []) if isinstance(kugou_data.get("items", []), list) else []
    elif isinstance(kugou_data, list):
        kugou_list = kugou_data
    else:
        kugou_list = []

    if isinstance(target_list, list) and kugou_list:
        # 收集已有项身份去重
        existing_keys = set()
        for item in target_list:
            if isinstance(item, str):
                existing_keys.add(item.strip().lower())
            elif isinstance(item, dict):
                t = str(item.get("title") or item.get("songname") or item.get("name") or "").strip().lower()
                a = str(item.get("artist") or item.get("singername") or item.get("singer") or "").strip().lower()
                if t and a:
                    existing_keys.add(f"{t}|{a}")
                elif t:
                    existing_keys.add(t)

        # 探测 target_list 元素类型
        sample = target_list[0] if target_list else None
        if isinstance(sample, str):
            elem_type = "str"
        elif isinstance(sample, dict):
            elem_type = "dict"
        else:
            elem_type = "dict"

        added = 0
        for item in kugou_list:
            title = str(item.get("title") or "").strip()
            artist = str(item.get("artist") or "").strip()
            key_t = title.lower()
            key_ta = f"{key_t}|{artist.lower()}" if artist else key_t
            if not key_t or key_t in existing_keys or key_ta in existing_keys:
                continue
            if elem_type == "str":
                target_list.append(f"{title}-{artist}" if artist else title)
            else:
                # 飞牛 track.items 元素是完整 track 对象，用 build_online_track 构造
                target_list.append(build_online_track(item))
            existing_keys.add(key_ta or key_t)
            existing_keys.add(key_t)
            added += 1
            if added >= 8:
                break

        # 同步更新对应 type 的 total
        if target_type_key and isinstance(data_field, dict):
            tp = data_field.get(target_type_key)
            if isinstance(tp, dict) and "total" in tp:
                try:
                    tp["total"] = int(tp.get("total") or 0) + added
                except (TypeError, ValueError):
                    tp["total"] = len(target_list)

        logger.warning("[SUGGEST] keyword=%r merged added=%d target=%s len=%d elem=%s",
                       keyword, added, target_type_key or 'list', len(target_list), elem_type)

    # ---- 酷狗 专辑/歌手/歌单 注入 ----
    # 飞牛 suggest 的 data 是分组结构 {track, album, artist, playlist}，此前只注入了
    # track 这一组；客户端在其余三组拿到空列表，下拉建议就只剩歌曲。
    # 数据源与 /search/album、/search/artist、/search/playlist 三个路由同接口同字段，
    # 直接复用各自的 fetch 函数，避免映射逻辑出现第二份。
    # 每项截 6 条：suggest 是下拉补全场景，给 track 留位置。
    SUGGEST_KUGOU_PER_TYPE = 6
    SUGGEST_KUGOU_TIMEOUT_S = 15.0

    async def _fetch_kugou_suggest_all():
        if not CONF.get("kugou_enabled", True):
            return {}
        results: dict[str, Any] = {}
        pending = [
            asyncio.create_task(
                fetch_kugou_album_search(request.app, keyword, page=1, size=SUGGEST_KUGOU_PER_TYPE)),
            asyncio.create_task(
                fetch_kugou_artist_search(request.app, keyword, page=1, size=SUGGEST_KUGOU_PER_TYPE)),
            asyncio.create_task(
                fetch_kugou_playlist_search(request.app, keyword, page=1, size=SUGGEST_KUGOU_PER_TYPE)),
        ]
        names = ("album", "artist", "playlist")
        try:
            done = await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True),
                                           timeout=SUGGEST_KUGOU_TIMEOUT_S)
            for name, res in zip(names, done):
                if isinstance(res, Exception):
                    logger.warning("[SUGGEST] kugou %s error keyword=%r err=%s",
                                   name, keyword, res)
                    continue
                lst = (res or {}).get("data", {}).get("list") or []
                results[name] = lst[:SUGGEST_KUGOU_PER_TYPE]
        except asyncio.TimeoutError:
            logger.warning("[SUGGEST] kugou album/artist/playlist timeout keyword=%r", keyword)
            for t in pending:
                t.cancel()
        return results

    kugou_grouped = await _fetch_kugou_suggest_all()

    def _merge_kugou_group(type_key: str, items: list[Any]) -> int:
        """把酷狗结果并进 data[type_key]，兼容 {total,items[]} / {total,list[]} / 数组三种形态。

        只合并已存在的组，不新建：客户端不请求该类型时，凭空加字段反而可能改变
        它解析 data 的假设。同 guid 或同名视为已有，不重复追加。
        """
        slot = data_field.get(type_key) if isinstance(data_field, dict) else None
        # total_key 必须在三个分支都赋值，否则裸数组分支会 NameError。
        total_key = "total"
        if isinstance(slot, list):
            arr, holder = slot, data_field
        elif isinstance(slot, dict):
            if isinstance(slot.get("items"), list):
                arr, holder = slot["items"], slot
            elif isinstance(slot.get("list"), list):
                arr, holder = slot["list"], slot
            else:
                return 0
        else:
            return 0
        seen = set()
        for x in arr:
            if isinstance(x, str):
                seen.add(x.strip().lower())
            elif isinstance(x, dict):
                g = str(x.get("guid") or "").strip().lower()
                if g:
                    seen.add(g)
                n = str(x.get("name") or x.get("title") or "").strip().lower()
                if n:
                    seen.add(n)
        merged = 0
        for it in items:
            if not isinstance(it, dict):
                continue
            g = str(it.get("guid") or "").strip().lower()
            n = str(it.get("name") or "").strip().lower()
            if (g and g in seen) or (n and n in seen):
                continue
            arr.append(it)
            if g:
                seen.add(g)
            if n:
                seen.add(n)
            merged += 1
        try:
            holder[total_key] = int(holder.get(total_key) or 0) + merged
        except (TypeError, ValueError):
            holder[total_key] = len(arr)
        return merged

    merged_counts = {n: _merge_kugou_group(n, v) for n, v in kugou_grouped.items()}
    logger.warning("[SUGGEST] kugou groups keyword=%r merged=%s data_keys=%s",
                   keyword, merged_counts,
                   list(data_field.keys())[:15] if isinstance(data_field, dict) else 'N/A')

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


def stream_archive_response(
    resp: httpx.Response,
    guid: str,
    range_header: str | None,
    resolved_ext: str,
    info: dict | None,
    client_to_close: httpx.AsyncClient | None,
    store: Callable[[bytes], None] | None = None,
) -> Response:
    """边播边存主路径：边转发给客户端，边把完整字节台账攒起来，放完了归档。

    与 stream_tee_response 的区别是不可变性保证更强——先落内存（同 tee），
    再在流结束时判断"是否完整"，完整才归档。关键点是客户端提前断开
    （切歌/拖动跳过）时必须在 _stream() 的 finally 里取消后台 pump 任务：
    否则 pump 会自顾自把整首拉完、written == expected，于是"没听的歌"
    也会被当成完整播放而归档。

    只对"整段拉取"（无 Range / bytes=0-）走这条路径，这样能拿到完整 Content-Length
    并顺带攒下整曲字节。分块 Range 请求走纯播放路径，由覆盖度机制另行触发归档
    （见 note_client_read），避免把 seek 的片段当整曲存下来。
    """
    out_headers = filter_headers(resp.headers, exclude_keys={"content-encoding"})

    ct = (resp.headers.get("content-type") or "").strip().lower()
    if resolved_ext and (not ct or ct == "application/octet-stream"):
        out_headers["content-type"] = media_type_for_ext(resolved_ext)

    if not resp.headers.get("accept-ranges"):
        out_headers["Accept-Ranges"] = "bytes"
    if not resp.headers.get("access-control-expose-headers"):
        out_headers["Access-Control-Expose-Headers"] = (
            "Accept-Ranges, Content-Range, Content-Length, ETag, Last-Modified"
        )
    out_headers["Connection"] = "keep-alive"
    if "content-length" not in out_headers:
        out_headers["Transfer-Encoding"] = "chunked"

    content_length_str = resp.headers.get("content-length")
    content_length = (
        int(content_length_str) if content_length_str and content_length_str.isdigit() else None
    )

    expected = content_length
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    # 归档判定放在 _stream() 正常收尾处，而不是 pump 下载完成处。原因：queue
    # 是无界的，上游一旦比客户端快（局域网/缓存命中很常见），pump 会在用户还没
    # 听几秒时就把整首歌拉完；若在 pump 里直接归档，就成了"点一下即整首入库"，
    # 用户切歌跳过也照存。改成"客户端把整条流读干净了才算听完"才符合语义。
    state: dict[str, Any] = {"body": b"", "written": 0, "complete": False}

    async def _pump() -> None:
        parts: list[bytes] = []
        written = 0
        try:
            async for chunk in resp.aiter_bytes():
                if chunk:
                    parts.append(chunk)
                    written += len(chunk)
                    await queue.put(chunk)
            state["body"] = b"".join(parts)
            state["written"] = written
            state["complete"] = written >= 1024 and (expected is None or written == expected)
        except asyncio.CancelledError:
            # 客户端断开 → _stream() 收尾时取消了本任务。省下剩余下载带宽，
            # 也保证用户没听完的歌不会落盘。
            raise
        except Exception as e:
            logger.warning("[SAVE] download aborted guid=%s err=%s", guid, e)
        finally:
            # 收尾阶段本身可能身处"已取消"状态，用 suppress 保证每一步都能走完
            with suppress(BaseException):
                await resp.aclose()
            if client_to_close is not None:
                with suppress(BaseException):
                    await client_to_close.aclose()
            with suppress(Exception):
                queue.put_nowait(None)

    pump_task = asyncio.create_task(_pump())

    async def _stream() -> AsyncGenerator[bytes, None]:
        drained = False
        delivered = 0
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    drained = True
                    break
                delivered += len(chunk)
                yield chunk
        finally:
            if drained and state["complete"]:
                # 客户端完整读完 + 上游完整下载 → 归档
                body = state["body"]
                if store:
                    try:
                        store(body)
                    except Exception as e:
                        logger.warning("[SAVE] store failed guid=%s err=%s", guid, e)
                try:
                    remember_stream_audio(guid, body, resolved_ext)
                except Exception:
                    pass
                # 歌词/元数据只在确认完整后才去取，避免切歌时白打接口。
                # 直传整曲 bytes：这里刚攒完，没必要再经 48 MB 上限的内存缓存。
                asyncio.create_task(
                    _finalize_archive_meta(guid, info, body=body, ext_hint=resolved_ext or "")
                )
            else:
                # 客户端提前断开（切歌 / 拖动 seek）时 Starlette 会关掉这个生成器。
                # 必须把仍在后台下载的 pump 停掉，否则它会继续把整首歌拉完。
                if not pump_task.done():
                    pump_task.cancel()
                logger.info(
                    "[SAVE] 不归档 guid=%s drained=%s written=%d expected=%s",
                    guid, drained, state["written"], expected,
                )
                # 整段拉取也可能是"读到一半被切歌"的形态（客户端先无 Range 起播，
                # 用户中途切走）。此时未走完就不算完整，但这段**真实送达**的字节
                # 应当记入覆盖度：即便本次不够完整，后续累计到位仍能触发归档。
                if delivered > 0:
                    note_client_read(guid, range_header, out_headers, delivered)

    return StreamingResponse(_stream(), status_code=resp.status_code, headers=out_headers)


async def _finalize_archive_meta(
    guid: str,
    info: dict | None,
    body: bytes | None = None,
    ext_hint: str = "",
) -> None:
    """补齐歌词/封面后真正落盘。任何异常都吞掉，不能影响播放。

    2.1.6：`body` 允许由调用方直传。此前本函数**只**从内存缓存取字节
    （`get_stream_audio`），而缓存有 48 MB 的单文件上限，于是 >48 MB 的曲目
    （高音质 FLAC 很常见）无论走哪条路径都取不到 body、静默返不落盘。
    现在两条归档路径都把手里已有的完整字节直接传进来：
      - 覆盖度补拉：`_fetch_full_and_archive` 手里的 `resp.content`
      - 整段拉取：`stream_archive_response` 的 pump 攒下的整曲 bytes
    内存缓存退回它本来的职责（免二次下载的播放缓冲），不再是归档的必经闸门。
    """
    # 去重闸：覆盖度补拉与"整段拉取"两条路径都可能在几乎同一时刻调到这里，
    # 判在 await 之前（进线程池/网络之前）才不会重复写盘。
    if already_saved(guid) or guid in _FINALIZE_INFLIGHT:
        return
    _FINALIZE_INFLIGHT.add(guid)
    try:
        if not body:
            body = get_stream_audio(guid)
        if not body:
            # 不再静默：说明"谁都没把字节送进来"，便于区分是路径没接上还是
            # 上游确实没给数据。两种情况都该在日志里看得见。
            logger.warning(
                "[SAVE] finalize 无字节可归档 guid=%s in_cache=%s",
                guid, guid in _STREAM_CACHE,
            )
            return
        if already_saved(guid):
            return
        info = dict(info or {})
        lyric = ""
        if CONF.get("save_write_lyric", True):
            lyric = get_stream_lyric(guid)
            if not lyric:
                info = info or await _online_info_safe(guid)
                song_id = song_id_from_online_guid(guid)
                if song_id:
                    lyric = await resolve_kugou_lyric(song_id)
            if lyric:
                write_lyric_cache(guid, lyric)
        cover = await _cover_bytes_for_archive(guid, info)
        ext = ""
        entry = _STREAM_CACHE.get(guid) or {}
        ext = str(entry.get("ext") or ext_hint or info.get("ext") or "mp3")
        dest = await archive_online_track_async(guid, body, ext, info, lyric, cover)
        if dest:
            # 归档成功后释放内存缓存：字节已经落到曲库了，再占着几十 MB RAM
            # 只等被 LRU 挤掉没有意义（8 条 × 48MB > 320MB 上限，高音质下
            # 稳态常驻约 6 首）。缓存退回它本来的职责 —— 未归档曲目的播放缓冲。
            freed = _STREAM_CACHE.pop(guid, None)
            if freed:
                logger.warning(
                    "[STREAM_CACHE] released guid=%s bytes=%d（已归档到磁盘）",
                    guid, len(freed.get("body") or b""),
                )
    except Exception as e:
        logger.warning("[SAVE] finalize failed guid=%s err=%s", guid, e)
    finally:
        _FINALIZE_INFLIGHT.discard(guid)


async def _online_info_safe(guid: str) -> dict:
    try:
        song_id = song_id_from_online_guid(guid)
        info = await kugou_source.get_info(song_id) or {}
        info.setdefault("id", f"kugou:{song_id}")
        info.setdefault("source", "kugou")
        return info
    except Exception as e:
        logger.warning("[SAVE] get_info failed guid=%s err=%s", guid, e)
        return {}


async def _fetch_full_and_archive(guid: str, ext: str, info: dict | None) -> None:
    """覆盖度已满 → 再完整拉一次流，攒够整曲字节后归档。

    为什么不在播放路径里攒：播放路径必须"零回写延迟"，攒字节等于给每个音频块
    加一次内存拷贝。既然覆盖度判定已经告诉我们"客户端确实读完了整首"，这里
    多下一次就是可控的一次性代价（通常命中上游 CDN 缓存），换来播放路径完全
    不受影响。

    任何异常都吞掉：播放已经成功，归档失败只是少存一首。
    """
    try:
        raw_song_id = song_id_from_online_guid(guid)
        info = dict(info or {})
        if not info:
            # 覆盖度触发时上游 info 不一定还在手里（多个分块请求跨了很久），
            # 缺了它会退化成"用文件名猜标题"，落盘结果就不可信了。
            info = await _online_info_safe(guid)
        play_url, resolved_ext = await resolve_kugou_url(
            raw_song_id, quality_tier=info.get("_matched_tier")
        )
        if not play_url:
            logger.warning("[SAVE] 补拉失败 guid=%s reason=no_url", guid)
            return
        async with httpx.AsyncClient(timeout=save_timeout_s(), follow_redirects=True) as client:
            resp = await client.get(play_url)
            if resp.status_code >= 400:
                logger.warning("[SAVE] 补拉失败 guid=%s http=%d", guid, resp.status_code)
                return
            body = resp.content
        if not body or len(body) < 1024:
            logger.warning("[SAVE] 补拉字节过少 guid=%s bytes=%d", guid, len(body))
            return
        try:
            remember_stream_audio(guid, body, resolved_ext or ext or "mp3")
        except Exception:
            pass
        # 直传字节：本函数手里的 body 就是完整整曲，没理由再经内存缓存
        # 绕一圈 —— 那正是 >48 MB 曲目永远存不下来的原因（缓存有单文件上限）。
        await _finalize_archive_meta(guid, info, body=body, ext_hint=resolved_ext or ext or "")
        logger.warning(
            "[SAVE] coverage 触发归档 guid=%s bytes=%d ext=%s",
            guid, len(body), resolved_ext or ext,
        )
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning("[SAVE] 补拉异常 guid=%s err=%s", guid, e)
    finally:
        # 不论成败都清掉覆盖度：成功就不必再判（already_saved 兜住），失败则
        # 让客户端后续的读取重新累积，给一次重试机会。
        _ARCHIVE_COVERAGE.pop(guid, None)


def note_client_read(
    guid: str, range_header: str | None, out_headers: dict, delivered: int = 0
) -> None:
    """记录"客户端真正读到的字节区间"，覆盖整曲时触发归档。

    只在 save_enabled 打开、且请求是有归档资格的 Range/整段请求时记录。
    区间起点/终点以**我们回给客户端的响应头**为准（Content-Range 里上游已把
    `bytes=N-` 的开放段裁到文件末尾），但**终点必须再按实际送达字节数 `delivered`
    收紧**：一旦客户端切歌/seek 提前断开，生成器会中途退出，此时若只看响应头
    就会把"没送到的那一大段"也算成已读，用户没听的歌会被误归档。
    """
    if not CONF.get("save_enabled"):
        return
    if not should_consider_archive(range_header):
        return
    if delivered <= 0:
        return
    try:
        cov = _coverage_for(guid)
        total = None
        cr = str(out_headers.get("content-range") or "").strip()
        m = re.match(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", cr, re.IGNORECASE)
        if m:
            start = int(m.group(1))
            total = int(m.group(3)) if m.group(3) != "*" else None
        else:
            parsed = parse_range_header(range_header)
            if range_header and parsed is None:
                return
            start = parsed[0] if parsed else 0
        # 实际送达的区间 = [start, start + delivered - 1]
        end = start + delivered - 1
        cov.note_total(total)
        if total is not None and total > 0:
            end = min(end, total - 1)
        cov.add(start, end)

        if already_saved(guid) or guid in _ARCHIVE_INFLIGHT:
            return
        if cov.is_complete():
            logger.warning(
                "[SAVE] 覆盖完整 guid=%s total=%s covered=%d spans=%d → 补拉归档",
                guid, cov.total, cov.covered_from_zero(), len(cov.spans),
            )
            info = None  # _fetch_full_and_archive 内部会自行补取元数据
            asyncio.create_task(_fetch_full_and_archive(guid, "", info))
    except Exception as e:
        # 覆盖度记录绝不能影响播放
        logger.warning("[SAVE] coverage 记录失败 guid=%s err=%s", guid, e)


def stream_tee_response(
    resp: httpx.Response,
    guid: str,
    range_header: str | None,
    coro_factory: Callable[[], Coroutine[Any, Any, Any]] | None = None,
    client_to_close: httpx.AsyncClient | None = None,
    resolved_ext: str | None = None,
    pre_info: dict | None = None,
) -> Response:
    # 黑名单透传：保留上游全部头，仅剔除 hop-by-hop + content-encoding
    # content-length 透传：浏览器需要它来判断资源总大小、支持 Range/seek
    out_headers = filter_headers(
        resp.headers,
        exclude_keys={"content-encoding"},
    )

    # content-type：上游返回 application/octet-stream 时按 resolved_ext 覆盖为真实音频类型
    ct = (resp.headers.get("content-type") or "").strip().lower()
    if resolved_ext and (not ct or ct == "application/octet-stream"):
        out_headers["content-type"] = media_type_for_ext(resolved_ext)

    # 上游已有 accept-ranges 则保留，无则补全
    if not resp.headers.get("accept-ranges"):
        out_headers["Accept-Ranges"] = "bytes"

    # CORS：让浏览器能读取 Range 相关头（跨域场景必需）
    if not resp.headers.get("access-control-expose-headers"):
        out_headers["Access-Control-Expose-Headers"] = (
            "Accept-Ranges, Content-Range, Content-Length, ETag, Last-Modified"
        )

    # 连接复用
    out_headers["Connection"] = "keep-alive"

    # transfer-encoding：仅在无 content-length 时补全（两者互斥，不能同时存在）
    if "content-length" not in out_headers:
        out_headers["Transfer-Encoding"] = "chunked"

    status_code = resp.status_code
    content_length_str = resp.headers.get("content-length")
    content_length = (
        int(content_length_str) if content_length_str and content_length_str.isdigit() else None
    )

    ext = (resolved_ext or "").strip().lower() or ext_from_content_type(resp.headers.get("content-type") or "")

    if should_cache(range_header):
        queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def _downloader():
            parts: list[bytes] = []
            written = 0
            try:
                async for chunk in resp.aiter_bytes():
                    if chunk:
                        parts.append(chunk)
                        written += len(chunk)
                        await queue.put(chunk)
            except Exception as e:
                logger.warning("tee download failed for %s: %s", guid, e)
            finally:
                await resp.aclose()
                if client_to_close:
                    await client_to_close.aclose()
                complete = written >= 1024 and (content_length is None or written == content_length)
                if complete:
                    remember_stream_audio(guid, b"".join(parts), ext)
                else:
                    logger.warning("stream cache skipped guid=%s written=%d complete=%s content_length=%s ext=%s", guid, written, complete, content_length, ext)
                await queue.put(None)

        dl_task = asyncio.create_task(_downloader())

        async def stream_tee() -> AsyncGenerator[bytes, None]:
            # 与 stream_no_cache 同理：只有客户端真把队列读干净了才计入覆盖度。
            # 上游下载快不代表客户端读完了（queue 无界，切歌时队列里可能还剩
            # 大半首没送出去），所以计数必须在这条生成器上做。
            delivered = 0
            drained = False
            try:
                while True:
                    chunk = await queue.get()
                    if chunk is None:
                        drained = True
                        break
                    delivered += len(chunk)
                    yield chunk
            finally:
                if drained:
                    note_client_read(guid, range_header, out_headers, delivered)

        return StreamingResponse(stream_tee(), status_code=status_code, headers=out_headers)

    async def stream_no_cache() -> AsyncGenerator[bytes, None]:
        # 记录"客户端真正收下了多少字节"：只有把这一段读干净了（生成器正常
        # 走完、没有被 Starlette 因客户端断开而 close）才计入覆盖度。否则
        # 切歌/seek 打断的中途片段会被当成"读过了"，用户没听的歌也会被归档。
        delivered = 0
        drained = False
        try:
            async for chunk in resp.aiter_bytes():
                if chunk:
                    delivered += len(chunk)
                    yield chunk
            drained = True
        finally:
            await resp.aclose()
            if client_to_close:
                await client_to_close.aclose()
            if drained:
                # 分块 Range 读取（飞牛【音乐】播放器的常态）走这里。此处**不**
                # 攒字节，只把这一段记进覆盖度；等各段拼起来覆盖整曲，再由
                # note_client_read 另行完整补拉一次归档（见 _fetch_full_and_archive）。
                note_client_read(guid, range_header, out_headers, delivered)

    return StreamingResponse(stream_no_cache(), status_code=status_code, headers=out_headers)


@app.get("/music/api/v1/track/stream")
@app.get("/music/api/v1/track/stream/{subpath:path}")
async def stream_track(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = extract_guid(request)
    # 1.3.8 兜底可观测：仅做关联日志，不改任何响应行为（见 docs/transcode-fallback.md）。
    if _pop_fallback_stream_pending(guid):
        _prev = _FALLBACK_HIT_DETAIL.pop(guid, None)
        body_len, output_keys = _prev if _prev else (0, ())
        logger.warning(
            "[FALLBACK-STREAM] guid=%s route=track/stream body_len=%d output_keys=%s",
            guid[:28], body_len, list(output_keys),
        )
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    range_header = request.headers.get("range")
    memory_body = get_stream_audio(guid)
    if memory_body:
        entry = _STREAM_CACHE.get(guid) or {}
        ext = str(entry.get("ext") or "mp3").lstrip(".") or "mp3"
        return serve_bytes_with_range(memory_body, range_header, media_type_for_ext(ext))

    src = source_from_online_guid(guid)
    if src == "kugou":
        # 本地优先（1.0.2 / F-02）：这首歌已经边播边存过就直接读本地文件，
        # 不再向酷狗换 CDN 链接。除了快，更重要的是断网 / CDN 失效时也能播。
        # 顺序在内存缓存之后（上面几行）：内存比磁盘快，先命中更划算。
        local_path = saved_file_playable(guid) if CONF.get("local_first", True) else ""
        if local_path:
            ext = (os.path.splitext(local_path)[1].lstrip(".") or "mp3").lower()
            try:
                local_size = os.path.getsize(local_path)
            except OSError:
                local_size = -1
            # size + ext 一起打：mp3/128k 存档与 flac/high 存档一眼能分开。
            # 本地命中时音质在**落盘那一刻**就固定了，与本次请求的档位无关 ——
            # 用户看到文件偏小、又觉得"音质怎么没变好"，就能自己对上号。
            logger.info(
                "[LOCAL-FIRST] hit guid=%s ext=%s size=%d path=%s quality_fixed_at_archive=1",
                guid, ext, local_size, local_path,
            )
            return await serve_file_with_range(
                local_path, range_header, media_type_for_ext(ext), request
            )
        raw_song_id = song_id_from_online_guid(guid)
        info = await kugou_source.get_info(raw_song_id) or {}
        play_url, resolved_ext = await resolve_kugou_url(raw_song_id, quality_tier=info.get("_matched_tier"))
        if not play_url:
            return JSONResponse(
                content={"code": 404, "msg": "online source unavailable", "data": None},
                status_code=404,
            )
        req_headers = {"Range": range_header} if range_header else {}
        stream_client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
        try:
            stream_req = stream_client.build_request("GET", play_url, headers=req_headers)
            resp = await stream_client.send(stream_req, stream=True)
            if resp.status_code >= 400:
                await resp.aclose()
                await stream_client.aclose()
                return JSONResponse(
                    content={"code": 404, "msg": "online source unavailable", "data": None},
                    status_code=404,
                )
        except Exception as e:
            logger.warning("kugou stream failed url=%s guid=%s err=%s", play_url, guid, e)
            await stream_client.aclose()
            return JSONResponse(
                content={"code": 404, "msg": "online source unavailable", "data": None},
                status_code=404,
            )
        # 边播边存（v2.1.5）：
        # - 无 Range / bytes=0- 的"整段拉取"（自带完整长度）→ 走归档路径，
        #   边转发边攒，客户端读完整曲即落盘（零额外开销）。
        # - 分块 Range（App 播放器常态）→ 走纯播放路径，字节不攒；由
        #   stream_tee_response / stream_no_cache 记录"实际送达"的区间，
        #   覆盖整曲后再补拉一次归档（见 note_client_read）。
        # - 关闭时行为与改动前一致（纯内存 tee）。
        if CONF.get("save_enabled") and should_cache(range_header):
            return stream_archive_response(
                resp,
                guid=guid,
                range_header=range_header,
                resolved_ext=resolved_ext or "mp3",
                info=info,
                client_to_close=stream_client,
            )
        return stream_tee_response(
            resp,
            guid=guid,
            range_header=range_header,
            coro_factory=None,
            client_to_close=stream_client,
            resolved_ext=resolved_ext or "mp3",
            pre_info=None,
        )
    # 非 kugou 源（历史 netease 条目等）不再支持，直接 404
    return JSONResponse(
        content={"code": 404, "msg": "online source unavailable", "data": None},
        status_code=404,
    )


@app.get("/music/api/v1/track/hls/{guid}/preset.m3u8")
@app.get("/music/api/v1/track/hls/{guid}/{filename}")
async def track_hls(request: Request, guid: str, filename: str = "preset.m3u8"):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    info = await _online_info(request, guid)
    duration_s = 0
    if info:
        try:
            duration_s = int(float(info.get("duration_s") or 0))
        except (TypeError, ValueError):
            duration_s = 0
    if duration_s <= 0:
        duration_s = 240

    stream_url = f"/music/api/v1/track/stream?guid={quote(guid, safe='')}"
    playlist = (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        f"#EXT-X-TARGETDURATION:{max(duration_s, 1)}\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        f"#EXTINF:{duration_s:.3f},\n"
        f"{stream_url}\n"
        "#EXT-X-ENDLIST\n"
    )
    return Response(content=playlist, media_type="application/vnd.apple.mpegurl")


@app.api_route("/music/api/v1/track/transcode/heartbeat", methods=["GET", "POST"])
@app.api_route("/music/api/v1/track/transcode/quit", methods=["GET", "POST"])
async def track_transcode_session(request: Request):
    if not _is_get_request(request):
        # 1.3.8 转码兜底：仅"在线 guid + 开转码"不再透传（见 _log_online_transcode_fallback）。
        guid = _transcode_online_guid(await request.body())
        hit, body_len, output_keys = await _online_transcode_fallback_hit(request, guid)
        if hit:
            _log_online_transcode_fallback("transcode-session", guid, body_len, output_keys)
            return JSONResponse(content={"code": 0, "msg": "ok", "data": {"guid": guid}})
        # P0-2 取证：本地/未知 guid、在线但 output 为空都保持原透传，只加观测。
        return await forward_to_upstream_diag(request, get_upstream_client(request.app), "transcode-session")
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    return JSONResponse(content={"code": 0, "msg": "ok", "data": {"guid": guid}})


@app.api_route("/music/api/v1/track/transcode", methods=["GET", "POST"])
async def track_transcode(request: Request):
    if not _is_get_request(request):
        # 1.3.8 转码兜底：仅"在线 guid + 开转码"不再透传（见 _log_online_transcode_fallback）。
        guid = _transcode_online_guid(await request.body())
        hit, body_len, output_keys = await _online_transcode_fallback_hit(request, guid)
        if hit:
            _log_online_transcode_fallback("transcode", guid, body_len, output_keys)
            return JSONResponse(
                content={
                    "code": 0,
                    "msg": "ok",
                    "status": "success",
                    "data": {"guid": guid, "status": "ready"},
                }
            )
        # P0-2 取证：本地/未知 guid、在线但 output 为空都保持原透传，只加观测。
        return await forward_to_upstream_diag(request, get_upstream_client(request.app), "transcode")
    guid = await extract_guid_from_body(request)
    if not is_online_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    return JSONResponse(
        content={
            "code": 0,
            "msg": "ok",
            "status": "success",
            "data": {"guid": guid, "status": "ready"},
        }
    )


async def _online_info(request: Request, guid: str) -> dict | None:
    src = source_from_online_guid(guid)
    if src == "kugou":
        raw_song_id = song_id_from_online_guid(guid)
        info = await kugou_source.get_info(raw_song_id) or {}
        info["id"] = f"kugou:{raw_song_id}"
        info["source"] = "kugou"
        cached_lyric = read_lyric_cache(guid)
        if cached_lyric:
            info["lyric"] = cached_lyric
        else:
            lyric_text = await resolve_kugou_lyric(raw_song_id)
            if lyric_text:
                info["lyric"] = lyric_text
                write_lyric_cache(guid, lyric_text)
        return info
    # 非 kugou 源不再支持
    return None


# 歌手图 URL 形如 singerimg.kugou.com/uploadpic/softhead/240/<date>/x.jpg，
# /uploadpic/<子路径>/<像素>/ 末段是尺寸。酷狗 author 搜索的 Avatar 字段
# 固定是 240 图，前端要 size=1024 时得换这段，否则拿到的是模糊原图。
# 封面图 URL 尺寸段。两类酷狗路径，尺寸都在 /uploadpic/<子路径>/ 末段：
#   歌手头像 /uploadpic/avatar2/202404/240/1.jpg
#   专辑封面 /uploadpic/album/240/1234.jpg（或 /uploadpic/img2/album/240/x）
# 请求 size 不同时必须替换，否则封面固定 240。分组 1 = /uploadpic/<子路径>/，
# 分组 2 = 结尾 /；不要写成 (uploadpic|album) 的并列备选——upload 里含 /a 后接 lbum
# 时不会误配，但子路径含 /album/ 的专辑封面会被错配成 /album 分支。
_SINGER_SIZE_RE = re.compile(r"(/uploadpic/[^/]+)/\d+(/)")

# 路径段形式的具体尺寸，如 /stdmusic/160/、/custom/600/、/uploadpic/softhead/160/。
# 2-4 位数字兼避 6 位日期段（/uploadpic/avatar2/202404/240/ 里的 202404 不会误换）。
_KUGOU_SIZE_SEG_RE = re.compile(
    r"(/(?:stdmusic|custom|soft/collection|uploadpic/[^/]+)/)\d{2,4}(?=/)"
)

# album/v8/<id>_<N>.jpg 后缀形式。
_KUGOU_ALBUM_SUF_RE = re.compile(r"(album/v8/\d+)_\d+\.jpg")




def _fill_cover_size(cover: str, request: Request) -> str:
    if not cover:
        return ""
    size = request.query_params.get("size") or "240"
    try:
        size_s = str(int(size)).strip()
    except (TypeError, ValueError):
        size_s = "240"
    cover = cover.replace("{size}", size_s).replace("{SIZE}", size_s)
    def _sub_cover_size(m):
        # group(1)="/uploadpic/<子路径>" 不含尾斜杠，group(2)="/"。
        # 必须补上 group1 与 size 之间的斜杠，否则得到 /uploadpic/softhead1024/
        # 这种坏 URL（生产日志已出现，size=1024 的歌手封面全 404）。
        return f"{m.group(1)}/{size_s}{m.group(2)}"

    cover = _SINGER_SIZE_RE.sub(_sub_cover_size, cover, count=1)
    return cover


def _fill_cover_size_for_upload(cover: str, request: Request) -> str:
    """按 cover_upload_size 填尺寸占位符，用于「为换 coverId 回源拉大图」。

    前端请求的 size 通常只有 160/240，拿那张小图去上传换官方 coverId，
    入库的就是缩略图。这里改成按配置的分辨率回源。

    尺寸在酷狗 URL 里有三种形态，必须都覆盖：
    1. {size}/{SIZE} 占位符（代理内部缓存的原模板）
    2. 路径段：/stdmusic/160/、/custom/600/、/uploadpic/softhead/160/
       —— 这是主力形态，旧正则只匹配 uploadpic 一种，其余全部失配
    3. 后缀：album/v8/<id>_<N>.jpg
    匹配不到的 URL（albkmid、music163 等本身不带尺寸）原样返回，由调用方走降级。
    0 表示不缩放。
    """
    target = int(CONF.get("cover_upload_size") or 0)
    if not cover:
        return ""
    if not target:
        return _fill_cover_size(cover, request)
    size_s = str(target)
    out = cover.replace("{size}", size_s).replace("{SIZE}", size_s)
    # 要求 2-4 位数字：既覆盖 160/600/1024，也天然避开 6 位日期段（如
    # /uploadpic/avatar2/202404/240/ 里的 202404 不会被误当尺寸替换）。
    out = _KUGOU_SIZE_SEG_RE.sub(lambda m: f"{m.group(1)}{size_s}", out, count=1)
    out = _KUGOU_ALBUM_SUF_RE.sub(lambda m: f"{m.group(1)}_{size_s}.jpg", out, count=1)
    return out


async def _resize_cover_to_upload_size(image_bytes: bytes) -> bytes:
    """本地 sidecar 封面缩到 cover_upload_size 宽度后再上传。

    酷狗 URL 分支能直接回源 1600，但本地音频同目录的 .jpg/.png 是静态文件，
    尺寸由原始导入决定，只能在这里转。系统 ffmpeg 可用且代理 venv 里没有
    Pillow，所以走 subprocess + asyncio.to_thread，不阻塞事件循环。
    目标尺寸已达标 / 缩放失败 / ffmpeg 不存在时一律原样返回，宁可传小图
    也不能因为缩放把封面弄丢。
    """
    target = int(CONF.get("cover_upload_size") or 0)
    if not target or not image_bytes or len(image_bytes) < 16 * 1024:
        return image_bytes
    if not shutil.which("ffmpeg"):
        return image_bytes
    # 先探测原图宽度：宽度已 ≤ 目标则直接返回原图。放大只会糊，不划算。
    tmp_in = ""
    try:
        with tempfile.NamedTemporaryFile(prefix="covsrc_", suffix=".img", delete=False) as f:
            f.write(image_bytes)
            tmp_in = f.name
        # _probe_image_width 是同步函数，不能 await；误写 await 会抛
        # TypeError: object int can't be used in 'await' expression，被下面的
        # except 吞掉后静默返回原图（看起来像「缩放不生效」）。
        w = _probe_image_width(tmp_in)
        if 0 < w <= target:
            return image_bytes
        tmp_out = tmp_in + ".out.jpg"
        await asyncio.to_thread(
            subprocess.run,
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-i", tmp_in, "-vf", f"scale={target}:-2", "-q:v", "2", tmp_out],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=20,
        )
        if not os.path.exists(tmp_out) or os.path.getsize(tmp_out) <= 0:
            return image_bytes
        with open(tmp_out, "rb") as f:
            out = f.read()
        if not out or len(out) > int(CONF.get("cover_upload_max_bytes") or 4 * 1024 * 1024):
            return image_bytes
        logger.warning("[COVERRESIZE] %dx→%d宽 bytes=%d->%d", w, target, len(image_bytes), len(out))
        return out
    except Exception as e:
        logger.warning("[COVERRESIZE] err=%s:%s", type(e).__name__, e)
        return image_bytes
    finally:
        # tmp_in 为空时不要退化成相对路径 ".out.jpg"，否则会误删 cwd 下的同名文件。
        if tmp_in:
            for p in (tmp_in, tmp_in + ".out.jpg"):
                try:
                    os.unlink(p)
                except OSError:
                    pass


def _probe_image_width(path: str) -> int:
    """用 ffprobe/ffmpeg 读图宽；失败返 0，由调用方决定降级。"""
    p = shutil.which("ffprobe")
    if p:
        try:
            r = subprocess.run(
                [p, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width", "-of", "default=nk=1:nw=1", path],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
            return int(str(r.stdout.decode()).strip() or 0)
        except Exception:
            return 0
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", path,
             "-f", "null", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        m = re.search(r"(\d+)x(\d+)", r.stderr.decode(errors="replace"))
        return int(m.group(1)) if m else 0
    except Exception:
        return 0


async def _fetch_kugou_playlist_cover_url(request: Request, coll_id: str) -> str:
    """用歌单 ID 回源酷狗，取歌单详情里的 pic 封面。

    [KUGOU_PLCOVER] 诊断日志：记录请求耗时、HTTP 状态、items 数量与 pic 原值，
    用于区分“接口没数据”“有数据但 pic 字段为空”两种情况。
    """
    if not coll_id:
        logger.warning("[KUGOU_PLCOVER] step6.5 detail coll_id=EMPTY")
        return ""
    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(base_url=CONF["kugou_url"], timeout=float(CONF["kugou_search_timeout"]), follow_redirects=True) as c:
            auth = kugou_source._auth_header()
            headers = {"Authorization": auth} if auth else {}
            r = await c.get("/playlist/detail", params={"ids": coll_id}, headers=headers)
            if r.status_code != 200:
                logger.warning("[KUGOU_PLCOVER] step6.5 detail NOT200 http=%s elapsed=%.2fs coll_id=%s",
                               r.status_code, time.monotonic() - t0, coll_id)
                return ""
            data = r.json()
            items = data.get("data") or []
            logger.warning("[KUGOU_PLCOVER] step6.5 detail OK status=%s error_code=%s items=%s elapsed=%.2fs coll_id=%s",
                           data.get("status"), data.get("error_code"),
                           len(items) if isinstance(items, list) else type(items).__name__,
                           time.monotonic() - t0, coll_id)
            if isinstance(items, list) and items:
                first = items[0] if isinstance(items[0], dict) else {}
                pic = str(first.get("pic") or first.get("cover") or "").strip()
                logger.warning("[KUGOU_PLCOVER] step6.5 pic name=%s pic=%s", first.get("name"), pic[:120])
                if pic:
                    return _fill_cover_size(pic, request)
                logger.warning("[KUGOU_PLCOVER] step6.5 pic EMPTY keys=%s", sorted(first.keys()))
            else:
                logger.warning("[KUGOU_PLCOVER] step6.5 detail EMPTY_DATA coll_id=%s data=%r", coll_id, data)
    except httpx.TimeoutException as e:
        logger.warning("[KUGOU_PLCOVER] step6.5 detail TIMEOUT %s elapsed=%.2fs coll_id=%s",
                       type(e).__name__, time.monotonic() - t0, coll_id)
    except Exception as e:
        logger.warning("[KUGOU_PLCOVER] step6.5 detail EXCEPTION %s:%s elapsed=%.2fs coll_id=%s",
                       type(e).__name__, e, time.monotonic() - t0, coll_id)
    return ""



async def _fetch_kugou_playlist_detail_obj(request: Request, coll_id: str) -> dict | None:
    """用歌单 ID 回源酷狗 /playlist/detail，映射为飞牛 playlist detail 对象。"""
    if not coll_id:
        return None
    coll_id = kugou_playlist_id_from_guid(coll_id)
    if not coll_id:
        return None
    try:
        async with httpx.AsyncClient(base_url=CONF["kugou_url"], timeout=float(CONF["kugou_search_timeout"]), follow_redirects=True) as c:
            auth = kugou_source._auth_header()
            headers = {"Authorization": auth} if auth else {}
            r = await c.get("/playlist/detail", params={"ids": coll_id}, headers=headers)
            if r.status_code != 200:
                logger.warning("[KUGOU_PLAYLIST_DETAIL] http=%s coll_id=%s", r.status_code, coll_id)
                return None
            data = r.json()
            items = data.get("data") or []
            if not isinstance(items, list):
                items = []
            for item in items:
                if isinstance(item, dict):
                    obj = _kugou_playlist_obj_from_detail(item, coll_id=coll_id)
                    if obj is not None:
                        return obj
            logger.warning("[KUGOU_PLAYLIST_DETAIL] EMPTY coll_id=%s", coll_id)
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST_DETAIL] error coll_id=%s err=%s", coll_id, e)
    return None

async def _fetch_kugou_artist_cover_url(request: Request, artist_id: str) -> str:
    """用歌手 ID 回源酷狗，取歌手详情里的 sizable_avatar 封面。"""
    if not artist_id:
        return ""
    try:
        async with httpx.AsyncClient(base_url=CONF["kugou_url"], timeout=float(CONF["kugou_search_timeout"]), follow_redirects=True) as c:
            auth = kugou_source._auth_header()
            headers = {"Authorization": auth} if auth else {}
            r = await c.get("/artist/detail", params={"id": artist_id}, headers=headers)
            if r.status_code != 200:
                logger.warning("[KUGOU_ARTIST_COVER] detail http=%s artist_id=%s", r.status_code, artist_id)
                return ""
            data = r.json()
            payload = data.get("data") if isinstance(data, dict) else None
            if isinstance(payload, list) and payload and isinstance(payload[0], dict):
                payload = payload[0]
            if not isinstance(payload, dict):
                return ""
            cover = str(payload.get("sizable_avatar") or payload.get("avatar") or payload.get("pic") or "").strip()
            if cover:
                return _fill_cover_size(cover, request)
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_COVER] detail error artist_id=%s err=%s", artist_id, e)
    return ""


async def _fetch_kugou_album_cover_url(request: Request, album_id: str) -> str:
    """用专辑 ID 直接调酷狗 /album/detail 取 sizable_cover。"""
    if not album_id:
        return ""
    try:
        detail = await kugou_source.get_album_detail(album_id)
    except Exception as e:
        logger.warning("[KUGOU_ALBUM_COVER] album/detail error album_id=%s err=%s", album_id, e)
        return ""
    if not detail:
        logger.warning("[KUGOU_ALBUM_COVER] album/detail empty album_id=%s", album_id)
        return ""
    cover = str(detail.get("sizable_cover") or detail.get("coverUrl") or detail.get("Image") or "").strip()
    if cover:
        return _fill_cover_size(cover, request)
    logger.warning("[KUGOU_ALBUM_COVER] no cover field album_id=%s keys=%s",
                   album_id, sorted(detail.keys()))
    return ""


# 本地歌手封面：/artist/detail 取名字 -> 酷狗 author 搜索取 Avatar。
# 本地歌手 guid 无 online: 前缀，此前落入"按曲目解析"分支（/track/metadata
# 查不到 title，几十毫秒就写空串失败缓存并透传上游），歌手头像位空白。


async def _local_artist_name_by_guid(request: Request, guid: str) -> str | None:
    """取本地歌手名字：调飞牛 /artist/detail?guid=<g> 读 data.name。

    调用方已靠 coverId 的 artist: 前缀确定性判定过实体类型，这里只负责取
    名字，不再用返回体字段（trackCount 等）判定是否歌手——歌手和专辑详情
    都可能带 trackCount，字段判定不可靠且会让无歌歌手（有详情无曲目）丢封面。
    取不到名字（非本地/接口失败/无 name）返回 None。

    注意必须用 fetch_upstream_envelope_at 指定路径：fetch_upstream_envelope
    透传当前请求路径，在 /static/cover 处理中调用它会去请求 /static/cover，
    上游返回图片流、JSON 解析失败，名字永远取不到。
    """
    if not guid or is_online_guid(guid) or is_kugou_playlist_guid(guid):
        return None
    try:
        envelope = await fetch_upstream_envelope_at(
            request, get_upstream_client(request.app),
            "/music/api/v1/artist/detail", {"guid": guid},
        )
        if isinstance(envelope, Response):
            return None
        if envelope.get("code") != 0:
            return None
        data = envelope.get("data")
        if not isinstance(data, dict):
            return None
        name = str(data.get("name") or data.get("artist") or data.get("singer") or "").strip()
        if not name:
            return None
        # 不再用 trackCount 判定是否歌手：调用方已经靠 coverId 前缀确定性
        # 判定过实体类型，这里只需取名字。trackCount<=0 的歌手（有详情无歌）
        # 也有头像，之前会被误判为"不是歌手"导致封面空白。
        return name
    except Exception as e:
        logger.warning("[LOCAL_ARTIST] detail error guid=%s err=%s", guid, e)
        return None


async def _kugou_author_avatar_by_name(name: str, page: int = 1, limit: int = 30) -> str:
    """用歌手名搜酷狗，返回歌手头像 URL。

    数据源 KuGouMusicApi /search?keywords=<歌手名>&type=author。
    精确同名优先；无精确同名时返回酷狗原始排序的第一名（可能挂到同名的
    不同歌手，宁可模糊命中也不留空白）。返回未填尺寸的原图，尺寸由调用方
    按请求参数统一替换。
    """
    kw = str(name or "").strip()
    if not kw:
        return ""
    try:
        async with kugou_source._client() as c:
            r = await c.get(
                "/search",
                params={"keywords": kw, "page": page, "pagesize": limit, "type": "author"},
            )
            if r.status_code != 200:
                logger.warning("[KUGOU_ARTIST_AVATAR] http=%s kw=%r", r.status_code, kw)
                return ""
            body = r.json()
            data = body.get("data") or {} if isinstance(body, dict) else {}
            lists = data.get("lists") or [] if isinstance(data, dict) else []
            if not isinstance(lists, list):
                return ""
    except Exception as e:
        logger.warning("[KUGOU_ARTIST_AVATAR] error kw=%r err=%s", kw, e)
        return ""

    first = ""
    for it in lists:
        if not isinstance(it, dict):
            continue
        author = str(it.get("AuthorName") or it.get("author_name") or "").strip()
        avatar = str(it.get("Avatar") or it.get("avatar") or it.get("img") or "").strip()
        if not author or not avatar:
            continue
        if author == kw:
            return avatar
        if not first:
            first = avatar
    if first:
        logger.warning("[KUGOU_ARTIST_AVATAR] no exact-name match kw=%r, using first result", kw)
    return first


async def _kugou_album_cover_url_by_name(name: str, page: int = 1, limit: int = 30) -> str:
    """用专辑名搜酷狗，返回专辑封面 URL。

    数据源 KuGouMusicApi /search?keywords=<专辑名>&type=album，返回字段 img
    是完整 240 URL（无 {size} 占位）。精确同名优先；无精确同名时返回第一名，
    宁可模糊命中也不留空白。返回未填尺寸的原图。
    """
    kw = str(name or "").strip()
    if not kw:
        return ""
    result = await kugou_source.search_albums_raw(kw, limit=limit, page=page)
    lists = result.get("lists") if isinstance(result, dict) else None
    if not isinstance(lists, list):
        return ""
    first = ""
    for it in lists:
        if not isinstance(it, dict):
            continue
        album_name = str(it.get("albumname") or it.get("album_name") or "").strip()
        img = str(it.get("img") or it.get("cover") or it.get("album_cover") or "").strip()
        if not album_name or not img:
            continue
        if album_name == kw:
            return img
        if not first:
            first = img
    if first:
        logger.warning("[KUGOU_ALBUM_COVER] no exact-name match kw=%r, using first result", kw)
    return first


async def _local_album_name_by_guid(request: Request, guid: str) -> str | None:
    """guid 若是飞牛本地专辑：返回专辑名字；取不到返回 None。"""
    if not guid or is_online_guid(guid) or is_kugou_playlist_guid(guid):
        return None
    try:
        envelope = await fetch_upstream_envelope_at(
            request, get_upstream_client(request.app),
            "/music/api/v1/album/detail", {"guid": guid},
        )
        if isinstance(envelope, Response):
            return None
        if envelope.get("code") != 0:
            return None
        data = envelope.get("data")
        if not isinstance(data, dict):
            return None
        name = str(data.get("name") or data.get("album") or data.get("albumName") or "").strip()
        return name or None
    except Exception as e:
        logger.warning("[LOCAL_ALBUM] detail error guid=%s err=%s", guid, e)
        return None


async def _resolve_local_entity_cover_url(request: Request, guid: str, kind: str) -> str:
    """本地实体（歌手/专辑）封面解析。

    coverId 带 artist:/album: 前缀时才走到这里，实体类型已确定性判定，
    不再靠返回体字段猜。链路：上游 /{kind}/detail 取名字 -> 酷狗
    /search?type={author|album} 取头像/封面。返回未填尺寸的原图，
    尺寸由调用方按本次请求的 size 统一替换。
    """
    if not guid:
        return ""
    if not CONF.get("kugou_enabled", True):
        return ""
    t0 = time.monotonic()
    if kind == "artist":
        name = await _local_artist_name_by_guid(request, guid)
        if not name:
            logger.warning("[STATIC_COVER] entity branch=local_artist no_name guid=%s elapsed=%.2fs",
                           guid, time.monotonic() - t0)
            return ""
        url = await _kugou_author_avatar_by_name(name, page=1, limit=30)
        logger.warning("[STATIC_COVER] entity branch=local_artist guid=%s name=%r avatar=%s elapsed=%.2fs",
                       guid, name, url[:80] if url else "NO", time.monotonic() - t0)
        return url
    if kind == "album":
        name = await _local_album_name_by_guid(request, guid)
        if not name:
            logger.warning("[STATIC_COVER] entity branch=local_album no_name guid=%s elapsed=%.2fs",
                           guid, time.monotonic() - t0)
            return ""
        url = await _kugou_album_cover_url_by_name(name, page=1, limit=30)
        logger.warning("[STATIC_COVER] entity branch=local_album guid=%s name=%r cover=%s elapsed=%.2fs",
                       guid, name, url[:80] if url else "NO", time.monotonic() - t0)
        return url
    return ""


async def _fetch_cover_url_by_guid(request: Request, guid: str) -> str:
    """按 GUID 取封面：在线直取在线信息，酷狗歌单取 pic，酷狗专辑查详情，本地回退到酷狗搜索。"""
    if not guid:
        return ""
    # [COVERURL] 诊断日志：step6 解析封面 URL，先记录走了哪个分支再拿结果
    if is_kugou_playlist_guid(guid):
        coll_id = kugou_playlist_id_from_guid(guid)
        if coll_id:
            t0 = time.monotonic()
            url = await _fetch_kugou_playlist_cover_url(request, coll_id)
            logger.warning("[COVERURL] step6 branch=kugou_playlist coll_id=%s got=%s elapsed=%.2fs guid=%s",
                           coll_id, "yes" if url else "NO", time.monotonic() - t0, guid)
            return url
        logger.warning("[COVERURL] step6 branch=kugou_playlist coll_id=EMPTY guid=%s", guid)
        return ""
    if isinstance(guid, str) and guid.startswith("online:kugou:album:"):
        t0 = time.monotonic()
        url = await _fetch_kugou_album_cover_url(request, guid[len("online:kugou:album:"):])
        logger.warning("[COVERURL] step6 branch=kugou_album id=%s got=%s elapsed=%.2fs",
                       guid[len("online:kugou:album:"):], "yes" if url else "NO", time.monotonic() - t0)
        return url
    if isinstance(guid, str) and guid.startswith("online:kugou:artist:"):
        t0 = time.monotonic()
        url = await _fetch_kugou_artist_cover_url(request, guid[len("online:kugou:artist:"):])
        logger.warning("[COVERURL] step6 branch=kugou_artist id=%s got=%s elapsed=%.2fs",
                       guid[len("online:kugou:artist:"):], "yes" if url else "NO", time.monotonic() - t0)
        return url
    if is_online_guid(guid):
        # 优先读 build_online_track 预填的缓存模板（列表/搜索接口自带 URL）
        cached_tpl = remembered_local_cover_url(guid)
        if cached_tpl is not None:
            url = _fill_cover_size(cached_tpl, request) if cached_tpl else ""
            logger.warning("[COVERURL] step6 branch=online CACHE_HIT guid=%s got=%s",
                           guid, "yes" if url else "NO")
            return url
        t0 = time.monotonic()
        data = await _online_info(request, guid)
        raw = str((data or {}).get("cover_url") or "")
        if raw:
            remember_local_cover_url(guid, raw)
        url = _fill_cover_size(raw, request)
        logger.warning("[COVERURL] step6 branch=online cover_url=%s filled=%s elapsed=%.2fs guid=%s",
                       raw[:80], "yes" if url else "NO", time.monotonic() - t0, guid)
        return url
    # 本地歌手/专辑封面不再走这里：coverId 带 entity: 前缀，由 static_cover
    # 主路由的 step2-entity 分支确定性处理。此处只处理裸 guid（本地曲目）。
    t0 = time.monotonic()
    url = await _resolve_local_static_cover_url(request, guid)
    logger.warning("[COVERURL] step6 branch=local got=%s elapsed=%.2fs guid=%s",
                   "yes" if url else "NO", time.monotonic() - t0, guid)
    return url


async def _resolve_local_static_cover_url(request: Request, guid: str) -> str:
    """本地 coverId=guid 的封面兜底。

    顺序：进程内缓存 → 本地同目录封面文件 → 音频标签元数据 → 搜酷狗挑同款版本取封面。
    结果（含失败）都写入进程内缓存，避免每张封面都回源 metadata + 酷狗搜索。
    """
    if not guid or is_online_guid(guid):
        return ""
    cached = remembered_local_cover_url(guid)
    if cached is not None:
        logger.warning("[STATIC_COVER] cache hit guid=%s has_url=%s", guid, bool(cached))
        return cached

    if not CONF.get("kugou_enabled", True):
        return ""

    client = get_upstream_client(request.app)
    title, artist, duration = await _local_audio_metadata(request, client, guid)

    # 上游 metadata 常拿不到标签信息，回退到本地音频文件标签与文件名
    audio_path = find_cache_file(guid)
    if (not title or not artist) and audio_path:
        tag_title, tag_artist = _tags_from_local_audio(audio_path)
        title = title or tag_title
        artist = artist or tag_artist
    if audio_path and not duration:
        try:
            from mutagen import File as MutagenFile
            audio = MutagenFile(audio_path, easy=False)
            if audio is not None:
                duration = float(getattr(audio.info, "length", 0) or 0)
        except Exception:
            pass

    logger.warning(
        "[STATIC_COVER] resolve guid=%s title=%r artist=%r duration=%s audio=%s",
        guid, title, artist, duration, audio_path,
    )
    if not (title and artist):
        remember_local_cover_url(guid, "")
        return ""

    keyword = " ".join(x for x in [title, artist] if x).strip()
    items = await _kugou_candidates(keyword, limit=10)
    if not items:
        remember_local_cover_url(guid, "")
        return ""

    scored = [
        (_kugou_item_matches_local(item, title, artist, duration), item)
        for item in items
    ]
    scored.sort(key=lambda x: x[0][:3], reverse=True)
    chosen = None
    best_key = None
    for key, item in scored:
        score, _, _, matched, diff, cand_title, cand_artist = key
        if not matched:
            continue
        # 必须真同款：时长差 ≤5s 才算版本一致，避免封面挂到别的首版本上
        if duration > 0 and diff > 5.0:
            continue
        chosen = item
        best_key = (score, diff, cand_title, cand_artist)
        break

    if chosen is None:
        top = items[0]
        cover = _cover_url_from_item(top)
        logger.warning(
            "[STATIC_COVER] no matched version, falling back to top search result guid=%s cand_title=%r cand_artist=%r cover=%s",
            guid, top.get("title"), top.get("artist"), cover[:80] if cover else "",
        )
    else:
        cover = _cover_url_from_item(chosen)
        logger.warning(
            "[STATIC_COVER] matched version guid=%s cand_title=%r cand_artist=%r dur_diff=%s cover=%s",
            guid, best_key[2], best_key[3], best_key[1], cover[:80] if cover else "",
        )

    if not cover:
        remember_local_cover_url(guid, "")
        return ""
    # 返回未替换 {size} 的原始模板，由路由层按本次请求尺寸填；缓存里也只存模板
    return cover


async def _resolve_static_cover_guid(request: Request, subpath: str) -> tuple[str, Response | None]:
    """解析封面 GUID；遇到鉴权失败直接返回错误响应。

    coverId 可能是本地实体封面前缀格式（artist:<guid> / album:<guid>），
    含 ':' 会被 URL 百分号编码。query 优先走 extract_guid（已由 Starlette
    解码），空则回退到路径形式；路径形式需手动 unquote，否则前缀格式与
    online:kugou:* 都会拿不到。
    """
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not guid and subpath:
        unquoted = unquote(subpath)
        guid = unquoted if is_online_guid(unquoted) else ""
    return guid, None


async def _fetch_cover_image_response(url: str) -> Response | None:
    """COEP 拦截 302 跨域跳转，改为服务端代理拉取图片后同源流式返回。

    磁盘缓存：cache/<sha256(url)[:32]>.cover，24h TTL，回源成功后落盘。
    同一张列表缩略图 URL 对同一歌曲恒定不变，无缓存时被下载十几次；
    缓存后只让首次请求打网络，后续全走本地，批量刷新时的并发超时消失。
    """
    t0 = time.monotonic()
    cached = _cover_disk_get(url)
    if cached is not None:
        return cached
    return await _fetch_cover_image_origin(url, t0)


async def _fetch_cover_image_origin(url: str, t0: float) -> Response | None:
    """纯网络回源：共享连接池 + connect 3s / read 8s + 超时重试一次。

    成功后写磁盘缓存；失败返回 None，由上层决定兜底。
    """
    try:
        c = await _cover_http()
        for attempt in range(2):
            try:
                cr = await c.get(url)
                break
            except httpx.TimeoutException as te:
                if attempt == 0:
                    # P0: 重试一次。日志里 21:07:22 那批同域同路径全超时，
                    # 但 21:07:26 同域一张就成功了 —— 是瞬时拥塞不是 CDN 挂。
                    await asyncio.sleep(0.3)
                    continue
                logger.warning(
                    "[COVERIMG] step7-fetch TIMEOUT %s:%s elapsed=%.2fs url=%s",
                    type(te).__name__, te, time.monotonic() - t0, url,
                )
                return None
    except httpx.TimeoutException as e:
        logger.warning(
            "[COVERIMG] step7-fetch TIMEOUT %s:%s elapsed=%.2fs url=%s",
            type(e).__name__, e, time.monotonic() - t0, url,
        )
        return None
    except Exception as e:
        logger.warning(
            "[COVERIMG] step7-fetch EXCEPTION %s:%s elapsed=%.2fs url=%s",
            type(e).__name__, e, time.monotonic() - t0, url,
        )
        return None

    if cr is None or cr.status_code != 200 or not cr.content:
        logger.warning(
            "[COVERIMG] step7-fetch NOT200 http=%s len=%s elapsed=%.2fs url=%s",
            getattr(cr, "status_code", None), len(getattr(cr, "content", b"") or b""),
            time.monotonic() - t0, url,
        )
        return None

    ct = cr.headers.get("content-type") or "image/jpeg"
    _cover_disk_put(url, cr.content)
    _cover_disk_cleanup()
    logger.warning(
        "[COVERIMG] step7-fetch http=200 ok bytes=%d ct=%s elapsed=%.2fs url=%s",
        len(cr.content), ct, time.monotonic() - t0, url,
    )
    return Response(
        content=cr.content,
        status_code=200,
        media_type=ct,
        headers={
            "Cache-Control": "public, max-age=86400",
            "Cross-Origin-Resource-Policy": "same-origin",
        },
    )


@app.get("/music/api/v1/lyric/list")
@app.get("/music/api/v1/lyric/list/{subpath:path}")
async def lyric_list(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        cached = get_stream_lyric(guid)
        if cached:
            logger.warning("[LYRIC_FALLBACK] lyric/list cache hit guid=%s len=%d", guid, len(cached))
            return JSONResponse(content=build_lyric_list_payload(guid, cached))

        client = get_upstream_client(request.app)
        payload_or_resp = await fetch_upstream_envelope(request, client)
        if isinstance(payload_or_resp, Response):
            return payload_or_resp
        payload = payload_or_resp
        headers = payload.pop("_ext_headers", {})
        title, artist, duration = _extract_local_lyric_meta(payload)
        existing = _existing_local_lyric(payload)
        if existing:
            write_lyric_cache(guid, existing)
            logger.warning("[LYRIC_FALLBACK] lyric/list existing lyric found guid=%s title=%r artist=%r len=%d", guid, title, artist, len(existing))
            return JSONResponse(content=build_lyric_list_payload(guid, existing), headers=headers or None)
        if title and artist:
            lyric_text = await fetch_local_lyric_by_keywords(title, artist, duration)
            if lyric_text:
                write_lyric_cache(guid, lyric_text, title=title, artist=artist)
                logger.warning("[LYRIC_FALLBACK] lyric/list fallback fetched guid=%s title=%r artist=%r len=%d", guid, title, artist, len(lyric_text))
                return JSONResponse(content=build_lyric_list_payload(guid, lyric_text), headers=headers or None)
        lyric_text = await fetch_local_lyric_for_guid(request, client, guid)
        if lyric_text:
            return JSONResponse(content=build_lyric_list_payload(guid, lyric_text), headers=headers or None)
        logger.warning("[LYRIC_FALLBACK] lyric/list no lyric text guid=%s title=%r artist=%r duration=%s", guid, title, artist, duration)
        return JSONResponse(content=build_lyric_list_payload(guid, ""), headers=headers or None)

    lyric_text = await resolve_online_lyric(request, guid)
    return JSONResponse(content=build_lyric_list_payload(guid, lyric_text))


@app.get("/music/api/v1/track/lyrics")
@app.get("/music/api/v1/track/lyrics/{subpath:path}")
@app.get("/music/api/v1/detail/lyrics/{subpath:path}")
async def track_lyrics(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not is_online_guid(guid):
        return await forward_upstream_with_local_lyric_fallback(request, get_upstream_client(request.app))

    lyric_text = await resolve_online_lyric(request, guid)
    if lyric_text:
        res = {"code": 0, "msg": "ok", "data": {"guid": guid, "lyric": lyric_text}}
        set_by_path(res, CONF["lyric_field"], lyric_text)
        return JSONResponse(content=res)
    return empty_ok()


@app.get("/music/api/v1/track/metadata")
@app.get("/music/api/v1/track/metadata/{subpath:path}")
@app.get("/music/api/v1/track/audio-info")
async def track_metadata(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = extract_guid(request, subpath if is_online_guid(subpath) else None)
    if not str(guid or "").startswith(_KUGOU_TRACK_GUID_PREFIX):
        # 本地曲目：透传后补 data.track.coverId（优先官方 coverId，未换到则用 guid）。
        # 上传与回写由 static_cover 在拿到封面 bytes 时触发，此处不重复回源。
        return await forward_upstream_with_local_lyric_fallback(
            request, get_upstream_client(request.app), local_cover_guid=guid
        )

    return await _online_track_metadata_response(
        request, get_upstream_client(request.app), guid
    )


@app.get("/music/api/v1/search/playlist")
@app.get("/music/api/v1/search/playlist/{subpath:path}")
async def search_playlist(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/search/playlist：酷狗专题歌单搜索；空关键词走飞牛上游。

    飞牛请求形如 /music/api/v1/search/playlist?q=%E6%B5%8B%E8%AF%95&page=1&size=24。
    数据源：KuGouMusicApi /search?keywords=<kw>&page=&pagesize=&type=special。

    响应结构对齐飞牛原生 /search/playlist（{"code":0,"data":{"list":[...],"total":n}}），
    playlist 项字段：guid/name/coverId/createdAt/updatedAt/trackCount/score。
    本地与酷狗结果合并，官方在前、酷狗在后。
    """
    # 酷狗歌单上限 480（不是 500）：按 500 算余数末页会得到第 10 页
    # from=450,size=50 → 500>480 越界返回空，450~479 这 30 条整段丢失。
    # 与 /search/track 同上限，复用 kugou_search_limit。
    _pl_cap = int(CONF.get("kugou_search_limit") or 480)
    return await merged_search_meta(
        request, fetch_kugou_playlist_search, tag="playlist", cap=_pl_cap
    )

@app.api_route("/music/api/v1/static/cover", methods=["GET", "HEAD"])
@app.api_route("/music/api/v1/static/cover/{subpath:path}", methods=["GET", "HEAD"])
async def static_cover(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    # 代理上传换到的官方 coverId（track_<hash> / artist_<hash> / album_<hash> /
    # playlist_<hash>）已回写飞牛数据库，后续封面请求必须直接透传上游拿官方封面，
    # 不能用它当本地 guid 去搜酷狗（会拿假 guid 搜不到、白回源）。
    _probe_guid = extract_guid(request, subpath if is_online_guid(subpath) else None) or unquote(subpath or "")
    if _probe_guid and _probe_guid.startswith(("track_", "artist_", "album_", "playlist_")):
        logger.warning("[COVERDB] step0-official rid=%s coverId=%s -> upstream", uuid4().hex[:8], _probe_guid[:60])
        return await forward_to_upstream(request, get_upstream_client(request.app))
    # [COVCDB] 封面链路诊断日志。同一个 rid 串起一次请求的所有步骤。
    # 排查完后整体删除即可（搜索 COVCDB / COVERURL / COVERIMG / COVERFALLBACK）。
    rid = uuid4().hex[:8]
    t_all = time.monotonic()
    logger.warning("[COVCDB] step0-req rid=%s path=%s query=%s", rid, request.url.path, dict(request.query_params))
    guid, auth_resp = await _resolve_static_cover_guid(request, subpath)
    if auth_resp is not None:
        logger.warning("[COVCDB] step1-auth rid=%s AUTH_FAILED", rid)
        return auth_resp
    if not guid:
        logger.warning("[COVCDB] step1-guid rid=%s GUID_EMPTY -> upstream", rid)
        return await forward_to_upstream(request, get_upstream_client(request.app))
    logger.warning("[COVCDB] step1-guid rid=%s guid=%s is_online=%s is_kugou_playlist=%s",
                   rid, guid, is_online_guid(guid), is_kugou_playlist_guid(guid))

    # 本地实体封面（artist:<guid> / album:<guid>）必须先于 sidecar 与本地曲目
    # 分支判定：实体 guid 与本地曲目 guid 都是 32 位 hex，同构，一旦漏到
    # 下面会用音频文件目录去找歌手头像 / 专辑封面。前缀是确定性标记。
    if is_local_artist_cover_id(guid) or is_local_album_cover_id(guid):
        entity_guid = (local_artist_guid_from_cover_id(guid)
                       if is_local_artist_cover_id(guid)
                       else local_album_guid_from_cover_id(guid))
        entity_kind = "artist" if is_local_artist_cover_id(guid) else "album"
        logger.warning("[COVCDB] step2-entity rid=%s ENTITY_%s entity_guid=%s",
                       rid, entity_kind.upper(), entity_guid)
        entity_url = await _resolve_local_entity_cover_url(request, entity_guid, kind=entity_kind)
        if not entity_url:
            logger.warning("[COVCDB] step2-entity rid=%s ENTITY_%s NO_URL elapsed=%.2fs -> upstream",
                           rid, entity_kind.upper(), time.monotonic() - t_all)
            return await forward_to_upstream(request, get_upstream_client(request.app))
        # 返回未填尺寸的原图，缓存模板后再按本次请求的 size 填（歌手图
        # /uploadpic/<p>/<N>/ 与 album/{size} 两种模板都会同步替换）。
        remember_local_cover_url(guid, entity_url)
        entity_url = _fill_cover_size(entity_url, request)
        logger.warning("[COVCDB] step4-url rid=%s url=%s size=%s elapsed=%.2fs",
                       entity_url[:100], request.query_params.get("size"), time.monotonic() - t_all)
        response = await _fetch_cover_image_response(entity_url)
        if response is not None:
            logger.warning("[COVCDB] step7-ok rid=%s bytes=%d total=%.2fs",
                           rid, len(response.body), time.monotonic() - t_all)
            return response
        logger.warning("[COVCDB] step7-fail rid=%s NO_IMAGE url=%s total=%.2fs -> upstream",
                       rid, entity_url[:100], time.monotonic() - t_all)
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # 本地曲目若同目录已有封面文件，直接同源返回，不必回源 metadata 与酷狗搜索
    if not is_online_guid(guid) and not is_kugou_playlist_guid(guid):
        sidecar = _local_sidecar_art_response(guid)
        if sidecar is not None:
            # 仅本地曲目触发上传换官方 coverId；函数内部已检查上游
            # track.coverId 是否为空，已有封面时不会产生任何写入。
            # sidecar 是本地音频同目录的静态文件，size 参数对它不生效；
            # 磁盘上存在 160px 这类小图，所以上传前先按 cover_upload_size 缩放。
            asyncio.ensure_future(_trigger_local_cover_upload(
                request, request.app, guid, None,
                fetch=lambda b=sidecar.body: _resize_cover_to_upload_size(b)))
            logger.warning("[COVCDB] step2-sidecar rid=%s HIT guid=%s bytes=%d",
                           rid, guid, len(sidecar.body))
            return sidecar

    # 本地曲库的 coverId 就是本地 guid（无 online: / playlist: 前缀）。
    # 之前这里一律透传上游，把本地封面兜底写成了死代码；改为先查进程内缓存再走兜底解析。
    cached_tpl = remembered_local_cover_url(guid)
    if cached_tpl is not None:
        cover = _fill_cover_size(cached_tpl, request) if cached_tpl else ""
        if cover:
            logger.warning("[COVCDB] step3-cache rid=%s HIT url=%s elapsed=%.2fs",
                           rid, cover[:90], time.monotonic() - t_all)
        else:
            logger.warning("[COVCDB] step3-cache rid=%s EMPTY_URL -> upstream", rid)
            return await forward_to_upstream(request, get_upstream_client(request.app))
    else:
        cover = await _fetch_cover_url_by_guid(request, guid)
        if cover and not is_online_guid(guid) and not is_kugou_playlist_guid(guid):
            remember_local_cover_url(guid, cover)
            cover = _fill_cover_size(cover, request)
    if not cover:
        logger.warning("[COVCDB] step5-nourl rid=%s NO_URL guid=%s is_online=%s is_kugou_playlist=%s elapsed=%.2fs",
                       rid, guid, is_online_guid(guid), is_kugou_playlist_guid(guid), time.monotonic() - t_all)
        if is_online_guid(guid) or is_kugou_playlist_guid(guid):
            logger.warning("[COVCDB] step6-fallback rid=%s -> fallback(online/kugou_playlist)", rid)
            return await _fetch_cover_fallback_response()
        # 本地封面解析失败则透传上游，尽量拿到飞牛自己扫描到的封面
        logger.warning("[COVCDB] step6-upstream rid=%s -> upstream(local)", rid)
        return await forward_to_upstream(request, get_upstream_client(request.app))
    # 歌单封面模板带 {size} 占位，回源前必须替换成具体尺寸
    if is_kugou_playlist_guid(guid):
        cover = _fill_cover_size(cover, request)
    logger.warning("[COVCDB] step4-url rid=%s url=%s size=%s elapsed=%.2fs",
                   rid, cover[:100], request.query_params.get("size"), time.monotonic() - t_all)
    response = await _fetch_cover_image_response(cover)
    if response is not None:
        # 只有本地曲目（无 online:/歌单前缀）才触发；实体封面走上面
        # step2-entity 分支，不会到这里。
        if not is_online_guid(guid) and not is_kugou_playlist_guid(guid):
            # 前端请求的 size 通常只有 160/240，拿那张小图去换 coverId
            # 会把缩略图写进曲库。这里把「1600 尺寸 URL 抓取器」交给后台任务，
            # 由它在上传前自己拉大图；本请求仍立刻返回已有的小图，不增首屏延迟。
            up_url = _fill_cover_size_for_upload(cover, request)
            if up_url != cover:
                async def _upload_bytes(u=up_url):
                    _r = await _fetch_cover_image_response(u)
                    return _r.body if _r is not None else b""
                asyncio.ensure_future(_trigger_local_cover_upload(
                    request, request.app, guid, None, fetch=_upload_bytes))
            else:
                asyncio.ensure_future(
                    _trigger_local_cover_upload(request, request.app, guid, response.body))
        logger.warning("[COVCDB] step7-ok rid=%s bytes=%d total=%.2fs",
                       rid, len(response.body), time.monotonic() - t_all)
        return response
    logger.warning("[COVCDB] step7-fail rid=%s NO_IMAGE url=%s total=%.2fs -> fallback/upstream",
                   rid, cover[:100], time.monotonic() - t_all)
    if is_online_guid(guid) or is_kugou_playlist_guid(guid):
        logger.warning("[COVCDB] step8-fallback rid=%s -> fallback(online/kugou_playlist)", rid)
        return await _fetch_cover_fallback_response()
    logger.warning("[COVCDB] step8-upstream rid=%s -> upstream(local)", rid)
    return await forward_to_upstream(request, get_upstream_client(request.app))


# === online favorites ===

_FAV_LOCK = asyncio.Lock()
_FAV_IMPORT_LIMIT = 1000
_FAV_LIST_PAGE_SIZE_DEFAULT = 100
_FAV_LIST_PAGE_SIZE_MAX = 200
_KUGOU_TRACK_GUID_PREFIX = "online:kugou:"


def sanitize_user_guid(guid: str | None) -> str:
    """过滤文件名合法字符 [A-Za-z0-9-_]，非法字符替换为 _；为空则返回 'shared'。"""
    raw = str(guid or "").strip()
    safe = re.sub(r"[^A-Za-z0-9\-_]", "_", raw)
    return safe or "shared"


def user_fav_path(user_guid: str) -> str:
    # 兜底也必须是持久目录：_HOME 是安装目录，覆盖安装会连收藏一起清掉。
    fav_dir = CONF.get("fav_dir") or os.path.join(_PKG_HOME_DIR, "online_favorites")
    safe_name = sanitize_user_guid(user_guid)
    return os.path.join(fav_dir, f"{safe_name}.json")


def _favorite_track_guid_from_body(body: Any) -> str:
    """飞牛前端发 trackGuid（小写 uid）；兼容历史 trackGUID / guid。"""
    if not isinstance(body, dict):
        return ""
    for key in ("trackGuid", "trackGUID", "guid"):
        value = body.get(key)
        text = str(value or "").strip()
        if text:
            return text
    return ""


def _favorite_track_hash(guid: str | None) -> str:
    """online:kugou:<hash> -> 小写 hash；判重唯一标准。"""
    text = str(guid or "").strip()
    if not text.startswith(_KUGOU_TRACK_GUID_PREFIX):
        return ""
    return text[len(_KUGOU_TRACK_GUID_PREFIX):].strip().lower()


def _favorite_item_guid(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    guid = str(item.get("guid") or "").strip()
    if guid:
        return guid
    track = item.get("track")
    if isinstance(track, dict):
        return str(track.get("guid") or "").strip()
    return ""


def _favorite_item_hash(item: Any) -> str:
    return _favorite_track_hash(_favorite_item_guid(item))


def _favorite_created_at(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _favorite_corrupt_path(path: str) -> str:
    stamp = time.time_ns()
    candidate = f"{path}.corrupt-{stamp}"
    while os.path.exists(candidate):
        stamp += 1
        candidate = f"{path}.corrupt-{stamp}"
    return candidate


def load_online_favorites(user_guid: str) -> list[dict]:
    """读取收藏；任何异常都在本函数内消化，坏文件留备份后返回空列表。"""
    path = ""
    try:
        path = user_fav_path(user_guid)
        if not os.path.exists(path):
            return []
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            items = data["items"]
        elif isinstance(data, list):
            items = data
        else:
            raise ValueError(f"unexpected root type: {type(data).__name__}")
        if not all(isinstance(item, dict) for item in items):
            raise ValueError("items contains non-object entry")
        return items
    except Exception as e:
        logger.warning(
            "[ONLINE_FAVORITES] 读取失败，已隔离 file=%s user=%s error=%s: %s",
            path or "<unknown>", user_guid, type(e).__name__, e,
        )
        if path:
            try:
                if os.path.exists(path):
                    os.replace(path, _favorite_corrupt_path(path))
            except Exception as rename_error:  # noqa: BLE001
                logger.warning(
                    "[ONLINE_FAVORITES] 隔离坏文件失败 file=%s error=%s: %s",
                    path, type(rename_error).__name__, rename_error,
                )
    return []


def save_online_favorites(user_guid: str, items: list[dict]) -> bool:
    path = user_fav_path(user_guid)
    parent = os.path.dirname(path) or "."
    part_path = ""
    try:
        os.makedirs(parent, exist_ok=True)
        fd, part_path = tempfile.mkstemp(
            prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=parent,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"items": items}, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(part_path, path)
        part_path = ""
        return True
    except Exception as e:
        logger.warning("Failed to save online favorites for %s to %s: %s", user_guid, path, e)
        if part_path and os.path.exists(part_path):
            try:
                os.remove(part_path)
            except Exception:
                pass
        return False


def build_favorite_track_obj(guid: str, info: dict | None = None, created_at: int | None = None) -> dict:
    raw_info = dict(info or {})
    raw_info.setdefault("id", song_id_from_online_guid(guid))
    raw_info.setdefault("source", source_from_online_guid(guid))
    vo = build_online_track(raw_info)

    now = int(time.time())
    ts = created_at or now

    vo_artists = vo.get("artists")
    artists_list: list[dict] = []
    if isinstance(vo_artists, list):
        for raw_artist in vo_artists:
            if not isinstance(raw_artist, dict):
                continue
            artist_name = str(raw_artist.get("name") or "").strip()
            if not artist_name:
                continue
            artist_guid = str(raw_artist.get("guid") or f"{guid}:artist").strip()
            artists_list.append({
                "guid": artist_guid,
                "name": artist_name,
                "coverId": raw_artist.get("coverId") or artist_guid,
                "createdAt": ts,
                "updatedAt": ts,
            })
    if not artists_list:
        artists_list = [{
            "guid": f"{guid}:artist",
            "name": "未知歌手",
            "coverId": f"{guid}:artist",
            "createdAt": ts,
            "updatedAt": ts,
        }]

    vo_album = vo.get("album") if isinstance(vo.get("album"), dict) else {}
    album_name = vo_album.get("name") or ""
    release_date = vo_album.get("releaseDate")
    if not isinstance(release_date, str):
        release_date = ""
    vo_year = vo.get("year")
    year = vo_year if isinstance(vo_year, int) else None
    album_obj = {
        "guid": f"{guid}:album",
        "name": album_name,
        "coverId": guid,
        "releaseDate": release_date,
        "barcode": "",
        "createdAt": ts,
        "updatedAt": ts,
    }

    audio_spec = vo.get("audioSpec") or {}

    return {
        "guid": guid,
        "title": vo.get("title") or "",
        "duration": int(vo.get("duration") or 0),
        "isFavorite": True,
        "isCue": False,
        "genres": [],
        "artists": artists_list,
        "album": album_obj,
        "audioSpec": audio_spec,
        "accessStatus": 0,
        "coverId": guid,
        "year": year,
        "discNo": 1,
        "trackNo": 1,
        "isrc": "",
        "createdAt": ts,
        "updatedAt": ts,
    }


def _favorite_artist_objs(raw_artists: Any, track_guid: str, ts: int) -> tuple[list[dict], bool]:
    """把收藏里的 artists 归一成前端可渲染对象；返回 (列表, 是否有补齐)。"""
    artists: list[dict] = []
    repaired = False
    if not isinstance(raw_artists, list):
        return artists, True
    for idx, raw_artist in enumerate(raw_artists):
        if not isinstance(raw_artist, dict):
            repaired = True
            continue
        name = str(raw_artist.get("name") or "").strip()
        if not name:
            repaired = True
            continue
        artist_guid = str(raw_artist.get("guid") or "").strip()
        if not artist_guid:
            artist_guid = f"{track_guid}:artist:{idx + 1}"
            repaired = True
        cover_id = str(raw_artist.get("coverId") or "").strip()
        if not cover_id:
            cover_id = artist_guid
            repaired = True
        artists.append({
            "guid": artist_guid,
            "name": name,
            "coverId": cover_id,
            "createdAt": _favorite_created_at(raw_artist.get("createdAt")) or ts,
            "updatedAt": _favorite_created_at(raw_artist.get("updatedAt")) or ts,
        })
    return artists, repaired


def _repair_online_favorite_track(raw_track: Any, fallback_guid: str = "", created_at: Any = 0) -> dict | None:
    """返回前自检在线收藏条目；缺字段就地补默认值，避免一条脏数据拖白整页。"""
    track = dict(raw_track) if isinstance(raw_track, dict) else {}
    repaired: set[str] = set()
    ts = _favorite_created_at(created_at) or int(time.time())

    guid = str(track.get("guid") or fallback_guid or "").strip()
    if not guid:
        return None
    if track.get("guid") != guid:
        track["guid"] = guid
        repaired.add("guid")

    title = str(track.get("title") or "").strip()
    if not title:
        title = "未知歌曲"
        repaired.add("title")
    track["title"] = title

    raw_duration = track.get("duration")
    try:
        duration = int(float(raw_duration or 0))
    except (TypeError, ValueError):
        duration = 0
        repaired.add("duration")
    else:
        if raw_duration in (None, ""):
            repaired.add("duration")
    track["duration"] = duration

    artists, artists_repaired = _favorite_artist_objs(track.get("artists"), guid, ts)
    if not artists:
        artists = [{
            "guid": f"{guid}:artist",
            "name": "未知歌手",
            "coverId": f"{guid}:artist",
            "createdAt": ts,
            "updatedAt": ts,
        }]
        artists_repaired = True
    if artists_repaired:
        repaired.add("artists")
    track["artists"] = artists

    if track.get("year") == 0:
        track["year"] = None
        repaired.add("year")

    album = track.get("album")
    if not isinstance(album, dict):
        album = {
            "guid": f"{guid}:album",
            "name": "未知专辑",
            "coverId": guid,
            "releaseDate": "",
            "barcode": "",
            "createdAt": ts,
            "updatedAt": ts,
        }
        repaired.add("album")
    else:
        album = dict(album)
        if not str(album.get("name") or "").strip():
            album["name"] = "未知专辑"
            repaired.add("album")
        if not str(album.get("guid") or "").strip():
            album["guid"] = f"{guid}:album"
            repaired.add("album")
        if not str(album.get("coverId") or "").strip():
            album["coverId"] = guid
            repaired.add("album")
        if not isinstance(album.get("releaseDate"), str):
            album["releaseDate"] = ""
            repaired.add("album.releaseDate")
        if "artists" in album:
            album.pop("artists", None)
            repaired.add("album.artists")
    track["album"] = album

    if repaired:
        logger.warning(
            "[ONLINE_FAVORITES] 收藏条目自检补齐 guid=%s fields=%s",
            guid, ",".join(sorted(repaired)),
        )
    return track


def _find_online_favorite_item(items: list[dict], guid: str) -> dict | None:
    """按 guid 精确匹配收藏条目；大小写不敏感，不做任何跨用户缓存。"""
    target = str(guid or "").strip().lower()
    if not target:
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        item_guid = _favorite_item_guid(item)
        if item_guid and item_guid.strip().lower() == target:
            return item
    return None


def _metadata_fallback_track(guid: str) -> dict:
    """metadata 兜底 track：字段齐全、可渲染，但明确标记未收藏。"""
    now = int(time.time())
    artist_guid = f"{guid}:artist"
    album_guid = f"{guid}:album"
    return {
        "guid": guid,
        "title": "未知歌曲",
        "duration": 0,
        "isFavorite": False,
        "isCue": False,
        "genres": [],
        "artists": [{
            "guid": artist_guid,
            "name": "未知歌手",
            "coverId": artist_guid,
            "createdAt": now,
            "updatedAt": now,
        }],
        "album": {
            "guid": album_guid,
            "name": "未知专辑",
            "coverId": guid,
            "releaseDate": "",
            "barcode": "",
            "createdAt": now,
            "updatedAt": now,
        },
        "audioSpec": {},
        "accessStatus": 0,
        "coverId": guid,
        "year": None,
        "discNo": 1,
        "trackNo": 1,
        "isrc": "",
        "createdAt": now,
        "updatedAt": now,
    }


def _metadata_track_from_favorite(item: dict, guid: str) -> dict:
    """收藏条目 -> 已修复的 track；命中时 isFavorite 恒为 true。"""
    item_guid = _favorite_item_guid(item) or guid
    created_at = item.get("createdAt")
    raw_track = item.get("track")
    track = None
    if isinstance(raw_track, dict):
        track = _repair_online_favorite_track(
            raw_track, fallback_guid=item_guid, created_at=created_at
        )
    if track is None:
        track = _repair_online_favorite_track(
            {"guid": item_guid}, fallback_guid=item_guid, created_at=created_at
        )
    if track is None:
        track = _metadata_fallback_track(item_guid)
    track["isFavorite"] = True
    return track


async def _online_track_metadata_response(
    request: Request, client: httpx.AsyncClient, guid: str
) -> Response:
    """在线 track metadata：收藏命中返回真实 isFavorite，任何异常走兜底。"""
    try:
        is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, client)
        if not is_authed and auth_resp is not None:
            return auth_resp

        items = load_online_favorites(user_guid)
        item = _find_online_favorite_item(items, guid)
        if item is not None:
            track = _metadata_track_from_favorite(item, guid)
            hit = 1
        else:
            info = await _online_info(request, guid)
            if not info:
                raise RuntimeError("online metadata unavailable")
            track = build_favorite_track_obj(guid, info)
            track["isFavorite"] = False
            hit = 0
    except Exception as e:  # noqa: BLE001
        logger.warning(
            "[ONLINE_FAVORITES] metadata fallback g=%s err=%s: %s",
            guid, type(e).__name__, e,
        )
        return JSONResponse(content={
            "code": 0,
            "msg": "",
            "data": {"track": _metadata_fallback_track(guid), "audioSpec": {}},
        })

    audio_spec = track.get("audioSpec")
    if not isinstance(audio_spec, dict):
        audio_spec = {}
    track["audioSpec"] = audio_spec
    logger.info(
        "[ONLINE_FAVORITES] metadata user=%s g=%s hit=%d",
        sanitize_user_guid(user_guid)[:8], _favorite_track_hash(guid)[:8], hit,
    )
    return JSONResponse(content={
        "code": 0,
        "msg": "",
        "data": {"track": track, "audioSpec": audio_spec},
    })


def _resolve_online_favorite_user(user_key: str) -> str:
    """完整 user.guid 或唯一用户名 -> user.guid；8 位 short guid 不会命中。"""
    raw = str(user_key or "").strip()
    if not raw:
        return ""
    rows = _user_table_rows()
    for row in rows:
        if str(row.get("guid") or "").strip() == raw:
            return raw
    matches = [row for row in rows if str(row.get("name") or "").strip() == raw]
    if len(matches) == 1:
        return str(matches[0].get("guid") or "").strip()
    return ""


async def _resolve_online_favorite_playlist(playlist_id: str) -> dict | None:
    target = str(playlist_id or "").strip()
    if not target:
        return None
    for bundle in await fetch_kugou_user_playlist_bundles():
        if not isinstance(bundle, dict):
            continue
        guid = str(bundle.get("guid") or "")
        if is_kugou_feed_guid(guid):
            continue
        if kugou_playlist_id_from_guid(guid) == target:
            return bundle
    return None


def _online_favorite_import_limit(value: Any) -> int | None:
    if value in (None, ""):
        return _FAV_IMPORT_LIMIT
    try:
        limit = int(value)
    except (TypeError, ValueError):
        return None
    if limit < 1 or limit > _FAV_IMPORT_LIMIT:
        return None
    return limit


def _favorite_raw_track(item: Any) -> dict:
    """歌单原始 item -> 收藏构造输入；只从 hash/guid 取唯一标识，绝不靠标题。"""
    if not isinstance(item, dict):
        return {}
    raw = kugou_source.track_item_to_raw(item) if item.get("hash") else {}
    if not raw:
        candidate = str(item.get("guid") or item.get("id") or "").strip()
        track_hash = ""
        if candidate.startswith(_KUGOU_TRACK_GUID_PREFIX):
            track_hash = candidate[len(_KUGOU_TRACK_GUID_PREFIX):].strip()
        elif candidate.startswith("kugou:"):
            track_hash = candidate[len("kugou:"):].strip()
        if not track_hash:
            return {}
        raw = dict(item)
        raw["hash"] = track_hash
        raw["id"] = f"kugou:{track_hash}"
        raw["source"] = "kugou"

    for src, dst in (
        ("title", "title"), ("name", "title"), ("artist", "artist"),
        ("album", "album"), ("artists", "artists"),
        ("SingerName", "SingerName"), ("singer_name", "singer_name"),
        ("Singers", "Singers"), ("singers", "singers"),
        ("singerinfo", "singerinfo"), ("singername", "singername"),
        ("author_name", "author_name"), ("singer", "singer"),
        ("duration", "duration_s"), ("duration_s", "duration_s"),
    ):
        if not raw.get(dst) and item.get(src) not in (None, ""):
            raw[dst] = item.get(src)
    return raw


def _online_favorites_json_body(body: Any) -> dict | None:
    return body if isinstance(body, dict) else None


def _online_favorites_error(code: str, message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"status": "error", "code": code, "message": message},
        status_code=status_code,
    )


async def _probe_upstream_auth(request: Request, client: httpx.AsyncClient) -> tuple[bool, str, Response | None]:
    """向上游探测用户是否已登录。复用当前请求 headers。
    返回 (is_authed, user_guid, error_response)。
    """
    headers = copy_incoming_headers(request)
    try:
        probe_req = client.build_request("GET", "/music/api/v1/user/me", headers=headers)
        probe_resp = await client.send(probe_req)
        resp_headers = filter_headers(probe_resp.headers, exclude_keys={"content-length", "content-encoding"})

        if probe_resp.status_code == 401:
            return False, "", Response(
                content=probe_resp.content,
                status_code=401,
                headers=resp_headers,
                media_type=probe_resp.headers.get("content-type"),
            )

        if probe_resp.status_code == 200:
            try:
                probe_json = probe_resp.json()
                if isinstance(probe_json, dict) and probe_json.get("code") == 99999:
                    return False, "", JSONResponse(
                        content=probe_json,
                        status_code=200,
                        headers=resp_headers,
                    )
                if isinstance(probe_json, dict) and probe_json.get("code") == 0:
                    data = probe_json.get("data")
                    if isinstance(data, dict) and data.get("guid"):
                        return True, str(data["guid"]), None
                    logger.warning("user/me response missing data.guid, falling back to 'shared': %s", probe_json)
                    return True, "shared", None
            except Exception as e:
                logger.warning("Failed to parse user/me json response: %s", e)
                return True, "shared", None
            return True, "shared", None

        # 其他非 200/401 状态码，上游异常
        return True, "shared", None
    except Exception as e:
        logger.warning("Upstream auth probe failed: %s", e)
        # 探测异常时保守放行
        return True, "shared", None


# ===================== 歌单可见性（F-03） =====================
# 背景：底层是同一个酷狗账号，飞牛多个本地用户看到的却是同一批歌单。
# F-03 按「飞牛本地用户」过滤「我的歌单」。
#
# 设计要点（评审定过的，别改）：
#   1. 配置独立成 playlist_map.json，不塞 .env（JSON 塞进 KEY=VALUE 会互相踩）
#   2. 权限 0640 root:AppUsers —— 里面只有歌单 ID，不敏感，且要让复核方读得到
#   3. 判定顺序 用户名 → guid → default（飞牛允许改用户名，只认名字迟早失效）
#   4. 配置为空 = 不过滤，且**不触发任何上游请求**（零影响 + 零开销快路径）
#   5. JSON 损坏时**保留上次有效配置**（既不全放行也不全拦截）
#   6. 被屏蔽时返回**同构空数据**（不是 404、不是 null），别让播放器报错

_PLAYLIST_MAP_FILENAME = "playlist_map.json"
_PLAYLIST_MODES = ("whitelist", "blacklist", "all")
def _pm_empty() -> dict:
    """每次返回全新结构。别用模块级常量 dict(_X) 浅拷 —— users 会被共享，
    谁改了空配置的 users 就污染了"空"的定义。"""
    return {"users": {}, "default": {"mode": "all", "ids": frozenset()}}
# mtime 热加载缓存：checked 是"上次 stat 的时刻"，1 秒内不重复 stat（省 syscall）
_PM_CACHE: dict = {"mtime": None, "data": None, "checked": 0.0}
_PM_STAT_TTL = 1.0
# catalog 缓存与验收计数器。计数器只在 filter_playlist_bundles 入口自增，
# stats 接口只读，不参与任何过滤判定。
_PM_CATALOG_CACHE: dict = {"ts": 0.0, "data": None}
_PM_CATALOG_TTL = 60.0
_PM_FILTER_CALLS = 0


class _PMWriteError(Exception):
    def __init__(self, message: str, status_code: int = 400, code: str = "invalid_payload"):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


def _pm_brief_rule(rule: dict) -> dict:
    return {"mode": rule.get("mode") or "all", "ids": sorted(rule.get("ids") or [])}


def _pm_same_origin(request: Request) -> bool:
    """没有 Origin/Referer 的命令行请求放行；带了就必须与 Host 同源。"""
    host = str(request.headers.get("host") or "").strip().lower()
    if not host:
        return True
    for header in ("origin", "referer"):
        raw = str(request.headers.get(header) or "").strip()
        if not raw:
            continue
        if raw.lower() == "null":
            return False
        try:
            netloc = urlparse(raw).netloc.lower()
        except Exception:  # noqa: BLE001
            return False
        if not netloc or netloc != host:
            return False
    return True


async def _pm_parse_save_payload(request: Request) -> dict:
    ctype = (request.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    raw = await request.body()
    if ctype == "application/json":
        try:
            payload = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception as e:  # noqa: BLE001
            raise _PMWriteError(f"JSON 解析失败：{e}", 400, "bad_json") from e
        if not isinstance(payload, dict):
            raise _PMWriteError("请求体必须是 JSON 对象", 400, "bad_json")
        return payload
    if ctype not in ("", "application/x-www-form-urlencoded"):
        raise _PMWriteError("只接受 JSON 或表单请求", 415, "unsupported_content_type")

    try:
        q = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
    except Exception as e:  # noqa: BLE001
        raise _PMWriteError(f"表单解析失败：{e}", 400, "bad_form") from e

    def one(*keys: str) -> str | None:
        for key in keys:
            vals = q.get(key)
            if vals:
                return vals[0]
        return None

    def ids_value() -> list:
        vals = q.get("ids") or q.get("ids[]") or []
        if len(vals) > 1:
            return vals
        if not vals:
            return []
        text = str(vals[0]).strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                return parsed if isinstance(parsed, list) else [parsed]
            except Exception:  # noqa: BLE001
                pass
        return [x for x in text.split(",") if x.strip()]

    default_blob = one("default")
    default_mode = one("default_mode", "default[mode]")
    default_ids_raw = q.get("default_ids") or q.get("default_ids[]") or q.get("default[ids]")
    if default_blob is not None or default_mode is not None or default_ids_raw:
        default: dict = {}
        if default_blob:
            try:
                parsed = json.loads(default_blob)
            except Exception as e:  # noqa: BLE001
                raise _PMWriteError(f"default 表单字段不是合法 JSON：{e}", 400, "bad_form") from e
            if not isinstance(parsed, dict):
                raise _PMWriteError("default 表单字段必须是对象", 400, "bad_form")
            default.update(parsed)
        if default_mode is not None:
            default["mode"] = default_mode
        if default_ids_raw:
            default["ids"] = default_ids_raw if len(default_ids_raw) > 1 else ids_value_from_raw(default_ids_raw[0])
        return {"default": default}

    payload = {}
    user_key = one("user_key")
    mode = one("mode")
    if user_key is not None:
        payload["user_key"] = user_key
    if mode is not None:
        payload["mode"] = mode
    payload["ids"] = ids_value()
    return payload


def ids_value_from_raw(raw: Any) -> list:
    text = str(raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            parsed = json.loads(text)
            return parsed if isinstance(parsed, list) else [parsed]
        except Exception:  # noqa: BLE001
            pass
    return [x for x in text.split(",") if x.strip()]


def _pm_user_rows_for_write() -> list[dict]:
    rows = _user_table_rows()
    if not rows:
        raise _PMWriteError("读不到飞牛用户表（music.db），已拒绝写入", 409, "user_table_unavailable")
    return rows


def _pm_resolve_user_key(user_key: Any) -> str:
    key = str(user_key or "").strip()
    if not key:
        raise _PMWriteError("user_key 不能为空", 400, "invalid_user")
    rows = _pm_user_rows_for_write()
    if any(str(r.get("guid") or "") == key for r in rows):
        return key
    matches = [r for r in rows if str(r.get("name") or "") == key]
    if len(matches) == 1:
        return key
    if len(matches) > 1:
        raise _PMWriteError("用户名不唯一，请改用完整 guid", 400, "ambiguous_user")
    raise _PMWriteError("找不到该用户；请使用完整 guid 或唯一的用户名", 400, "unknown_user")


def _pm_read_config_for_write(path: str) -> dict:
    if not os.path.exists(path):
        return _pm_empty()
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning("[PLAYLIST_MAP] 写前解析 %s 失败：%s；已拒绝写入", path, e)
        raise _PMWriteError(
            f"现有 playlist_map.json 解析失败（{e}），已拒绝写入",
            409,
            "existing_config_invalid",
        ) from e
    norm = _pm_normalize(raw)
    if norm is None:
        logger.warning("[PLAYLIST_MAP] 写前检查 %s 结构不可用；已拒绝写入", path)
        raise _PMWriteError("现有 playlist_map.json 结构不可用，已拒绝写入",
                            409, "existing_config_invalid")
    return norm


def _pm_write_config_atomic(path: str, cfg: dict) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    data = {
        "users": {k: _pm_brief_rule(v) for k, v in (cfg.get("users") or {}).items()},
        "default": _pm_brief_rule(cfg.get("default") or {"mode": "all", "ids": frozenset()}),
    }
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".playlist_map.", suffix=".tmp")
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            os.chown(tmp_path, 0, 0)
        os.replace(tmp_path, path)
        tmp_path = ""
    except Exception as e:  # noqa: BLE001
        logger.warning("[PLAYLIST_MAP] 写入 %s 失败：%s", path, e)
        raise _PMWriteError(f"写入 playlist_map.json 失败：{e}", 500, "write_failed") from e
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _pm_apply_save_payload(payload: dict) -> None:
    if "default" in payload:
        if "user_key" in payload:
            raise _PMWriteError("default 与 user_key 不能同时提交", 400, "invalid_payload")
        rule = _pm_norm_rule(payload.get("default"), "request.default")
        if rule is None:
            raise _PMWriteError("default 规则不合法", 400, "invalid_rule")
        path = playlist_map_path()
        cfg = _pm_read_config_for_write(path)
        cfg["default"] = rule
        _pm_write_config_atomic(path, cfg)
    else:
        if "user_key" not in payload:
            raise _PMWriteError("缺少 user_key 或 default", 400, "invalid_payload")
        rule = _pm_norm_rule(
            {"mode": payload.get("mode"), "ids": payload.get("ids")},
            "request.user",
        )
        if rule is None:
            raise _PMWriteError("用户规则不合法", 400, "invalid_rule")
        user_key = _pm_resolve_user_key(payload.get("user_key"))
        path = playlist_map_path()
        cfg = _pm_read_config_for_write(path)
        users = cfg.get("users") or {}
        rows = _user_table_rows()
        canonical_guid = next(
            (str(r.get("guid") or "") for r in rows if str(r.get("guid") or "") == user_key),
            "",
        )
        if not canonical_guid:
            canonical_guid = next(
                (str(r.get("guid") or "") for r in rows if str(r.get("name") or "") == user_key),
                "",
            )
        canonical_name = next(
            (str(r.get("name") or "") for r in rows if str(r.get("guid") or "") == canonical_guid),
            "",
        )
        for alias in {canonical_guid, canonical_name, user_key}:
            if alias:
                users.pop(alias, None)
        users[user_key] = rule
        cfg["users"] = users
        _pm_write_config_atomic(path, cfg)

    _PM_CACHE.update({"mtime": None, "data": None, "checked": 0.0})
    _PM_CATALOG_CACHE.update({"ts": 0.0, "data": None, "key": ""})


def playlist_map_path() -> str:
    """与 .env 同目录 —— 都在 @appconf/<app>/，随配置目录一起被备份/迁移。"""
    return str(_ENV_FILE.parent / _PLAYLIST_MAP_FILENAME)


def _pm_norm_rule(raw: Any, where: str) -> dict | None:
    """校验单条规则。返回 None = 该条无效（跳过它，其余配置照常生效）。"""
    if not isinstance(raw, dict):
        logger.warning("[PLAYLIST_MAP] %s 不是对象，忽略该项", where)
        return None
    mode = str(raw.get("mode") or "all").strip().lower()
    if mode not in _PLAYLIST_MODES:
        logger.warning("[PLAYLIST_MAP] %s 的 mode=%r 非法（只接受 %s），忽略该项",
                       where, mode, "/".join(_PLAYLIST_MODES))
        return None
    ids: set[str] = set()
    ids_raw = raw.get("ids")
    if ids_raw is not None:
        if not isinstance(ids_raw, list):
            logger.warning("[PLAYLIST_MAP] %s 的 ids 不是数组，按空处理", where)
        else:
            for x in ids_raw:
                s = str(x).strip()   # global_collection_id 是字符串、listid 是数字，混用必踩
                if s:
                    ids.add(s)
    if mode == "whitelist" and not ids:
        # 配了 whitelist 却忘写 ids：按"配置无效"处理（放行）。
        # 不能静默屏蔽全部 —— 那会让用户以为"歌单全没了"却查不出原因。
        logger.warning("[PLAYLIST_MAP] %s 的 mode=whitelist 但 ids 为空，按无效配置处理（不过滤）",
                       where)
        return None
    # blacklist + 空 ids = 什么都不屏蔽。这是**有效**配置（等价 all），
    # 不能判无效回落 default —— 那样会让"我不想屏蔽任何东西"的人被 default 管住。
    return {"mode": mode, "ids": frozenset(ids)}


def _pm_normalize(raw: Any) -> dict | None:
    """归一成 {"users": {key: rule}, "default": rule}。
    返回 None = 结构整体不可用（调用方保留上次有效配置）。"""
    if not isinstance(raw, dict):
        logger.warning("[PLAYLIST_MAP] 顶层不是对象，配置不可用")
        return None
    users_raw = raw.get("users", {})
    if users_raw is None:
        users_raw = {}
    if not isinstance(users_raw, dict):
        logger.warning("[PLAYLIST_MAP] users 不是对象，配置不可用")
        return None
    users: dict[str, dict] = {}
    for k, v in users_raw.items():
        key = str(k).strip()
        if not key:
            continue
        rule = _pm_norm_rule(v, f"users[{key}]")
        if rule is not None:
            users[key] = rule
    default = _pm_norm_rule(raw.get("default") or {"mode": "all"}, "default") \
        or {"mode": "all", "ids": frozenset()}
    return {"users": users, "default": default}


def load_playlist_map() -> dict:
    """读 playlist_map.json，按 mtime 热加载。

    损坏（语法错 / 结构不可用）时**保留上次有效配置**；首次就损坏 ⇒ 空配置（= 不过滤），
    因为那时没有任何"上次有效"可退。
    """
    path = playlist_map_path()
    now = time.time()
    if _PM_CACHE["data"] is not None and now - float(_PM_CACHE["checked"] or 0) < _PM_STAT_TTL:
        return _PM_CACHE["data"]
    _PM_CACHE["checked"] = now

    try:
        st = os.stat(path)
    except OSError:
        # 文件缺失 = 撤销配置 ⇒ 必须与"重启后无配置"一致：回退为空（不过滤）。
        # 与"文件损坏"要区分：损坏时保留上次有效（见 _keep_last），那是保守例外。
        if (_PM_CACHE["data"] or {}).get("users"):
            logger.warning("[PLAYLIST_MAP] %s 已消失，回退为空配置（原 %d 条规则不再生效，将不过滤）",
                           path, len(_PM_CACHE["data"]["users"]))
        _PM_CACHE["mtime"] = None
        _PM_CACHE["data"] = _pm_empty()
        return _PM_CACHE["data"]

    if _PM_CACHE["mtime"] == st.st_mtime_ns and _PM_CACHE["data"] is not None:
        return _PM_CACHE["data"]

    def _keep_last(reason: str) -> dict:
        logger.warning("[PLAYLIST_MAP] %s：%s；沿用上次有效配置", path, reason)
        # 记住本次 mtime，避免同一个坏文件被每个请求重复解析+刷日志
        _PM_CACHE["mtime"] = st.st_mtime_ns
        if _PM_CACHE["data"] is None:
            _PM_CACHE["data"] = _pm_empty()
        return _PM_CACHE["data"]

    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except Exception as e:
        return _keep_last(f"解析失败（{e}）")

    norm = _pm_normalize(raw)
    if norm is None:
        return _keep_last("结构不可用")

    _PM_CACHE["mtime"] = st.st_mtime_ns
    _PM_CACHE["data"] = norm
    logger.info("[PLAYLIST_MAP] 已加载 %d 条用户规则（default=%s）",
                len(norm["users"]), norm["default"]["mode"])
    return norm


def playlist_map_active() -> bool:
    """有没有任何会改变结果的规则。False ⇒ 所有入口走原有逻辑，零额外请求。

    注意不能只看 users：**只配 default（不配 users）也是有效配置**，
    这时所有用户都该受 default 约束。早期只判 users 会让 default 静默失效。
    """
    cfg = load_playlist_map()
    if cfg.get("users"):
        return True
    default = cfg.get("default") or {}
    return default.get("mode", "all") != "all"


_GUID_NAME_CACHE: dict = {"ts": 0.0, "map": {}}
_GUID_NAME_TTL = 60.0


def _user_table_map() -> dict[str, str]:
    """music.db 的 user 表：guid → 用户名。读不到返回空（调用方回退用 guid 当键）。"""
    now = time.time()
    if now - float(_GUID_NAME_CACHE["ts"] or 0) < _GUID_NAME_TTL:
        return _GUID_NAME_CACHE["map"]
    out: dict[str, str] = {}
    db = str(CONF.get("music_db") or "")
    if db and os.path.exists(db):
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                # 列名不硬编码：飞牛升级可能改 schema。guid 列是唯一必须的。
                # 名字列**按优先级排成一组**一起读，取第一个非空值 —— 只挑"存在的
                # 那一列"不够：某些版本 name 存在但留空，实际显示名在 name_latin_full。
                cols = [str(d[1]) for d in con.execute("PRAGMA table_info(user)").fetchall()]
                if not cols:
                    raise RuntimeError("user 表不存在")
                low = {c.lower(): c for c in cols}
                guid_col = low.get("guid")
                name_cols = [
                    low[k] for k in (
                        "name", "username", "nickname", "displayname", "nick",
                        "name_latin_full",     # name 为空时的兜底
                        "name_latin",
                    )
                    if k in low
                ]
                if not guid_col or not name_cols:
                    raise RuntimeError(f"user 表列名不符预期（有 {cols}）")
                sel = ", ".join([guid_col] + name_cols)
                rows = con.execute(f"SELECT {sel} FROM user").fetchall()
            finally:
                con.close()
            for row in rows:
                g = str(row[0] or "").strip()
                if not g:
                    continue
                for v in row[1:]:
                    nm = str(v or "").strip()
                    if nm:
                        out[g] = nm
                        break
        except Exception as e:
            # 读库失败不能让整个功能挂掉 —— 只是匹配退化到 guid
            logger.warning("[PLAYLIST_MAP] 读 music.db user 表失败（退化用 guid 当键）：%s", e)
    _GUID_NAME_CACHE["ts"] = now
    _GUID_NAME_CACHE["map"] = out
    return out


def _user_table_rows() -> list[dict]:
    """music.db 的 user 表：返回 [{guid, name}]，列名自适应，guid 列必需。"""
    db = str(CONF.get("music_db") or "")
    if not db or not os.path.exists(db):
        return []
    out: list[dict] = []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            cols = [str(d[1]) for d in con.execute("PRAGMA table_info(user)").fetchall()]
            if not cols:
                raise RuntimeError("user 表不存在")
            low = {c.lower(): c for c in cols}
            guid_col = low.get("guid")
            name_cols = [
                low[k] for k in (
                    "name", "username", "nickname", "displayname", "nick",
                    "name_latin_full", "name_latin",
                )
                if k in low
            ]
            if not guid_col or not name_cols:
                raise RuntimeError(f"user 表列名不符预期（有 {cols}）")
            sel = ", ".join([guid_col] + name_cols)
            rows = con.execute(f"SELECT {sel} FROM user").fetchall()
        finally:
            con.close()
        seen: set[str] = set()
        for row in rows:
            guid = str(row[0] or "").strip()
            if not guid or guid in seen:
                continue
            seen.add(guid)
            name = ""
            for value in row[1:]:
                text = str(value or "").strip()
                if text:
                    name = text
                    break
            out.append({"guid": guid, "name": name})
    except Exception as e:  # noqa: BLE001
        logger.warning("[PLAYLIST_MAP] 枚举 music.db user 表失败：%s", e)
    return out


_UC_CACHE: dict[str, tuple[str, str, float]] = {}
_UC_TTL = 300.0        # 命中后 5 分钟
_UC_TTL_NEG = 60.0     # 未登录也缓存，别让扫描/后台任务每次都打 /user/me
_UC_MAX = 128


def _auth_fingerprint(request: Request) -> str:
    """仅作内存缓存键。**绝不写进日志**（里面含 token 片段）。"""
    parts = []
    for k, v in request.headers.items():
        lk = k.lower()
        if lk in ("authorization", "cookie", "x-trim-music-temp-token"):
            parts.append(f"{lk}={v}")
    if not parts:
        c = getattr(request, "client", None)
        parts.append(f"peer={getattr(c, 'host', '') if c else ''}")
    return hashlib.sha256("\x1f".join(parts).encode("utf-8", "ignore")).hexdigest()[:16]


async def resolve_playlist_user(request: Request, client: httpx.AsyncClient) -> tuple[str, str]:
    """返回 (飞牛用户 guid, 用户名)。未登录 / 探测失败 ⇒ ("", "")，由调用方走 default。"""
    key = _auth_fingerprint(request)
    now = time.time()
    hit = _UC_CACHE.get(key)
    if hit and hit[2] > now:
        return hit[0], hit[1]
    try:
        is_authed, guid, _auth_resp = await _probe_upstream_auth(request, client)
    except Exception as e:
        logger.warning("[PLAYLIST_MAP] 用户探测异常（按未登录处理）：%s", e)
        is_authed, guid = False, ""
    if not is_authed or not guid or guid == "shared":
        _UC_CACHE[key] = ("", "", now + _UC_TTL_NEG)
        return "", ""
    name = _user_table_map().get(guid, "")
    _UC_CACHE[key] = (guid, name, now + _UC_TTL)
    if len(_UC_CACHE) > _UC_MAX:
        for k in [k for k, v in _UC_CACHE.items() if v[2] <= now]:
            _UC_CACHE.pop(k, None)
        if len(_UC_CACHE) > _UC_MAX:
            _UC_CACHE.clear()
    return guid, name


def playlist_rule_for(guid: str, name: str) -> tuple[dict, str]:
    """按 用户名 → guid → default 取规则，返回 (rule, 命中标识)。"""
    cfg = load_playlist_map()
    users = cfg.get("users") or {}
    if name and name in users:
        return users[name], f"user:{name}"
    if guid and guid in users:
        return users[guid], f"guid:{guid[:8]}…"
    return cfg.get("default") or {"mode": "all", "ids": frozenset()}, "default"


def playlist_allow(rule: dict, playlist_id: str) -> bool:
    mode = rule.get("mode", "all")
    ids = rule.get("ids") or frozenset()
    pid = str(playlist_id or "").strip()
    if mode == "whitelist":
        return pid in ids
    if mode == "blacklist":
        return pid not in ids
    return True


def filter_playlist_bundles(bundles: list[dict], guid: str, name: str) -> list[dict]:
    """只过滤酷狗来源的歌单（injected）；官方本地歌单不经过这里。顺序不变。"""
    global _PM_FILTER_CALLS
    _PM_FILTER_CALLS += 1
    if not playlist_map_active():
        return bundles
    rule, hit = playlist_rule_for(guid, name)
    if rule.get("mode", "all") == "all":
        return bundles
    kept: list[dict] = []
    dropped: list[str] = []
    bad_guid: list[str] = []
    feed_kept = 0
    playlist_total = 0
    for b in bundles:
        raw_guid = str(b.get("guid") or "")
        # F-01 虚拟歌单（每日推荐/排行榜/精选）**不参与歌单映射**。
        # 它们不是"用户歌单"，没有 kugou playlist id 可言 —— 实测
        # kugou_playlist_id_from_guid("online:kugou:feed:daily") 返回空串，
        # 空串在 whitelist 里必然不被允许，会让整组虚拟歌单被误删。
        # 想关掉它们用开关 FNMUSIC_FEED=0，不是往白名单里加 feed guid。
        if is_kugou_feed_guid(raw_guid):
            kept.append(b)
            feed_kept += 1
            continue
        playlist_total += 1
        pid = kugou_playlist_id_from_guid(raw_guid)
        if not pid:
            # 解析不出 id = 上游给了脏数据。单独记，绝不许混进 drop=（那是 pid 列表）
            bad_guid.append(raw_guid)
            logger.warning("[PLAYLIST_MAP] 歌单 guid 无法解析出 id（上游脏数据？）guid=%r", raw_guid)
        if playlist_allow(rule, pid):
            kept.append(b)
        elif pid:
            dropped.append(pid)
    if dropped or bad_guid or feed_kept:
        # 这行是以后排查的唯一线索，别删。字段约定（可机器切分）：
        #   filtered <被删数>/<参与判定的歌单数>  —— 分母**不含** feed，别让人误读成"过滤了 feed"
        #   drop=      只放真正的 pid，不含 guid、不含空串
        #   feed=      放行的虚拟歌单条数；total= 传入总条数
        #   drop_badguid= 仅在解析不出 pid 时出现（附加字段，正常情况没有）
        logger.info("[PLAYLIST_MAP] filtered %d/%d rule=%s mode=%s drop=%s feed=%d total=%d%s",
                    len(dropped), playlist_total, hit, rule.get("mode"),
                    ",".join(dropped[:6]), feed_kept, len(bundles),
                    (" drop_badguid=" + ",".join(bad_guid[:6])) if bad_guid else "")
    return kept


def playlist_blocked_detail_payload() -> dict:
    """被屏蔽歌单的 detail 响应：**与正常响应同构**，只把 data 置空。

    不用 404、不用 null —— 播放器拿到 null/404 会弹错，拿到 {} 只是"空歌单"。
    ⚠️ 最终形状已按真机实测确定，改动前先看 README「歌单映射」一节。
    """
    return {"code": 0, "msg": "ok", "data": {}}


@app.post("/music/api/v1/favorite-track/create")
async def favorite_track_create(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = _favorite_track_guid_from_body(body)

    if not is_online_guid(guid):
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    now = int(time.time())
    info = await _online_info(request, guid)
    if not info:
        cached_lyric = read_lyric_cache(guid)
        title = ""
        artist = ""
        cached_media = find_cache_file(guid)
        if cached_media:
            base = os.path.splitext(os.path.basename(cached_media))[0]
            if " - " in base:
                artist, title = base.split(" - ", 1)
            else:
                title = base
        info = {
            "id": song_id_from_online_guid(guid),
            "source": source_from_online_guid(guid),
            "title": title,
            "artist": artist,
            "lyric": cached_lyric,
        }

    track_obj = build_favorite_track_obj(guid, info, created_at=now)

    saved = False
    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            guid_hash = _favorite_track_hash(guid)
            idx = next((
                i for i, it in enumerate(items)
                if (_favorite_item_hash(it) and _favorite_item_hash(it) == guid_hash)
                or (not guid_hash and _favorite_item_guid(it) == guid)
            ), None)
            if idx is not None:
                # 幂等更新
                items[idx]["track"] = track_obj
            else:
                items.append({
                    "guid": guid,
                    "createdAt": now,
                    "track": track_obj,
                })
            saved = save_online_favorites(user_guid, items)
        except Exception as e:
            logger.warning("Error updating online favorites for user %s: %s", user_guid, e)

    if not saved:
        return JSONResponse(
            content={"code": 500, "msg": "收藏保存失败", "data": None},
            status_code=500,
        )
    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.post("/music/api/v1/favorite-track/delete")
async def favorite_track_delete(request: Request):
    upstream_client = get_upstream_client(request.app)
    try:
        body = await request.json()
    except Exception:
        body = {}

    guid = _favorite_track_guid_from_body(body)

    if not is_online_guid(guid):
        return await forward_to_upstream(request, upstream_client)

    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    removed = False
    saved = True
    async with _FAV_LOCK:
        try:
            items = load_online_favorites(user_guid)
            guid_hash = _favorite_track_hash(guid)
            def _same(item: dict) -> bool:
                if guid_hash:
                    return bool(_favorite_item_hash(item)) and _favorite_item_hash(item) == guid_hash
                return _favorite_item_guid(item) == guid
            kept = [it for it in items if not _same(it)]
            removed = len(kept) != len(items)
            if removed:
                saved = save_online_favorites(user_guid, kept)
        except Exception as e:
            logger.warning("Error deleting from online favorites for user %s: %s", user_guid, e)

    if removed and not saved:
        return JSONResponse(
            content={"code": 500, "msg": "收藏保存失败", "data": None},
            status_code=500,
        )
    return JSONResponse(content={"code": 0, "msg": "", "data": None})


@app.get("/music/api/v1/favorite-track/list")
async def favorite_track_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    upstream_client = get_upstream_client(request.app)

    page = _read_int(request.query_params.get("page"), 1)
    if page < 1:
        page = 1
    size = _read_int(request.query_params.get("size"), _FAV_LIST_PAGE_SIZE_DEFAULT)
    if size < 1:
        size = _FAV_LIST_PAGE_SIZE_DEFAULT
    if size > _FAV_LIST_PAGE_SIZE_MAX:
        size = _FAV_LIST_PAGE_SIZE_MAX

    upstream_params = [
        (k, v) for k, v in request.query_params.multi_items()
        if k not in ("page", "size")
    ]
    url_path = request.url.path
    if upstream_params:
        url_path = f"{url_path}?{urlencode(upstream_params)}"
    headers = copy_incoming_headers(request)

    req = upstream_client.build_request("GET", url_path, headers=headers)
    upstream_resp = await upstream_client.send(req)
    resp_headers = filter_headers(upstream_resp.headers, exclude_keys={"content-length", "content-encoding"})

    if upstream_resp.status_code != 200:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    try:
        upstream_json = upstream_resp.json()
    except Exception:
        return Response(
            content=upstream_resp.content,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=upstream_resp.headers.get("content-type"),
        )

    if not isinstance(upstream_json, dict) or upstream_json.get("code") != 0:
        return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)

    # 探测当前用户身份
    is_authed, user_guid, auth_resp = await _probe_upstream_auth(request, upstream_client)
    if not is_authed and auth_resp is not None:
        return auth_resp

    # 成功获取官方列表，合并本地在线收藏
    data = upstream_json.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        upstream_json["data"] = data

    official_list = data.get("list")
    if not isinstance(official_list, list):
        official_list = []
        data["list"] = official_list

    # 飞牛音乐前端收藏列表依赖 isFavorite=True 状态判断，遍历补齐官方列表中可能缺失的字段
    for item in official_list:
        if isinstance(item, dict):
            item["isFavorite"] = True

    official_total = data.get("total")
    if not isinstance(official_total, int):
        official_total = len(official_list)

    async with _FAV_LOCK:
        try:
            fav_items = load_online_favorites(user_guid)
        except Exception as e:
            logger.warning("Error reading online favorites for list for user %s: %s", user_guid, e)
            fav_items = []

    # 按 createdAt 倒序
    fav_items_sorted = sorted(fav_items, key=lambda x: x.get("createdAt", 0), reverse=True)
    online_tracks = []
    for it in fav_items_sorted:
        t = it.get("track")
        g = _favorite_item_guid(it)
        item_created_at = it.get("createdAt")
        try:
            if isinstance(t, dict):
                candidate = t
            elif g:
                candidate = build_favorite_track_obj(g, created_at=item_created_at)
            else:
                logger.warning("[ONLINE_FAVORITES] 收藏条目缺少 guid，已跳过列表渲染")
                continue
            checked = _repair_online_favorite_track(candidate, fallback_guid=g, created_at=item_created_at)
            if checked is None:
                logger.warning("[ONLINE_FAVORITES] 收藏条目缺少 guid，已跳过列表渲染")
                continue
            checked["isFavorite"] = True
            favorite_at = _favorite_created_at(item_created_at) or _favorite_created_at(checked.get("createdAt"))
            checked["createdAt"] = favorite_at
            checked["favoriteAt"] = favorite_at
            online_tracks.append(checked)
        except Exception as e:  # noqa: BLE001
            logger.warning("[ONLINE_FAVORITES] 收藏条目自检失败 guid=%s err=%s", g, e)

    merged = official_list + online_tracks
    total = official_total + len(online_tracks)
    start = (page - 1) * size
    data["list"] = merged[start:start + size]
    data["total"] = total

    logger.info(
        "[ONLINE_FAVORITES] list user=%s official=%d online=%d page=%d size=%d out=%d total=%d",
        sanitize_user_guid(user_guid)[:8], len(official_list), len(online_tracks),
        page, size, len(data["list"]), total,
    )

    return JSONResponse(content=upstream_json, status_code=upstream_resp.status_code, headers=resp_headers)


@app.post("/_ext/online_favorites/import")
async def ext_online_favorites_import(request: Request):
    if not _pm_same_origin(request):
        return JSONResponse(
            {"status": "error", "code": "cross_site_rejected",
             "message": "拒绝跨站来源的写入请求"},
            status_code=403,
        )
    try:
        body = await request.json()
    except Exception:
        body = None
    payload = _online_favorites_json_body(body)
    if payload is None:
        return _online_favorites_error("invalid_payload", "请求体必须是 JSON 对象")

    user_key = str(payload.get("user_key") or "").strip()
    playlist_id = str(payload.get("playlist_id") or "").strip()
    if not user_key or not playlist_id:
        return _online_favorites_error("invalid_payload", "user_key 与 playlist_id 不能为空")

    user_guid = _resolve_online_favorite_user(user_key)
    if not user_guid:
        return _online_favorites_error("unknown_user", "未知用户（请使用完整 guid 或唯一用户名）")

    bundle = await _resolve_online_favorite_playlist(playlist_id)
    if bundle is None:
        return _online_favorites_error("unknown_playlist", "未知歌单")

    limit = _online_favorite_import_limit(payload.get("limit"))
    if limit is None:
        return _online_favorites_error(
            "invalid_limit", f"limit 必须在 1 到 {_FAV_IMPORT_LIMIT} 之间",
        )

    try:
        tracks_payload = await fetch_kugou_playlist_tracks_full(request.app, bundle.get("guid") or "")
    except Exception as e:  # noqa: BLE001
        logger.warning("[ONLINE_FAVORITES] 拉取歌单失败 playlist=%s err=%s", playlist_id, e)
        return _online_favorites_error("playlist_fetch_failed", "拉取歌单失败，请稍后重试", 502)

    tracks_payload = tracks_payload if isinstance(tracks_payload, dict) else {}
    raw_items = tracks_payload.get("items")
    if not isinstance(raw_items, list):
        raw_items = []
    try:
        declared_total = int(tracks_payload.get("total") or 0)
    except (TypeError, ValueError):
        declared_total = 0
    total = max(declared_total, len(raw_items))
    if total > limit:
        return _online_favorites_error(
            "too_many_tracks",
            f"歌单共 {total} 首，单次最多导入 {limit} 首，请分批导入",
        )

    source = f"playlist:{playlist_id}"
    imported = skipped = 0
    failed = max(0, total - len(raw_items))
    async with _FAV_LOCK:
        items = load_online_favorites(user_guid)
        seen_hashes = {_favorite_item_hash(it) for it in items if _favorite_item_hash(it)}
        max_created = max((_favorite_created_at(it.get("createdAt")) for it in items), default=0)
        next_created = max(int(time.time()), max_created + 1)
        new_items: list[dict] = []

        for raw_item in raw_items:
            try:
                raw = _favorite_raw_track(raw_item)
                track_hash = str(raw.get("hash") or "").strip()
                if not track_hash:
                    failed += 1
                    logger.warning("[ONLINE_FAVORITES] 跳过无 hash 曲目 playlist=%s", playlist_id)
                    continue
                norm_hash = track_hash.lower()
                if norm_hash in seen_hashes:
                    skipped += 1
                    continue

                guid = f"{_KUGOU_TRACK_GUID_PREFIX}{track_hash}"
                raw["createdAt"] = next_created
                raw["updatedAt"] = next_created
                track_obj = build_favorite_track_obj(guid, raw, created_at=next_created)
                new_items.append({
                    "guid": guid,
                    "source": source,
                    "createdAt": next_created,
                    "track": track_obj,
                })
                seen_hashes.add(norm_hash)
                imported += 1
                next_created += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                logger.warning("[ONLINE_FAVORITES] 构造收藏失败 playlist=%s err=%s", playlist_id, e)

        if new_items and not save_online_favorites(user_guid, items + new_items):
            return _online_favorites_error("save_failed", "收藏保存失败", 500)

    return JSONResponse({
        "status": "ok",
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "total": total,
    })


@app.get("/_ext/online_favorites")
async def ext_online_favorites_list(request: Request):
    if not _pm_same_origin(request):
        return JSONResponse(
            {"status": "error", "code": "cross_site_rejected",
             "message": "拒绝跨站来源的读取请求"},
            status_code=403,
        )
    user_key = str(request.query_params.get("user_key") or "").strip()
    user_guid = _resolve_online_favorite_user(user_key)
    if not user_guid:
        return _online_favorites_error("unknown_user", "未知用户（请使用完整 guid 或唯一用户名）")
    async with _FAV_LOCK:
        items = load_online_favorites(user_guid)
    return JSONResponse({
        "status": "ok",
        "user_key": user_guid,
        "items": items,
        "total": len(items),
    })


@app.delete("/_ext/online_favorites/import")
async def ext_online_favorites_import_undo(request: Request):
    if not _pm_same_origin(request):
        return JSONResponse(
            {"status": "error", "code": "cross_site_rejected",
             "message": "拒绝跨站来源的写入请求"},
            status_code=403,
        )
    try:
        body = await request.json()
    except Exception:
        body = None
    payload = _online_favorites_json_body(body)
    if payload is None:
        return _online_favorites_error("invalid_payload", "请求体必须是 JSON 对象")
    user_key = str(payload.get("user_key") or "").strip()
    playlist_id = str(payload.get("playlist_id") or "").strip()
    if not user_key or not playlist_id:
        return _online_favorites_error("invalid_payload", "user_key 与 playlist_id 不能为空")
    user_guid = _resolve_online_favorite_user(user_key)
    if not user_guid:
        return _online_favorites_error("unknown_user", "未知用户（请使用完整 guid 或唯一用户名）")

    source = f"playlist:{playlist_id}"
    removed = 0
    async with _FAV_LOCK:
        items = load_online_favorites(user_guid)
        kept = [it for it in items if it.get("source") != source]
        removed = len(items) - len(kept)
        if removed and not save_online_favorites(user_guid, kept):
            return _online_favorites_error("save_failed", "收藏保存失败", 500)
    return JSONResponse({"status": "ok", "removed": removed})


@app.post("/app/fnmusic_kugou_pro/_ext/online_favorites/import")
async def ext_online_favorites_import_gateway(request: Request):
    return await ext_online_favorites_import(request)


@app.get("/app/fnmusic_kugou_pro/_ext/online_favorites")
async def ext_online_favorites_list_gateway(request: Request):
    return await ext_online_favorites_list(request)


@app.delete("/app/fnmusic_kugou_pro/_ext/online_favorites/import")
async def ext_online_favorites_import_undo_gateway(request: Request):
    return await ext_online_favorites_import_undo(request)


# === 歌手 / 专辑详情列表 ===


@app.get("/music/api/v1/album/artist-detail/list")
@app.get("/music/api/v1/album/artist-detail/list/{subpath:path}")
async def album_artist_detail_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/album/artist-detail/list：酷狗歌手作品聚合为飞牛专辑列表。"""
    artist_guid = str(request.query_params.get("artistGUID") or request.query_params.get("artistGuid") or request.query_params.get("artist_id") or request.query_params.get("artistId") or "").strip()
    try:
        page = max(1, int(request.query_params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    # size=-1 是客户端「一次拿全」的信号：int(-1 or 60) 会拿到 -1（Python 中
    # -1 为 truthy），再走 max(1,...) 就退化成 1，导致歌手专辑页永远只看到 1 条。
    # 改用 _resolve_kugou_size 显式识别；size=-1 时按全量 pagesize 拉取
    # （/artist/albums pagesize=500 实测可一次吐完，无上限拦截）。
    size = _resolve_kugou_size(request.query_params.get("size"), default=60)
    if size < 0:
        size = _KUGOU_FULL_PAGESIZE
    if not artist_guid:
        return JSONResponse(content={"code": 400, "msg": "artistGUID required", "data": None})
    kugou_payload = await fetch_kugou_artist_album_list(request.app, artist_guid, page=page, size=size)
    if isinstance(kugou_payload, dict):
        return JSONResponse(content=kugou_payload, status_code=200)
    return await forward_to_upstream(request, get_upstream_client(request.app))


@app.get("/music/api/v1/artist/detail")
@app.get("/music/api/v1/artist/detail/{subpath:path}")
async def artist_detail(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/artist/detail：酷狗歌手详情；非酷狗 GUID 走飞牛上游。

    非酷狗 GUID（飞牛原生本地歌手）转上游后补 coverId：上游对无头像的
    本地歌手表 coverId=null，前端歌手详情页头像位空白；用歌手自身 guid
    兜底，与 list 类接口补法一致。酷狗分支由 fetch_kugou_artist_detail
    自行填 coverId=guid，不需补。
    """
    artist_guid = str(request.query_params.get("guid") or request.query_params.get("GUID") or "").strip()
    if not artist_guid:
        return JSONResponse(content={"code": 400, "msg": "guid required", "data": None})
    parsed_artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if artist_kind != "kugou_artist":
        envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        fill_detail_cover_id(envelope, kind="artist")
        return JSONResponse(content=envelope, headers=headers)
    kugou_payload = await fetch_kugou_artist_detail(request.app, artist_guid)
    if isinstance(kugou_payload, dict):
        return JSONResponse(content=kugou_payload, status_code=200)


@app.get("/music/api/v1/artist/list")
@app.get("/music/api/v1/artist/list/{subpath:path}")
async def artist_list(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/artist/list：本地歌手列表；转上游后补空 coverId 为 artist:<guid>。

    上游对无头像的本地歌手表 coverId=null，前端歌手列表卡片头像位空白。
    补成裸 guid 不够——歌手实体 guid 与曲目 guid 同构（32 位 hex），
    /static/cover 会按曲目链路解析，必须带 artist: 前缀才走 step2-entity。
    酷狗歌手列表走 /search/artist，不经本路由。
    """
    envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)
    fill_artist_list_cover_ids(envelope)
    return JSONResponse(content=envelope, headers=headers)


@app.get("/music/api/v1/album/list")
@app.get("/music/api/v1/album/list/{subpath:path}")
async def album_list(request: Request, subpath: str = ""):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/album/list：本地专辑列表；转上游后补空 coverId 为 album:<guid>。

    与 artist/list 同构：上游对无封面的本地专辑标 coverId=null，前端专辑
    列表卡片封面位空白。必须带 album: 前缀，裸 guid 会走曲目链路。
    酷狗专辑列表走 /search/album，不经本路由。
    """
    envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)
    fill_album_list_cover_ids(envelope)
    return JSONResponse(content=envelope, headers=headers)


@app.get("/music/api/v1/album/detail")
@app.get("/music/api/v1/album/detail/{subpath:path}")
async def album_detail(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/album/detail：酷狗专辑详情；非酷狗 GUID 走飞牛上游。

    飞牛请求形如
    /music/api/v1/album/detail?guid=online%3Akugou%3Aalbum%3A36547917
    （guid 里 %3A 即 ':'）。返回结构与飞牛原生 /album/detail 一致。
    """
    album_guid = str(
        request.query_params.get("guid")
        or request.query_params.get("GUID")
        or request.query_params.get("albumGuid")
        or ""
    ).strip()
    if not album_guid:
        return JSONResponse(content={"code": 400, "msg": "guid required", "data": None})
    kugou_payload = await fetch_kugou_album_detail(request.app, album_guid)
    if isinstance(kugou_payload, dict):
        return JSONResponse(content=kugou_payload, status_code=200)
    # 本地专辑：转上游后补 coverId。歌手详情同样处理（artist_detail）。
    # 本地专辑无封面时上游标 coverId=null，专辑详情页封面位空白；补为
    # album:<guid> 前缀格式，封面路由才能把它与同构的本地曲目 guid 区分开。
    envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)
    fill_detail_cover_id(envelope, kind="album")
    return JSONResponse(content=envelope, headers=headers)


@app.get("/music/api/v1/track/album-detail/list")
@app.get("/music/api/v1/track/album-detail/list/{subpath:path}")
async def track_album_detail_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/track/album-detail/list：酷狗专辑歌曲列表；非酷狗 GUID 走飞牛上游。

    参数映射参考 /track/artist-detail/list 与 /track/playlist-detail/list：
    page/size + albumGUID，返回 {"code":0,"data":{"list":[...],"total":n}}，
    track 项结构与 build_online_track 一致。
    """
    album_guid = str(
        request.query_params.get("albumGUID")
        or request.query_params.get("albumGuid")
        or request.query_params.get("album_id")
        or request.query_params.get("albumId")
        or request.query_params.get("guid")
        or ""
    ).strip()
    if not album_guid:
        return JSONResponse(content={"code": 400, "msg": "albumGUID required", "data": None})
    if not album_guid.startswith("online:kugou:album:"):
        # 本地专辑：同上，转上游后把空的 coverId 兜底为歌曲自身 guid。
        envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        fill_local_track_list_cover_ids(envelope)
        return JSONResponse(content=envelope, headers=headers)
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    # size=-1 同 artist-detail/list：客户端表示「一次拿全」。
    # 酷狗 /album/songs pagesize 硬上限 50，超过返 errmsg="invalid param" 空结果，
    # 所以全量路径按 50 条/页翻页补齐，而不是把 size 直接截断成 50 单页。
    size = _resolve_kugou_size(request.query_params.get("size"), default=50)
    if size < 0:
        payload = await fetch_kugou_album_tracks_full(request.app, album_guid)
    else:
        payload = await fetch_kugou_album_tracks(request.app, album_guid, page=page, size=size)
    # get_album_songs 内部已按嵌套结构（base/audio_info/authors）归一化；
    # 不要再套 track_item_to_raw，否则会把 title 清空。
    raw_tracks = [it for it in (payload.get("items") or []) if isinstance(it, dict)]
    page_size = max(size, 1) if size >= 1 else max(len(raw_tracks), 1)
    track_offset = (max(page, 1) - 1) * page_size if size >= 1 else 0
    tracks = [
        {**build_online_track(x), "trackNo": track_offset + idx + 1}
        for idx, x in enumerate(raw_tracks) if x.get("hash") or x.get("id")
    ]
    return JSONResponse(
        content={
            "code": 0,
            "msg": "",
            "data": {
                "list": tracks,
                "total": int(payload.get("total") or len(tracks)),
                "sort": "trackNo,asc",
            },
        },
        status_code=200,
    )


@app.get("/music/api/v1/track/artist-detail/list")
@app.get("/music/api/v1/track/artist-detail/list/{subpath:path}")
async def track_artist_detail_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """/track/artist-detail/list：酷狗歌手作品歌曲列表；非酷狗 GUID 走飞牛上游。

    参数映射参考 /track/playlist-detail/list：page/size + artistGUID，返回
    {"code":0,"data":{"list":[...],"total":n}}，track 项结构与 build_online_track 一致。

    非酷狗 GUID（飞牛原生本地歌手，如 32 位 hex GUID）转上游后补 coverId：
    上游对无专辑封面/无内嵌封面标签的本地曲目标 coverId=null，前端按
    track.coverId 取封面拿不到，封面位空白；用歌曲自身 guid 兜底，与
    /track/list、/track/play-history/list 的补法一致。酷狗分支由
    build_online_track 自行填 coverId，不需补。
    """
    artist_guid = str(
        request.query_params.get("artistGUID")
        or request.query_params.get("artistGuid")
        or request.query_params.get("artist_id")
        or request.query_params.get("artistId")
        or request.query_params.get("guid")
        or ""
    ).strip()
    if not artist_guid:
        return JSONResponse(content={"code": 400, "msg": "artistGUID required", "data": None})
    parsed_artist_id, artist_kind = parse_kugou_artist_guid(artist_guid)
    if artist_kind != "kugou_artist":
        # 本地歌手：转上游后补 coverId（fill_local_track_list_cover_ids 对线上
        # guid 也安全，酷狗项本身 coverId 非空不会被覆盖）。
        envelope = await fetch_upstream_envelope(request, get_upstream_client(request.app))
        if isinstance(envelope, Response):
            return envelope
        headers = envelope.pop("_ext_headers", {})
        if envelope.get("code") != 0:
            return JSONResponse(content=envelope, headers=headers)
        fill_local_track_list_cover_ids(envelope)
        return JSONResponse(content=envelope, headers=headers)
    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    # size=-1 同 album 路由：客户端表示「一次拿全」。旧写法 int(size or 50) 拿到
    # -1 后靠下面的 if size < 1 回退到 50，看似无错但把「全量」吞成 50，
    # 歌手 1825 首单曲永远只给前 50 首。用 _resolve_kugou_size 统一处理。
    size = _resolve_kugou_size(request.query_params.get("size"), default=50)
    if size < 0:
        # 全量路径：大 pagesize + 空响应重试 + 取不满翻页补齐，
        # 避开 pagesize=1000 硬截断与大 pagesize 偶发返空两个坑。
        payload = await fetch_kugou_artist_tracks_full(request.app, artist_guid)
    else:
        payload = await fetch_kugou_artist_tracks(request.app, artist_guid, page=page, size=size)
    # get_artist_audios 内部已调 search_item_to_raw 归一化；不要再套 track_item_to_raw，
    # 否则会把 title 清空（后者只认原始 KuGou 字段 hash/singerinfo/albuminfo）。
    raw_tracks = [it for it in (payload.get("items") or []) if isinstance(it, dict)]
    tracks = [build_online_track(x) for x in raw_tracks if x.get("hash") or x.get("id")]
    return JSONResponse(
        content={
            "code": 0,
            "msg": "ok",
            "data": {"list": tracks, "total": int(payload.get("total") or len(tracks))},
        }
    )


@app.get("/music/api/v1/playlist/list")
@app.get("/music/api/v1/playlist/list/{subpath:path}")
async def playlist_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    upstream_client = get_upstream_client(request.app)

    # 1. 先加载酷狗用户歌单（不依赖上游）
    #    F-03：配了规则才识别用户；没配就走原来的单请求路径（零额外开销）。
    kugou_playlists = []
    if playlist_map_active():
        # 并发：拉歌单 + 识别用户，两步互不依赖
        bundle_res, user_res = await asyncio.gather(
            fetch_kugou_user_playlist_bundles(),
            resolve_playlist_user(request, upstream_client),
            return_exceptions=True,   # 任一失败都不许连累另一个
        )
        if isinstance(bundle_res, BaseException):
            logger.warning("[KUGOU_PLAYLIST] list inject failed: %s", bundle_res)
            kugou_playlists = []
        else:
            kugou_playlists = bundle_res or []
        if isinstance(user_res, BaseException):
            logger.warning("[PLAYLIST_MAP] 识别用户失败，按 default 处理：%s", user_res)
            user_guid, user_name = "", ""
        else:
            user_guid, user_name = user_res
        kugou_playlists = filter_playlist_bundles(kugou_playlists, user_guid, user_name)
    else:
        try:
            kugou_playlists = await fetch_kugou_user_playlist_bundles()
        except Exception as e:
            logger.warning("[KUGOU_PLAYLIST] list inject failed: %s", e)

    # F-01：每日推荐 / 排行榜 / 精选歌单（虚拟歌单，排在用户歌单**之后**）
    # 失败只影响这三组，绝不许把整个「我的歌单」搞空。
    try:
        feed_playlists = await fetch_kugou_feed_playlists()
    except Exception as e:
        logger.warning("[KUGOU_FEED] list inject failed: %s", e)
        feed_playlists = []
    if feed_playlists:
        # 真实歌单在前、虚拟歌单在后：用户自己的 5 个歌单是他每天要点开的东西，
        # 27 个虚拟歌单是"逛一逛"的入口，压在前面会把真实歌单挤到第二屏。
        kugou_playlists = list(kugou_playlists or []) + feed_playlists

    now_ts = int(time.time())
    injected = [
        {
            "guid": p.get("guid"),
            "name": p.get("name"),
            "coverId": p.get("coverId") or p.get("guid"),
            "createdAt": now_ts,
            "updatedAt": now_ts,
            # 与 detail / batch-detail 一致：trackCount 映射自酷狗 count
            "trackCount": int(p.get("trackCount") or 0),
        }
        for p in kugou_playlists
    ]

    # 2. 尝试获取官方歌单列表（可能失败）
    official = []
    resp_headers = {}
    envelope_code = 0
    envelope_msg = "ok"

    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, dict):
        resp_headers = envelope.pop("_ext_headers", {})
        envelope_code = envelope.get("code", 0)
        envelope_msg = envelope.get("msg", "ok")
        data = envelope.get("data")
        if isinstance(data, dict):
            raw_list = data.get("list")
            if isinstance(raw_list, list):
                official = raw_list
    elif isinstance(envelope, Response):
        # 上游返回错误，但酷狗歌单仍然要返回
        pass

    # 3. 去重：移除官方列表中已存在的酷狗歌单
    official = [
        it for it in official
        if not (isinstance(it, dict) and is_kugou_playlist_guid(str(it.get("guid") or "")))
    ]

    # 4. 合并酷狗歌单 + 官方歌单
    merged_list = injected + official

    return JSONResponse(
        content={
            "code": envelope_code,
            "msg": envelope_msg,
            "data": {
                "list": merged_list,
                "total": len(merged_list),
            },
        },
        headers=resp_headers if resp_headers else None,
    )


@app.get("/music/api/v1/playlist/detail")
async def playlist_detail(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = str(request.query_params.get("guid") or "").strip()

    # F-01：虚拟歌单（每日推荐 / 排行榜 / 精选）先认，否则会落到下面
    # is_kugou_playlist_guid 判定失败 → 透传上游 → 点进去空白。
    if is_kugou_feed_guid(guid):
        return JSONResponse(content={"code": 0, "msg": "ok", "data": kugou_feed_playlist_obj(guid)})

    if not is_kugou_playlist_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # F-03：被屏蔽的歌单必须在这里就拦住。放行的话下面会走 bundles 匹配 /
    # 回源酷狗 detail 分支，等于没拦。
    if playlist_map_active():
        user_guid, user_name = await resolve_playlist_user(request, get_upstream_client(request.app))
        rule, hit = playlist_rule_for(user_guid, user_name)
        pid = kugou_playlist_id_from_guid(guid)
        if not playlist_allow(rule, pid):
            logger.info("[PLAYLIST_MAP] detail blocked pid=%s rule=%s mode=%s",
                        pid, hit, rule.get("mode"))
            return JSONResponse(content=playlist_blocked_detail_payload())

    # 酷狗歌单：从酷狗列表中找到对应条目
    try:
        bundles = await fetch_kugou_user_playlist_bundles()
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST] detail fetch failed: %s", e)
        return JSONResponse(content={"code": 1, "msg": str(e), "data": None})

    for b in bundles:
        if b.get("guid") == guid:
            now_ts = int(time.time())
            return JSONResponse(content={
                "code": 0, "msg": "ok",
                "data": {
                    "guid": guid,
                    "name": b.get("name"),
                    "coverId": b.get("coverId"),
                    "createdAt": now_ts,
                    "updatedAt": now_ts,
                    # 歌曲数：b 由 build_kugou_playlist_obj 生成，trackCount 已映射自酷狗 count
                    "trackCount": int(b.get("trackCount") or 0),
                }
            })

    # 用户歌单未命中时回源酷狗 /playlist/detail，避免酷狗列表漏登或本地状态不同步时直接空掉。
    return JSONResponse(content={"code": 0, "msg": "ok", "data": await _fetch_kugou_playlist_detail_obj(request, guid)})


@app.get("/music/api/v1/playlist/batch-detail")
async def playlist_batch_detail(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    raw = request.query_params.get("guids") or request.query_params.get("guid") or ""
    guids = [g.strip() for g in raw.split(",") if g.strip()]
    # F-01：虚拟歌单（每日推荐/排行榜/精选）的元数据全在本地构造，不打上游。
    # 必须**先从 guids 里摘掉**，否则它们会落进 rest 分支被透传给上游。
    feed_details = [o for o in (kugou_feed_playlist_obj(g) for g in guids if is_kugou_feed_guid(g)) if o]
    if feed_details:
        guids = [g for g in guids if not is_kugou_feed_guid(g)]
    kugou_ids = [g for g in guids if is_kugou_playlist_guid(g)]
    if not kugou_ids and not feed_details:
        return await forward_to_upstream(request, get_upstream_client(request.app))

    # F-03：先剔除当前用户看不到的歌单 —— 后面的 bundles 匹配与"回源酷狗 detail"
    # 都只针对剩下的。过滤后可能为空，此时只会返回 official_list，符合预期。
    if playlist_map_active():
        user_guid, user_name = await resolve_playlist_user(request, get_upstream_client(request.app))
        rule, hit = playlist_rule_for(user_guid, user_name)
        before = len(kugou_ids)
        kugou_ids = [
            g for g in kugou_ids
            if playlist_allow(rule, kugou_playlist_id_from_guid(g))
        ]
        if len(kugou_ids) != before:
            logger.info("[PLAYLIST_MAP] batch-detail filtered %d/%d rule=%s mode=%s",
                        before - len(kugou_ids), before, hit, rule.get("mode"))

    upstream_client = get_upstream_client(request.app)
    rest = [g for g in guids if not is_kugou_playlist_guid(g)]
    official_list: list = []
    if rest:
        headers = copy_incoming_headers(request)
        req = upstream_client.build_request(
            "GET",
            f"/music/api/v1/playlist/batch-detail?guids={quote(','.join(rest), safe=',')}",
            headers=headers,
        )
        resp = await upstream_client.send(req)
        if resp.status_code == 200:
            try:
                payload = resp.json()
                if isinstance(payload, dict) and payload.get("code") == 0:
                    data = payload.get("data") or {}
                    if isinstance(data, dict) and isinstance(data.get("list"), list):
                        official_list = data["list"]
                    elif isinstance(data, list):
                        official_list = data
            except Exception:
                official_list = []

    try:
        bundles = await fetch_kugou_user_playlist_bundles()
    except Exception as e:
        logger.warning("[KUGOU_PLAYLIST] batch-detail fetch failed: %s", e)
        bundles = []

    now_ts = int(time.time())
    kugou_details = []
    matched_guids = set()
    for b in bundles:
        if b.get("guid") in kugou_ids:
            kugou_details.append({
                "guid": b.get("guid"), "id": b.get("guid"),
                "name": b.get("name"), "title": b.get("name"),
                "coverId": b.get("coverId"), "coverUrl": b.get("coverUrl", ""),
                "creator": b.get("creator", ""),
                "createdAt": now_ts, "updatedAt": now_ts,
                "trackCount": int(b.get("trackCount") or 0),
                "source": "kugou", "isKugouPlaylist": True,
            })
            matched_guids.add(b.get("guid"))

    missing_guids = [g for g in kugou_ids if g not in matched_guids]
    if missing_guids:
        for m in missing_guids:
            obj = await _fetch_kugou_playlist_detail_obj(request, m)
            if obj is not None:
                kugou_details.append(obj)

    return JSONResponse(content={"code": 0, "msg": "ok", "data": {"list": feed_details + kugou_details + official_list}})


@app.get("/music/api/v1/track/playlist-detail/list")
async def playlist_track_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    guid = str(
        request.query_params.get("playlistGUID")
        or request.query_params.get("playlistGuid")
        or request.query_params.get("guid")
        or ""
    ).strip()
    # F-01：虚拟歌单（每日推荐/排行榜/精选）的真正出歌口。
    # 不接这里 = 功能等于没做：客户端进歌单只打这个路由。
    # size=-1（一次拉全）必须走 _full，否则只能看到第一页。
    if is_kugou_feed_guid(guid):
        try:
            page = max(int(request.query_params.get("page") or 1), 1)
        except (TypeError, ValueError):
            page = 1
        size = _resolve_kugou_size(request.query_params.get("size"), default=50)
        payload = (await fetch_kugou_feed_tracks_full(guid)) if size < 0 \
            else (await fetch_kugou_feed_tracks(guid, page=page, size=size))
        tracks = [build_online_track(x) for x in (payload.get("items") or []) if isinstance(x, dict)]
        logger.warning("[KUGOU_FEED] track-list guid=%s page=%s size=%s got=%d total=%s",
                       guid, page, size, len(tracks), payload.get("total"))
        return JSONResponse(content={"code": 0, "msg": "ok",
                                     "data": {"list": tracks,
                                              "total": int(payload.get("total") or len(tracks))}})

    if not is_kugou_playlist_guid(guid):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    # F-03：整张歌单的歌都从这个接口出。不拦的话 size=-1 一次就能拉完被屏蔽歌单。
    if playlist_map_active():
        user_guid, user_name = await resolve_playlist_user(request, get_upstream_client(request.app))
        rule, hit = playlist_rule_for(user_guid, user_name)
        pid = kugou_playlist_id_from_guid(guid)
        if not playlist_allow(rule, pid):
            logger.info("[PLAYLIST_MAP] track-list blocked pid=%s rule=%s mode=%s",
                        pid, hit, rule.get("mode"))
            return JSONResponse(content={"code": 0, "msg": "ok", "data": {"list": [], "total": 0}})

    try:
        page = max(int(request.query_params.get("page") or 1), 1)
    except (TypeError, ValueError):
        page = 1
    size = _resolve_kugou_size(request.query_params.get("size"), default=50)
    if size < 0:
        payload = await fetch_kugou_playlist_tracks_full(request.app, guid)
    else:
        payload = await fetch_kugou_playlist_tracks(request.app, guid, page=page, size=size)
    raw_tracks = [kugou_source.track_item_to_raw(it) for it in (payload.get("items") or []) if isinstance(it, dict)]
    raw_tracks = [x for x in raw_tracks if x]
    tracks = [build_online_track(x) for x in raw_tracks]
    return JSONResponse(
        content={
            "code": 0,
            "msg": "ok",
            "data": {"list": tracks, "total": int(payload.get("total") or len(tracks))},
        }
    )


@app.post("/music/api/v1/event/report")
async def event_report(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    upstream_client = get_upstream_client(request.app)
    raw = await request.body()
    try:
        body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except Exception:
        body = {}
    events = body.get("events") if isinstance(body, dict) else None
    other_events: list = []
    if isinstance(events, list):
        for ev in events:
            if not isinstance(ev, dict):
                continue
            other_events.append(ev)
    else:
        return await forward_to_upstream(request, upstream_client)

    if other_events:
        headers = copy_incoming_headers(request)
        fwd = dict(body)
        fwd["events"] = other_events
        req = upstream_client.build_request(
            "POST",
            "/music/api/v1/event/report",
            headers=headers,
            content=json.dumps(fwd).encode("utf-8"),
        )
        resp = await upstream_client.send(req)
        resp_headers = filter_headers(resp.headers, exclude_keys={"content-length", "content-encoding"})
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            headers=resp_headers,
            media_type=resp.headers.get("content-type"),
        )
    return JSONResponse(content={"code": 0, "msg": "ok", "data": None})


@app.get("/music/api/v1/play-history/list")
@app.get("/music/api/v1/play-history/list/{subpath:path}")
async def play_history_list(request: Request):
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))
    """播放历史列表：透传飞牛上游，补全本地歌曲的空 coverId。

    上游对无专辑封面/无内嵌封面标签的本地曲目标 coverId=null，
    前端按 track.coverId 取封面时拿不到，封面位空白；
    用歌曲自身 guid 兜底，与 /track/list、/track/metadata 的补法一致。
    """
    upstream_client = get_upstream_client(request.app)
    envelope = await fetch_upstream_envelope(request, upstream_client)
    if isinstance(envelope, Response):
        return envelope
    headers = envelope.pop("_ext_headers", {})
    if envelope.get("code") != 0:
        return JSONResponse(content=envelope, headers=headers)

    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {"list": [], "total": 0}
        envelope["data"] = data

    # 本地歌曲 coverId=null -> 兜底为歌曲自身 guid
    fill_local_track_list_cover_ids(envelope)

    # 酷狗歌单里的在线播放历史暂时不注入
    return JSONResponse(content=envelope, headers=headers)


# ============================================================
# QR 登录 API（供 fnOS 设置页面调用）
# ============================================================

@app.get("/_ext/login/qr/create")
async def login_qr_create():
    """生成登录二维码。返回 { status, qrCode, key }"""
    if not CONF["kugou_enabled"]:
        return JSONResponse({"status": "disabled", "message": "KuGou source is disabled"}, status_code=400)
    key = await kugou_source.qr_key()
    if not key:
        return JSONResponse({"status": "error", "message": "Failed to get QR key"}, status_code=500)
    qr_base64 = await kugou_source.qr_create(key)
    if not qr_base64:
        return JSONResponse({"status": "error", "message": "Failed to create QR code"}, status_code=500)
    return JSONResponse({
        "status": "ok",
        "key": key,
        "qrCode": qr_base64,
    })


@app.get("/_ext/login/qr/check")
async def login_qr_check(key: str):
    """检查二维码扫描状态。
    
    返回:
    - status=0: 二维码过期
    - status=1: 等待扫码
    - status=2: 已扫码，等待确认
    - status=4: 登录成功
    """
    if not CONF["kugou_enabled"]:
        return JSONResponse({"status": "disabled", "message": "KuGou source is disabled"}, status_code=400)
    result = await kugou_source.qr_check(key)
    
    qr_status = result.get("status", -1)
    
    if qr_status == 4:
        # 登录成功，保存凭证
        credentials = kugou_source.save_credentials(result)
        
        # 更新 .env 文件持久化凭证（走统一入口：原子替换 + chmod 600，
        # 不再用 open("w") 沿用 install 阶段留下的 0666 权限）
        env_updates = {
            "FNMUSIC_KUGOU_TOKEN": credentials["token"],
            "FNMUSIC_KUGOU_USERID": credentials["userid"],
            "FNMUSIC_KUGOU_DFID": credentials["dfid"],
            "FNMUSIC_KUGOU_T1": credentials["t1"],
            "FNMUSIC_KUGOU_MID": credentials["mid"],
            "FNMUSIC_KUGOU_GUID": credentials["guid"],
            "FNMUSIC_KUGOU_DEV": credentials["dev"],
            "FNMUSIC_KUGOU_MAC": credentials["mac"],
        }
        if write_env_updates(env_updates):
            logger.info("QR login success: credentials saved to .env")
        else:
            logger.warning("QR login: failed to persist credentials to .env")
        
        # 更新内存中的 CONF
        CONF["kugou_token"] = credentials["token"]
        CONF["kugou_userid"] = credentials["userid"]
        CONF["kugou_dfid"] = credentials["dfid"]
        CONF["kugou_t1"] = credentials["t1"]
        CONF["kugou_mid"] = credentials["mid"]
        CONF["kugou_guid"] = credentials["guid"]
        CONF["kugou_dev"] = credentials["dev"]
        CONF["kugou_mac"] = credentials["mac"]
        
        # 重新注入 kugou_source
        kugou_source.set_config({
            "kugou_token": CONF["kugou_token"],
            "kugou_userid": CONF["kugou_userid"],
            "kugou_dfid": CONF["kugou_dfid"],
            "kugou_t1": CONF["kugou_t1"],
            "kugou_mid": CONF["kugou_mid"],
            "kugou_guid": CONF["kugou_guid"],
            "kugou_dev": CONF["kugou_dev"],
            "kugou_mac": CONF["kugou_mac"],
        })
        
        # 刚换了凭证：探活结论必须作废，否则旧缓存会让设置页继续显示"已失效"
        kugou_source.invalidate_login_probe()
        invalidate_vip_cache()
        
        return JSONResponse({
            "status": "authenticated",
            "nickname": result.get("nickname", ""),
            "userid": credentials["userid"],
        })
    elif qr_status == 2:
        return JSONResponse({"status": "scanned", "message": "QR scanned, waiting for confirmation"})
    elif qr_status == 0:
        return JSONResponse({"status": "expired", "message": "QR code expired, please regenerate"})
    elif qr_status == 1:
        return JSONResponse({"status": "pending", "message": "Waiting for scan"})
    else:
        return JSONResponse({"status": "error", "message": result.get("message", "Unknown error")})


@app.get("/_ext/login/status")
async def login_status():
    """查询当前登录状态（含轻量探活，P-07）。

    只判「有没有存 token」是不够的：token 在服务端失效后这里仍然显示已登录，
    用户只能靠"歌单怎么空了"自己发现。现在每 10 分钟探活一次上游。
    """
    if not CONF["kugou_token"]:
        return JSONResponse({"status": "not_logged_in", "token_state": "none"})
    try:
        probe = await kugou_source.probe_login_state()
    except Exception as e:  # 探活自身出错不能变成"登录失效"
        logger.warning("[LOGIN_STATUS] probe failed: %s", e)
        probe = {"state": "unknown", "detail": type(e).__name__}
    state = probe.get("state") or "unknown"
    payload = {
        "userid": CONF["kugou_userid"],
        "has_token": bool(CONF["kugou_token"]),
        "has_userid": bool(CONF["kugou_userid"]),
        "has_dfid": bool(CONF["kugou_dfid"]),
        "token_state": state,
    }
    if state == "invalid":
        # 不自动清凭证：失效 ≠ 注销，用户重新扫码覆盖即可
        payload.update({
            "status": "token_invalid",
            "message": "登录已失效，请重新扫码",
            "probe_status": probe.get("status"),
            "probe_error_code": probe.get("error_code"),
        })
        return JSONResponse(payload)
    payload["status"] = "logged_in"
    payload["probe_cached"] = bool(probe.get("cached"))
    return JSONResponse(payload)


@app.post("/_ext/login/logout")
async def login_logout():
    """退出登录，清除凭证"""
    # 清除内存中的凭证
    CONF["kugou_token"] = ""
    CONF["kugou_userid"] = ""
    CONF["kugou_dfid"] = ""
    CONF["kugou_t1"] = ""
    CONF["kugou_mid"] = ""
    CONF["kugou_guid"] = ""
    CONF["kugou_dev"] = ""
    CONF["kugou_mac"] = ""
    
    # 重新注入 kugou_source
    kugou_source.set_config({
        "kugou_token": "",
        "kugou_userid": "",
        "kugou_dfid": "",
        "kugou_t1": "",
        "kugou_mid": "",
        "kugou_guid": "",
        "kugou_dev": "",
        "kugou_mac": "",
    })
    # 退出后不能留着上一次的探活结论
    kugou_source.invalidate_login_probe()
    invalidate_vip_cache()
    
    # 清除 .env 中的凭证（统一入口：原子替换 + chmod 600）
    cleared = {k: "" for k in (
        "FNMUSIC_KUGOU_TOKEN", "FNMUSIC_KUGOU_USERID", "FNMUSIC_KUGOU_DFID",
        "FNMUSIC_KUGOU_T1", "FNMUSIC_KUGOU_MID", "FNMUSIC_KUGOU_GUID",
        "FNMUSIC_KUGOU_DEV", "FNMUSIC_KUGOU_MAC",
    )}
    if write_env_updates(cleared):
        logger.info("Logout: credentials cleared from .env")
    else:
        logger.warning("Logout: failed to clear credentials from .env")
    
    return JSONResponse({"status": "ok", "message": "Logged out"})


def _settings_page_path() -> Path:
    return Path(__file__).resolve().parents[1] / "web" / "settings.html"


@app.get("/app/fnmusic_kugou_pro")
@app.get("/app/fnmusic_kugou_pro/")
@app.get("/app/fnmusic_kugou_pro/settings")
@app.get("/app/fnmusic_kugou_pro/settings/")
async def settings_page():
    page = _settings_page_path()
    if not page.exists():
        return HTMLResponse("<h1>Settings page missing</h1>", status_code=500)
    return HTMLResponse(page.read_text(encoding="utf-8"), media_type="text/html; charset=utf-8")


@app.get("/app/fnmusic_kugou_pro/_ext/probe")
async def gateway_probe(request: Request, url: str | None = None):
    return await ext_probe(request, url)


@app.get("/app/fnmusic_kugou_pro/_ext/healthz")
async def gateway_healthz(request: Request):
    try:
        up = await ext_healthz(request)
        upstream_status = up.get("upstream")
        kugou_status = up.get("kugou")
    except Exception:
        upstream_status = "unknown"
        kugou_status = "unknown"
    return JSONResponse({"ok": True, "upstream": upstream_status, "kugou": kugou_status, "gateway": "ok"})


# 概念版会员剩余天数：设置页用。成功缓存 600s；失败缓存 60s，避免打爆上游。
_VIP_CACHE_TTL_OK_S = 600.0
_VIP_CACHE_TTL_FAIL_S = 60.0
_vip_cache: dict[str, Any] = {"at": 0.0, "ttl": 0.0, "result": None}


def invalidate_vip_cache() -> None:
    """清会员天数缓存：扫码换凭证 / 退出登录后必须调用。"""
    _vip_cache.update({"at": 0.0, "ttl": 0.0, "result": None})


def _vip_payload(r: dict) -> dict:
    """对外只给 ok/state/days_left；detail 只进日志不出口（防止带出上游原文）。"""
    ok = bool(r.get("ok"))
    return {
        "ok": ok,
        "state": r.get("state") if ok else "unavailable",
        "days_left": int(r["days_left"]) if ok and r.get("days_left") is not None else None,
    }


_VIP_CROSS_SITE_REJECT = {
    "status": "error",
    "code": "cross_site_rejected",
    "message": "拒绝跨站来源的读取请求",
}


@app.get("/_ext/kugou/vip")
async def ext_kugou_vip(request: Request):
    if not _pm_same_origin(request):
        return JSONResponse(_VIP_CROSS_SITE_REJECT, status_code=403)
    now = time.monotonic()
    cached = _vip_cache["result"]
    if cached is not None and (now - _vip_cache["at"]) < _vip_cache["ttl"]:
        return JSONResponse(_vip_payload(cached))
    try:
        result = await kugou_source.fetch_vip_days()
    except Exception as e:  # 兜底：任何意外都按读取失败处理，不当 500
        result = {"ok": False, "state": "unavailable", "days_left": None,
                  "detail": f"{type(e).__name__}: {e}"}
    if not isinstance(result, dict):
        result = {"ok": False, "state": "unavailable", "days_left": None,
                  "detail": "bad result"}
    if not result.get("ok"):
        logger.warning("[KUGOU][VIP] state=unavailable detail=%s",
                       str(result.get("detail") or "")[:120])
    else:
        logger.info("[KUGOU][VIP] state=%s days=%s",
                    result.get("state"), result.get("days_left"))
    ok = bool(result.get("ok"))
    _vip_cache.update({
        "at": time.monotonic(),
        "ttl": _VIP_CACHE_TTL_OK_S if ok else _VIP_CACHE_TTL_FAIL_S,
        "result": result,
    })
    return JSONResponse(_vip_payload(result))


@app.get("/app/fnmusic_kugou_pro/_ext/kugou/vip")
async def gateway_kugou_vip(request: Request):
    return await ext_kugou_vip(request)


@app.get("/app/fnmusic_kugou_pro/_ext/login/qr/create")
async def login_qr_create_gateway():
    return await login_qr_create()


@app.get("/app/fnmusic_kugou_pro/_ext/login/qr/check")
async def login_qr_check_gateway(key: str):
    return await login_qr_check(key)


@app.get("/app/fnmusic_kugou_pro/_ext/login/status")
async def login_status_gateway():
    return await login_status()


@app.post("/app/fnmusic_kugou_pro/_ext/login/logout")
async def login_logout_gateway():
    return await login_logout()


def _settings_payload() -> dict:
    """网页端要读的全部设置项。

    注意 kugou_enabled 保持布尔（前端 `d.kugou_enabled?'1':'0'` 语义），
    边播边存这几项也返回布尔，前端统一按真假渲染。
    """
    return {
        "kugou_url": CONF["kugou_url"],
        "kugou_quality": CONF["kugou_quality"],
        "kugou_enabled": CONF["kugou_enabled"],
        "save_enabled": CONF.get("save_enabled", False),
        "save_dir": CONF.get("save_dir", ""),
        "save_write_tags": CONF.get("save_write_tags", True),
        "save_write_cover": CONF.get("save_write_cover", True),
        "save_write_lyric": CONF.get("save_write_lyric", True),
        # 本地优先播放：已归档的歌直接读本地文件（1.0.2 / F-02）
        "local_first": CONF.get("local_first", True),
        # 去重标记目录：留空 = 跟落盘目录走（推荐）。暴露出来是为了让用户能在
        # 升级/迁移时把它一起带走，避免重播时重复落盘成「歌名 (2)」。
        "save_marker_dir": CONF.get("save_marker_dir", ""),
        "save_marker_dir_effective": resolve_marker_dir(),
        # 留空时实际会落到这里；前端拿它当 placeholder，用户不用自己猜
        "save_dir_effective": detect_library_dir(),
        "save_dir_roots": shared_library_roots(),
        # ==== 进阶项（以前只在 .env 里，改了重启不生效）====
        "kugou_search_timeout": CONF.get("kugou_search_timeout", 15),
        "save_max_bytes": CONF.get("save_max_bytes", 512 * 1024 * 1024),
        "save_timeout_s": CONF.get("save_timeout_s", 300),
        # .env 原值（留空就是 ""）；输入框回显它，空 = 仍用默认目录
        "fav_dir": CONF.get("fav_dir_raw", ""),
        # 留空时收藏实际落到这里；前端拿它做提示，用户不用自己猜
        "fav_dir_effective": CONF.get("fav_dir") or os.path.join(_PKG_HOME_DIR, "online_favorites"),
        # 配置文件位置：排障/备份都用得上，也让"升级不再丢登录"可见
        "env_file": str(resolve_env_file()),
    }


@app.get("/app/fnmusic_kugou_pro/_ext/settings")
async def get_settings_gateway(request: Request):
    # P-31：GET ?save=1 兼容写入分支已移除，写入只走 POST。
    if request.query_params.get("save") == "1":
        return JSONResponse(
            {"status": "error", "message": "保存配置请使用 POST /_ext/settings；GET ?save=1 已移除"},
            status_code=405,
            headers={"Allow": "POST"},
        )
    return JSONResponse(_settings_payload())


async def _parse_form_dict(request: Request) -> dict:
    # 不用 request.form()，避开 python-multipart 依赖。
    # 兼容 x-www-form-urlencoded 与 JSON。
    ctype = (request.headers.get("content-type") or "").lower()
    raw = await request.body()
    if not raw:
        return {}
    if "application/json" in ctype:
        try:
            obj = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(obj, dict):
                return {k: str(v) for k, v in obj.items()}
        except Exception:
            pass
    try:
        parsed = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=True)
        return {k: (v[0] if isinstance(v, list) and v else "") for k, v in parsed.items()}
    except Exception:
        return {}


@app.post("/app/fnmusic_kugou_pro/_ext/settings")
async def save_settings_gateway(request: Request):
    form = await _parse_form_dict(request)
    return await _save_settings_impl(form)


@app.get("/_ext/settings")
async def get_settings(request: Request):
    # P-31：GET ?save=1 兼容写入分支已移除，写入只走 POST。
    if request.query_params.get("save") == "1":
        return JSONResponse(
            {"status": "error", "message": "保存配置请使用 POST /_ext/settings；GET ?save=1 已移除"},
            status_code=405,
            headers={"Allow": "POST"},
        )
    return JSONResponse(_settings_payload())


@app.post("/_ext/settings")
async def save_settings(request: Request):
    form = await _parse_form_dict(request)
    return await _save_settings_impl(form)


def _sanitize_env_value(value: Any) -> str:
    """把写入 .env 的值压成安全单行。

    .env 由 run_proxy.sh 加载；历史上启动脚本以可执行语义读取它，
    因此值里若含换行可能被解释为额外命令行。本函数保证写入内容
    不含换行 / 回车 / NUL 等控制字符。
    """
    text = str(value if value is not None else "")
    for ch in ("\r\n", "\r", "\n", "\0"):
        text = text.replace(ch, " ")
    text = "".join(c for c in text if c == "\t" or ord(c) >= 32)
    return text.strip()


def _bool_to_digit(value: Any) -> str:
    """把任意表单值归一成 .env 里写的 "1"/"0"。

    只负责"写成什么"，不负责"读到什么"。与读取侧 _env_flag 区分开命名，
    避免两个同名函数互相覆盖（历史上叫 _env_bool，与读取侧撞名）。
    """
    return "1" if str(value).strip().lower() in ("1", "true", "yes", "on") else "0"


def _sanitize_kugou_url(value: Any) -> str:
    """kugou_url 会直接当 httpx 的 base_url 用，只允许 http/https。

    不加这道闸的话，任何一个能打开扩展页面的人都能把它改成 ftp://、file://
    之类，让服务端按那个 scheme 去发请求；即便危害有限，也没有理由放行。
    空值返回 ""（调用方视为"没改"），非法 scheme 也返回 ""。
    """
    text = _sanitize_env_value(value)
    if not text:
        return ""
    low = text.lower()
    if not (low.startswith("http://") or low.startswith("https://")):
        logger.warning("[SETTINGS] 拒绝非 http(s) 的 kugou_url: %r", text[:80])
        return ""
    return text


def write_env_updates(updates: dict) -> bool:
    """把若干 KEY=VALUE 合并写回 .env。

    统一入口：凭证（扫码登录/退出）与设置保存都走这里，避免各写一遍导致
    权限不一致——历史 bug：install 时 .env 是 0666，设置保存会 chmod 600，
    但扫码登录那条路径用 open(w) 沿用了旧的 666，酷狗 token 长期全局可写。
    这里固定 os.replace + chmod 600 原子替换，值统一过 _sanitize_env_value。
    """
    # 写到配置目录（/vol1/@appconf/<app>），不再写安装目录 ——
    # 安装目录会被覆盖安装整个替换，.env 存那儿等于"每次升级都掉登录"。
    env_path = resolve_env_file(create=True)
    env_content: dict = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env_content[k.strip()] = v.strip()
    for k, v in (updates or {}).items():
        env_content[str(k).strip()] = _sanitize_env_value(v)
    try:
        os.makedirs(env_path.parent, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(env_path.parent), prefix=".env.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            for k, v in env_content.items():
                f.write(f"{k}={v}\n")
        os.replace(tmp_name, env_path)
        os.chmod(env_path, 0o600)
        return True
    except Exception as e:
        logger.warning("write_env_updates failed: %s", e)
        try:
            if 'tmp_name' in dir() and tmp_name and os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        return False


async def _save_settings_impl(form):
    env_path = resolve_env_file(create=True)
    env_content = {}
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env_content[k.strip()] = v.strip()

    if "kugou_url" in form:
        # 空值 = "这次没改"，跳过（P-10）。历史 bug：设置页刚打开、loadSettings() 还没
        # 返回时点保存，输入框是空的，提交 kugou_url= 就被判成"非法 scheme"报 400。
        # 这里必须把「空」与「非法」分开：空跳过，非空但 scheme 不对才报 400。
        if not _sanitize_env_value(form["kugou_url"]):
            logger.info("[SETTINGS] kugou_url 为空，视为未修改，跳过")
        else:
            value = _sanitize_kugou_url(form["kugou_url"])
            if not value:
                return JSONResponse(
                    {"status": "error", "message": "KuGouMusicApi 地址必须以 http:// 或 https:// 开头"},
                    status_code=400,
                )
            env_content["FNMUSIC_KUGOU_URL"] = value
            CONF["kugou_url"] = value
            kugou_source.set_config({"kugou_url": value})
    if "kugou_quality" in form:
        value = _sanitize_env_value(form["kugou_quality"])
        if value:
            env_content["FNMUSIC_KUGOU_QUALITY"] = value
            CONF["kugou_quality"] = value
            kugou_source.set_config({"kugou_quality": value})
    if "kugou_enabled" in form:
        # checkbox 原生提交 "on"、不勾则提交空串。旧的 `value in (...)` 手写判断
        # 会把 "on" 判成 False（勾着保存 → 源被关掉），统一走 _bool_to_digit。
        # 空值 = 未勾选 = 关闭（与其余五个布尔项同一语义），不当成"没提交"。
        raw_enabled = _bool_to_digit(form["kugou_enabled"])
        enabled = raw_enabled == "1"
        env_content["FNMUSIC_KUGOU_ENABLED"] = raw_enabled
        CONF["kugou_enabled"] = enabled
        kugou_source.set_config({"kugou_enabled": enabled})

    # ==== 边播边存设置 ====
    if "save_enabled" in form:
        raw_enabled = _bool_to_digit(form["save_enabled"])
        env_content["FNMUSIC_SAVE_ENABLED"] = raw_enabled
        CONF["save_enabled"] = raw_enabled == "1"
    if "save_dir" in form:
        # 只做单行化，不做存在性校验：目录可能在飞牛共享文件夹里，
        # 那一刻没挂载/没权限都不该阻止用户保存。真正的落点校验由
        # resolve_save_dir() 在每次写盘前做（含防穿越）。
        env_content["FNMUSIC_SAVE_DIR"] = _sanitize_env_value(form["save_dir"])
        CONF["save_dir"] = env_content["FNMUSIC_SAVE_DIR"]
        # 标记目录默认跟着落盘目录走，落盘目录一变缓存就得作废
        _marker_dir_cache.clear()
    if "save_marker_dir" in form:
        # 同样只单行化。留空 = 回到"跟落盘目录走"的默认策略。
        env_content["FNMUSIC_SAVE_MARKER_DIR"] = _sanitize_env_value(form["save_marker_dir"])
        CONF["save_marker_dir"] = env_content["FNMUSIC_SAVE_MARKER_DIR"]
        _marker_dir_cache.clear()
    if "save_write_tags" in form:
        env_content["FNMUSIC_SAVE_WRITE_TAGS"] = _bool_to_digit(form["save_write_tags"])
        CONF["save_write_tags"] = env_content["FNMUSIC_SAVE_WRITE_TAGS"] == "1"
    if "save_write_cover" in form:
        env_content["FNMUSIC_SAVE_WRITE_COVER"] = _bool_to_digit(form["save_write_cover"])
        CONF["save_write_cover"] = env_content["FNMUSIC_SAVE_WRITE_COVER"] == "1"
    if "save_write_lyric" in form:
        env_content["FNMUSIC_SAVE_WRITE_LYRIC"] = _bool_to_digit(form["save_write_lyric"])
        CONF["save_write_lyric"] = env_content["FNMUSIC_SAVE_WRITE_LYRIC"] == "1"
    if "local_first" in form:
        env_content["FNMUSIC_LOCAL_FIRST"] = _bool_to_digit(form["local_first"])
        CONF["local_first"] = env_content["FNMUSIC_LOCAL_FIRST"] == "1"
    # 兼容 wizard 的字段名：它与网页端存的是同一个落盘目录
    if "library_dir" in form:
        cleaned = _sanitize_env_value(form["library_dir"])
        env_content["FNMUSIC_LIBRARY_DIR"] = cleaned
        CONF["library_dir"] = cleaned

    # ==== 进阶配置 ====
    # 这几项以前只出现在 .env 里、没有任何回读路径（改了重启就"变回默认值"）。
    # 现在回读白名单已补齐，这里也允许写入，保证"写进去的 = 读得出来的"。
    if "kugou_search_timeout" in form:
        cleaned = _sanitize_env_value(form["kugou_search_timeout"])
        try:
            _tv = float(cleaned)
            if _tv > 0:
                env_content["FNMUSIC_KUGOU_SEARCH_TIMEOUT"] = cleaned
                CONF["kugou_search_timeout"] = _tv
                kugou_source.set_config({"kugou_search_timeout": _tv})
        except (TypeError, ValueError):
            pass
    if "fav_dir" in form:
        # 只单行化；目录创建与可用性在写盘时再判（跟 save_dir 一样的策略）
        cleaned = _sanitize_env_value(form["fav_dir"])
        env_content["FNMUSIC_FAV_DIR"] = cleaned
        CONF["fav_dir"] = cleaned or os.path.join(_PKG_HOME_DIR, "online_favorites")
        CONF["fav_dir_raw"] = cleaned
    if "save_max_bytes" in form:
        cleaned = _sanitize_env_value(form["save_max_bytes"])
        try:
            _mb = int(float(cleaned))
            if _mb > 0:
                env_content["FNMUSIC_SAVE_MAX_BYTES"] = str(_mb)
                CONF["save_max_bytes"] = _mb
        except (TypeError, ValueError):
            pass
    if "save_timeout_s" in form:
        cleaned = _sanitize_env_value(form["save_timeout_s"])
        try:
            _ts = float(cleaned)
            if _ts > 0:
                env_content["FNMUSIC_SAVE_TIMEOUT_S"] = cleaned
                CONF["save_timeout_s"] = _ts
        except (TypeError, ValueError):
            pass

    # 写盘统一走 write_env_updates（原子替换 + chmod 600 + 值单行化）
    if not write_env_updates(env_content):
        return JSONResponse({"status": "error", "message": "保存失败: 写入 .env 出错，详见扩展日志"}, status_code=500)

    # 落点校验只做提示，不阻断保存：目录是用户自己填的，写盘前还会再校验一次。
    msg = "配置已保存并立即生效"
    if CONF.get("save_enabled"):
        _dir, _err = resolve_save_dir()
        msg = ("配置已保存并立即生效；边播边存落点：" + _dir) if _dir else ("配置已保存，但边播边存目录不可用：" + _err)
    return JSONResponse({"status": "ok", "message": msg})


@app.api_route("/{full_path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def catch_all(request: Request, full_path: str):
    # 代理只接管 GET：其余方法（POST/PUT/DELETE/PATCH/HEAD/OPTIONS）
    # 一律透传上游，不进入本代理的拦截与字段兜底逻辑。
    if not _is_get_request(request):
        return await forward_to_upstream(request, get_upstream_client(request.app))

    if full_path == "music/api/v1/track/list":
        upstream_client = get_upstream_client(request.app)
        payload_or_resp = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(payload_or_resp, Response):
            return payload_or_resp
        payload = payload_or_resp
        headers = payload.pop("_ext_headers", {})
        fill_local_track_list_cover_ids(payload)
        return JSONResponse(content=payload, status_code=payload_or_resp_status(payload), headers=headers or None)

    # 风格详情曲目列表：结构与 track/list 一致（data.list[] 为 track），
    # 本地曲目无专辑封面时 coverId=null，走 catch-all 透传会保持空值，
    # 前端歌曲列表封面位空白。复用同一兜底，补为曲目自身 guid。
    if full_path == "music/api/v1/track/genre-detail/list":
        upstream_client = get_upstream_client(request.app)
        payload_or_resp = await fetch_upstream_envelope(request, upstream_client)
        if isinstance(payload_or_resp, Response):
            return payload_or_resp
        payload = payload_or_resp
        headers = payload.pop("_ext_headers", {})
        fill_local_track_list_cover_ids(payload)
        return JSONResponse(content=payload, status_code=payload_or_resp_status(payload), headers=headers or None)

    if _APP_MODE in {"gateway", "ui", "app"}:
        return JSONResponse({"status": "not_found", "path": full_path}, status_code=404)
    return await forward_to_upstream(request, get_upstream_client(request.app))
