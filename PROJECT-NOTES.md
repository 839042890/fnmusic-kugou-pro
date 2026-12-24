# PROJECT-NOTES

> 本文记录当前工作区的代码事实，不是设计愿景。行号以本次 1.3.7 rc 工单的基线 `473c303` 工作区为准（1.3.7 的改动在此基线上叠加，凡 1.3.7 新增/改写的段落已单独注明）；当前版本 `1.3.6`（`manifest.json`）。不确定处明确标为 TODO，并写明查法。

## 1. 架构与数据流

### 1.1 启动与两座 Unix socket

`cmd/main` 负责拉起两个进程：

- `cmd/main:235-238`：启动 `proxy/run_proxy.sh`，把 PID 写入持久状态目录。
- `cmd/main:240-242`：启动 `proxy/app_socket_bridge.py`，供飞牛统一网关的 `/app/fnmusic_kugou_pro/*` 前缀使用。

`run_proxy.sh` 是“接管式”启动：

- `app/proxy/run_proxy.sh:68-69`：固定目标 socket 为 `/var/run/trim_music.socket`，原音乐端被改名为 `/var/run/trim_music_upstream.socket`。
- `app/proxy/run_proxy.sh:70-86`（1.3.7 新增）：socket 权限参数 —— `SOCK_GROUP`（默认 `www-data`）、`SOCK_MODE`（默认 `660`）、回滚基线 `666`、绑定等待次数 `SOCK_BIND_ATTEMPTS`（`:80`）与测试注入点 `CHMOD`/`CHGRP`（`:83-86`）。
- `app/proxy/run_proxy.sh:203-219`：先用同一套 Python 环境执行 `import app` 预检（`:211` 为真正的 import），失败就退出，尚未碰 socket。
- `app/proxy/run_proxy.sh:221-244`：预检通过后才执行接管：将目标 socket 改名为 upstream（`:234` 的 `mv`），或复用已存在的 upstream。
- `app/proxy/run_proxy.sh:246-296`：`restore_sock_perm`（`:247-254`）/ `wait_sock_bound`（`:257-266`）/ `tighten_sock_perm`（`:271-296`）三个函数，uvicorn 绑定成功后收紧到 `660 root:www-data`，任一步失败立即回滚 `666 root:root` 并写日志。
- `app/proxy/run_proxy.sh:298-312`：启动前断言 TARGET 已不存在（`:300-303`），随后在**独立子 shell** 里后台执行 `tighten_sock_perm`（`:311`，输出 tee 进日志），父进程 `exec` uvicorn 绑回 `/var/run/trim_music.socket`（`:312`）。不用 `uvicorn & wait`：实测 SIGTERM 不会被转发给后台子进程。

因此实际存在两条入口，而不是所有请求都先过桥接器：

```text
fnOS 音乐 App
  ├─ 主音乐 API ───────────────→ /var/run/trim_music.socket（代理 uvicorn）
  └─ /app/fnmusic_kugou_pro/* ─→ target/fnmusic_kugou_pro.sock（桥接器）
                                      └─→ /var/run/trim_music.socket（同一个代理）

代理（FastAPI）
  ├─ 命中的拦截路由 ─→ kugou_source / httpx ─→ KuGouMusicApi
  │                                     默认 http://127.0.0.1:8899
  └─ 未拦截路由 / 非 GET ─→ httpx(uds=/var/run/trim_music_upstream.socket)
                                      └─→ 原 trim-music（官方源）
```

桥接器的前缀、监听 socket 和上游 socket 定义在 `app/proxy/app_socket_bridge.py:28-31`；它校验 `/app/fnmusic_kugou_pro` 前缀后转发，见 `app/proxy/app_socket_bridge.py:213-258`。桥接器只处理网关前缀，不是主音乐 socket 的唯一入口。

代理侧的官方上游客户端使用 Unix socket 传输：

- `app/proxy/app.py:4209-4218`：`get_upstream_client()` 创建 `httpx.AsyncHTTPTransport(uds=CONF["upstream_sock"])` 客户端（不透明封装）。
- `app/proxy/app.py:4228-4300`：`forward_to_upstream()` 原样转发方法、路径、query、请求体和响应流。
- `app/proxy/app.py:10971` 起：兜底路由 `catch_all()`；非 GET 直接透传，GET 的少数列表接口会补字段，其余继续透传。
- `app/proxy/app.py:5652-5679`：FastAPI lifespan 打印配置、创建并关闭官方上游客户端；`app = FastAPI(...)` 在 `:5679`（1.3.7 版工单注释误写为 `:5666`，已按实测更正）。

### 1.2 搜索与元数据合并

歌曲搜索入口是 `app/proxy/app.py:6013-6330`（路由 `:6013`，函数 `search_track()` 从 `:6015` 开始）：

- 关键词来自 `q` / `keyword` / `query`，见 `app/proxy/app.py:2098-2101`（`extract_keyword()`）。
- 官方搜索与酷狗搜索并行：`app/proxy/app.py:6192-6193` 创建官方请求与酷狗预取任务，随后在 `:6225-6252` 等待并 `merge_online_tracks()` 合并。
- 酷狗底层调用 `kugou_source.search()`，见 `app/proxy/kugou_source.py:442-499`，请求 KuGouMusicApi 的 `/search`。
- 结果写入 `_SEARCH_CACHE`，只给 track 用；缓存与分级 TTL 见 `app/proxy/app.py:1249`（声明）、`:1281-1298`（读写/淘汰）、`:1325-1377`（防抖、stale 判定与分级 TTL）。

歌手、专辑、歌单三个 meta tab 走 `merged_search_meta()`：

- 统一入口：`app/proxy/app.py:4803-4930`（`merged_search_meta()`）。
- 缓存键必须是 `meta:{tag}:{keyword}`：`app/proxy/app.py:4853`；`_META_CACHE` 的声明与说明在 `:1263-1279`。
- 官方全量请求：`app/proxy/app.py:6330` 起（`_fetch_kugou_all_pages`）。
- 并发闸键必须带 `tag`：meta 侧在 `app/proxy/app.py:4916`（`gate_key = (tag, scope, keyword, page, size)`），track 侧在 `:6270`（`gate_key = ("track", scope, keyword, page, size)`）。

搜索的防抖、世代号和 TTL 都在 `app/proxy/app.py:1296-1377`。关键顺序是：先取本次 `gen`，再等待防抖窗口；见 `:1325-1353`（`_wait_search_debounce`）、`:1356` 起（`_search_stale`）。这样等待期间来了新词时，旧请求仍能在返回前被判为 stale。

### 1.2.1 配置默认值与 `.env` 回读

- `app/proxy/app.py:200-330`：`CONF` 默认值区。所有数值/布尔项必须走 `_env_str` / `_env_flag` / `_env_int` / `_env_float`（`:149-197`），空串/纯空白一律视为未设置并回落默认值（2.1.3 事故的防线）。
- 典型默认值：`upstream_sock` `:216`、`online_limit` `:217`、搜索防抖 `:244`（`0.8`）、`local_first` `:282`（默认开）。
- 收藏目录有两份值（1.3.7 起）：`CONF["fav_dir"]` 是解析后的实际路径（`:259-264`，内部读写只用它）；`CONF["fav_dir_raw"]`（`:266`）是 `.env` 原值，空就是 `""`，仅供设置页回显。
- 回读白名单 `_KUGOU_KEY_MAP` 在 `app/proxy/app.py:1074-1109`（含 1.3.7 的 `FNMUSIC_FAV_DIR → fav_dir_raw`，空值也回读），实际加载循环在 `:1110-1139`。

### 1.2.2 设置页路由

- 网关前缀与直连前缀各一对（1.3.7 行号）：`GET /app/fnmusic_kugou_pro/_ext/settings` `:10713`、`POST` `:10744`；`GET /_ext/settings` `:10750`、`POST` `:10758`。
- 回读 payload：`_settings_payload()` `:10676-10711`；1.3.7 起 `fav_dir` 返回 `.env` 原值，`fav_dir_effective` 返回解析后的实际路径；`save_dir` / `save_marker_dir` / `library_dir` 行为未变。
- 保存：`app/proxy/app.py:10843-10962` 组装表单后统一 `write_env_updates`（`:10860` 起为各项写入）；`fav_dir` 空值（或纯空白）＝ 本次不改，`.env` 仍写空，`CONF["fav_dir"]` 回落默认目录（`:10934-10939`，`cleaned` 已 strip，内存生效路径与重启后一致）。
- 分类 TTL：`_search_ttl()` 在 `app/proxy/app.py:1364-1377`（空结果 10s / 未取满 30s / 完整结果 min(cfg, 300)）。
- 前端：`app/web/settings.html` 的「在线收藏目录」输入框渲染 `d.fav_dir`；placeholder 只写「留空 = 使用默认目录」，**不再硬编码** `/vol1/@apphome/...`（换机器就错），实际路径由 JS 填进 `<code id="fav-dir-eff">`。hint 单层，与「去重索引」同写法（默认值提示 + 留空含义）。


### 1.3 在线播放、本地优先与归档

播放入口是 `app/proxy/app.py:7108-7200`（`stream_track()`，路由 `GET /music/api/v1/track/stream`），处理顺序如下：

1. 非在线 guid 直接透传官方源（`:7112-7114`）。
2. 先查内存音频缓存（`:7116-7121`）。
3. 对 `online:kugou:*`，若 `local_first` 开启且 marker 指向可播放文件，直接读本地归档（`:7129-7144`）。
4. 本地未命中，才查酷狗元数据并换播放 URL（`:7145-7147`）。
5. 边播边存开启且请求是完整拉取时，走 `stream_archive_response()`；否则走纯播放/内存 tee 路径（`:7180-7197`）。

本地优先的“已存过”判据集中在标记文件：

- `app/proxy/app.py:3399-3430`：`SAVE_MARKER_SUBDIR` / `default_marker_dir()` / `resolve_marker_dir()`；默认是落盘目录下的 `.fnmusic_save_index`，显式配置 `FNMUSIC_SAVE_MARKER_DIR` 时优先使用显式值。
- `app/proxy/app.py:3448-3474`：`saved_file_path()` 同时检查 marker、目标是否为普通文件、文件是否非空。
- `app/proxy/app.py:3477` 起：`saved_file_playable()` 再加可读性试读，失败则回落 CDN。
- `app/proxy/app.py:6761-6794`：只有客户端把整条流转发干净（`:6773` 的 `drained and state["complete"]`）才归档；客户端切歌/断开时取消后台 pump（`:6794`），不把半首当完整播放。
- 分块 Range 的覆盖度归档：覆盖度记录在 `note_client_read()`（`:6939` 起，写入在 `:6957-6987`），触发补拉归档在 `_fetch_full_and_archive()`（`:6886` 起，`SAVE` 日志在 `:6926`）；真正落盘的 `_finalize_archive_meta()` 在 `:6808-6831`。

归档落点与 marker 的关系，已有回归测试明确为“marker 跟随落盘目录”，不是安装目录；见 `tests/test_marker_dir.py:1-12`、`:58-90`。

## 2. 最容易被改坏的五处代码

| # | 位置 | 为什么危险 / 现有约束 |
|---|---|---|
| 1 | `app/proxy/run_proxy.sh:203-219`（预检）、`:221-244`（接管）、`:298-312`（启动 + 1.3.7 收紧权限） | 顺序必须是“预检 → 改名接管 → 启动 uvicorn”。若把 `mv` 放回预检前，代理导入失败时官方音乐 socket 已被移走，整个【音乐】会不可用。`cmd/main:262` 的启动失败还原、`:289` 的 stop 还原是第二道保险。`tests/test_env_empty.py` 第 5 节（`:206-224`）专门做了静态断言，第 6 节（`:225-233`）检查 `cmd/main` 的失败路径还原，第 7 节（`:235` 起）是 1.3.7 的 socket 权限收紧/回滚。 |
| 2 | `app/proxy/app_socket_bridge.py:134-182`，特别是 `:147-183` | 响应必须按 `Content-Length` 收满即回；`HEAD` / `204` / `304` 发完头就结束；多读到的 `rest` 必须先发出去；chunked/无长度才退回 EOF。改回无条件 `recv` 到 EOF 会重新引入 uvicorn keep-alive 的 5 秒卡顿；漏发 `rest` 会截断响应体。`tests/test_bridge_content_length.py` 覆盖这些分支。 |
| 3 | `app/proxy/app.py:4853`、`:4916`、`:6270` | 搜索的缓存/并发闸必须按 `tag` 隔离。`track`、`album`、`artist`、`playlist` 共用 `_SEARCH_INFLIGHT`；若 gate key 去掉 `tag`，并发时 track 会拿到 album 的 Future 和响应。`_META_CACHE` 同理，键必须是 `meta:{tag}:{keyword}`。`tests/test_search_debounce.py` 的 t02（`:488`）用故障注入复现 gate key 缺 tag 的串包，t03（`:520`）验证修复。 |
| 4 | `app/proxy/app.py:1325-1353` | 必须在等待防抖之前捕获本次世代号 `gen`。若等 `state["event"]` 之后再读 `state["gen"]`，所有等待者都会读到最新世代，旧请求不再被判 stale，慢返回的旧结果会覆盖新结果并写入缓存。`tests/test_search_debounce.py` 的 a05 / n02 覆盖“旧请求慢返回”。 |
| 5 | `app/proxy/app.py:7116-7144` | 播放顺序必须保持“内存 → 本地 marker → CDN”。`local_first` 分支若挪到 `resolve_kugou_url()` 之后，所有已归档歌曲仍会先访问酷狗，断网/CDN 失效时本地播放失效；若放宽 `saved_file_playable()` 的校验，还可能把坏文件或目录当可播放文件。`tests/test_local_first.py` 的 T31（`:505`）/T32（`:514`）用源码顺序断言锁住该顺序，T24-T28 覆盖命中、关闭开关和文件失效回落。 |

补充：播放归档中“只从客户端真正读干净的流归档”同样是高风险逻辑（`app/proxy/app.py:6680` 起 `stream_archive_response()`，覆盖度记在 `note_client_read()`：`app/proxy/app.py:6939` 起），虽然不进入上面五条，但它已经被切歌/分块 Range 场景覆盖；改动这一段时应同时看 `tests/test_pipeline.py` 和 `tests/test_save.py`。

## 3. 验证方法

### 3.1 测试脚本与覆盖

仓库约定使用指定 Python，不装 pytest：

```sh
PY=/vol1/@appcenter/fnmusic_kugou_pro/.venv-proxy/bin/python3.12
cd /vol1/1000/code/fnmusic_kugou_pro
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_search_debounce.py
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_bridge_content_length.py
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_env_empty.py
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_local_first.py
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_marker_dir.py
PYTHONDONTWRITEBYTECODE=1 "$PY" tests/test_save.py
```

对应关系：

| 测试 | 覆盖点 |
|---|---|
| `tests/test_search_debounce.py` | 防抖合并、分级 TTL、翻页不等待、同参并发闸、stale 丢弃、gate key 带 `tag` 的故障注入与修复。 |
| `tests/test_bridge_content_length.py` | 有/无 `Content-Length`、body 前缀 `rest`、HEAD/204/304、1xx、chunked/EOF 回退，以及真实 Unix socket 的端到端耗时。 |
| `tests/test_env_empty.py` | 空值/非法值/空白值环境变量不炸模块；`run_proxy.sh` 预检在接管前；`cmd/main` 启动失败还原 socket；1.3.7 起第 7 节测 socket 收紧 `660 root:www-data` 与 chmod/chgrp 失败的 `666 root:root` 回滚（**需 root**，非 root 自动 SKIP）。 |
| `tests/test_local_first.py` | marker 与文件一致性、坏文件回落、Range/ETag、流式内存、内存→本地→CDN 顺序、开关关闭后的阴性对照。 |
| `tests/test_marker_dir.py` | 默认 marker 目录在曲库落盘目录下、目录权限、覆盖安装删掉安装目录后仍认得已归档。 |
| `tests/test_save.py` | Range 解析、覆盖度合并、`save_enabled` 阴性对照、`.env` 写入安全、设置回读白名单。 |
| `tests/test_pipeline.py` | 真实 HTTP 路由下的边播边存：首次播放归档、二次播放本地优先、中途断开不归档、分块 Range 覆盖后归档。 |
| `tests/test_settings_post.py` | 设置保存走 POST / JSON 错误提示 / GET `?save=1` 已移除（405）；1.3.7 起新增 F04-F09：卡片收支对平、真实 DOM（有 headless chromium 才跑）、**HTMLParser 栈检查（unclosed=[] 且无 mismatch）**、fav_dir hint 单层且 placeholder 不硬编码路径、fav_dir 带空白时保存后即时生效与重启后一致、保存即生效文案（P-33）。 |
| `tests/test_install_callback.py` | 第 6 节静态校验 requirements.lock（钉版本 + sha256、install_callback 优先 lock、回退档不带 `--require-hashes` 但保留 `--only-binary`）；第 7 节**联网真实安装**：全新临时 venv `--require-hashes` 安装 rc=0 且版本与 lock 一致，改一位 hash 后强制重装必败。 |

### 3.2 故障注入与阴性对照

优先使用已有测试自带的注入，不要在真机上手工改坏 socket：

- 搜索 gate 串包：`tests/test_search_debounce.py` 的 t02 临时把 gate key 的 `tag` 剥掉，预期 track 拿到 album 数据；t03 恢复后各拿各的。
- 防抖关闭：把 `FNMUSIC_SEARCH_DEBOUNCE_S=0`，同一输入序列应产生多个请求；测试 n01 已给出该阴性对照。
- stale 旁路：测试 n02 将 `_search_stale` 恒设为 False，预期旧请求返回 5 条并写缓存，从而证明当前代码确实在阻止旧结果覆盖。
- 本地优先关闭：测试 T26 设置 `local_first=False`，预期回落 CDN；T27/T28 覆盖“未存过”和“本地文件被删”。
- 归档关闭：测试 `tests/test_pipeline.py` 第 5 节把 `save_enabled` 置 False，预期播放仍 200、目录无新增归档。

### 3.3 手工复现路径

以下命令只读/验证，不要在故障注入后把 socket 留在异常状态。

1. 桥接入口存活与健康：

```sh
curl -sS --unix-socket /var/apps/fnmusic_kugou_pro/target/fnmusic_kugou_pro.sock \
  http://localhost/app/fnmusic_kugou_pro/_ext/healthz
```

   期望返回 JSON，含 `"gateway": "ok"`；桥接前缀的响应语义可再用 `tests/test_bridge_content_length.py` 的端到端用例确认。注意普通 `curl` 按 `Content-Length` 收完就退出，不能单独用来证明“不会多等 5 秒 EOF”；后者必须看测试里的原始 socket 计时。

2. 搜索与 meta tab 隔离：

```sh
curl -sS --unix-socket /var/run/trim_music.socket \
  'http://localhost/music/api/v1/search/track?q=周杰伦&page=1&size=50'
curl -sS --unix-socket /var/run/trim_music.socket \
  'http://localhost/music/api/v1/search/album?q=周杰伦&page=1&size=50'
curl -sS --unix-socket /var/run/trim_music.socket \
  'http://localhost/music/api/v1/search/artist?q=周杰伦&page=1&size=50'
curl -sS --unix-socket /var/run/trim_music.socket \
  'http://localhost/music/api/v1/search/playlist?q=周杰伦&page=1&size=50'
```

   看 `data.list` 的实体类型是否各自正确，并对照日志中的 `[SEARCH]` / `[SEARCH_ALBUM]` / `[SEARCH_ARTIST]` / `[SEARCH_PLAYLIST]`。并发复现最好直接用 `tests/test_search_debounce.py` 的 t02/t03，因为真实服务不一定能稳定重现竞态。

3. 防抖与陈旧请求：

   在设置页把搜索防抖保持默认 `0.8`，连续快速输入 `周` → `周杰` → `周杰伦`，观察日志只应出现最终词的完整上游合并；把 `FNMUSIC_SEARCH_DEBOUNCE_S` 设为 `0` 后重复同一操作，应看到每个词都发请求。确定性的时间推进与 negative control 以 `tests/test_search_debounce.py` 为准。

4. 本地优先与 marker：

   - 完整播放一首 `online:kugou:*`，确认落盘目录出现音频，且 `$SAVE_DIR/.fnmusic_save_index/` 下生成对应 `.saved` marker。
   - 再次播放同一 guid，日志应出现 `[LOCAL-FIRST] hit`，且不应再向 KuGouMusicApi 请求 `/song/url`。
   - 删除本地音频但保留 marker，或把 `FNMUSIC_LOCAL_FIRST` 设为 `0`，再次播放应回落 CDN；测试 T26-T28 已覆盖。

### 3.4 历史快照：2026-11-22（`8395542` 时代）的实际运行结果

以下为**当时**（2026-11-22，`8395542`）的实际输出，不是推测；`473c303` 当时那次全量 30 个脚本也是 rc 均为 0（含需 root 的 socket 权限段）。1.3.7 的当前结果不写在这里，以收口时实跑输出为准，不要再拿这段数字当现状：

- `tests/test_search_debounce.py`：通过 11 / 失败 0。
- `tests/test_bridge_content_length.py`：`PASS=17 FAIL=0`。
- `tests/test_env_empty.py`：`PASS=36  FAIL=0`。
- `tests/test_marker_dir.py`：通过 6 / 失败 0。
- `tests/test_local_first.py`：通过 49 / 失败 0。
- `tests/test_save.py`：通过 117 / 失败 0。
- `tests/test_pipeline.py`：通过 37 / 失败 6；失败项为“同名 .lrc”“同名封面图”“title/artist/album 标签”和“第二次播放读的是本地归档文件”。这与 `AGENTS.md` 中“`test_pipeline` 只有第二次播放 e2e 失败”的基线描述不一致；本次未定位是环境依赖还是历史遗留，TODO：正式交付前单独核查并在完整 25 脚本口径下重新报数。

本次没有复跑全部 25 个脚本，因此不能据此声称“22 通过 / 3 失败”的基线仍然成立；如果用于交付，必须按 `AGENTS.md` 的命令跑全量并如实记录。
