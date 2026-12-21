# 运维：外部看门狗（fnmusic_watchdog.sh）

本扩展**不带内置看门狗**（见 README「已知限制 · 无内置看门狗」）。若代理进程被
`kill -9`、OOM 或崩溃，socket 文件还在但没有监听者，飞牛音乐整体不可用。
解决办法是在插件之外挂一个看门狗，以 trim.hermes 的身份每分钟检查一次。

本文对应真实脚本：`/vol1/@appdata/trim.hermes/hermes/scripts/fnmusic_watchdog.sh`。
下文描述以该脚本当前内容为准，两者不一致时以脚本为准。

## 作用

1. 每分钟探一次插件探活接口 `GET /_ext/healthz`（经 unix socket）。
2. **连续 3 次不通**才动作（偶发一次超时不处理）。
3. 动作：先 `cmd/main start` 尝试拉起，等 20 秒复测；
   - 复测 200 → 清空计数、通知「已自动拉起」；
   - 复测仍不通 → 把 `trim_music_upstream.socket` **还原为** `trim_music.socket`，
     保住飞牛音乐本身（酷狗音源不可用），并告警让人工介入，退出码 1。
4. 在动作前先看 socket 持有者：
   - 只有 `trim-music` 持有 → 属用户在应用中心正常停止，**不插手**，清空计数；
   - 有 `uvicorn` 持有 → 插件在但亚健康，先 `stop` 再 `start`。
5. 若 `trim-music` 本体没在跑，直接退出，不插手。

## 与脚本对应的变量

| 脚本变量 | 实际路径 / 值 |
|---|---|
| `SOCK` | `/var/run/trim_music.socket`（可用环境变量 `FNMUSIC_SOCK` 覆盖） |
| `UPSTREAM` | `/var/run/trim_music_upstream.sock`（插件自己的监听 socket） |
| `APP` | `/var/apps/fnmusic_kugou_pro`（`cmd/main` 所在） |
| `MARKER` | `/vol1/@appdata/trim.hermes/hermes/cache/fnmusic_watchdog.on` |
| `STATE` | `/vol1/@appdata/trim.hermes/hermes/cache/fnmusic_watchdog.state` |
| `LOG` | `/vol1/@appdata/trim.hermes/hermes/cache/fnmusic_watchdog.log` |
| 通知 | `/vol1/@appdata/trim.hermes/hermes/scripts/notify_feishu.py`（飞书） |

## marker / state 文件语义

- **`fnmusic_watchdog.on`（marker，开关）**：存在 = 看门狗启用。
  不存在则脚本打印「未启用」后直接退出，不做任何探测和动作。
  启用/停用只需创建/删除这个空文件。
- **`fnmusic_watchdog.state`（state，失败计数）**：文件内容是纯数字，表示
  **连续失败次数**。每次探活非 200 就 +1；任意一次 200、判定为「正常停止」、
  或动作完成后都会删除（计数归零）。达到 3 即触发动作。非数字/空内容按 0 处理。
- **`--dry` 模式**：`STATE` 改用 `fnmusic_watchdog.state.dry`、`LOG` 改用
  `fnmusic_watchdog.log.dry`，只打印判定，不执行 `cmd/main` / `mv` / 通知，
  **不影响正式计数**。

## 为什么探活必须 `sudo -n curl`

1.3.7 起 `/var/run/trim_music.socket` 的权限是 **`660 root:www-data`**（此前是 666）。
看门狗以 **trim.hermes** 身份运行，不在 `root`/`www-data` 组里，直接连 unix socket
会 **EACCES**，curl 返回 **rc=7**：

- 脚本把空输出记为 `000` → 判定「不通」；
- 连续 3 次后执行 `start`，复测仍然 rc=7 → 判定「拉起失败」→ 还原 socket 保住音乐；
- 但插件其实一直正常 → 下一轮又开始同样的循环，形成 **stop/start 循环**，
  酷狗音源被反复打断。

所以脚本固定使用 `sudo -n curl -s -m 3 --unix-socket "$SOCK" ...`。`-n` 表示
无密码非交互：若 sudoers 没给 trim.hermes 免密执行 curl 的权限，探活会失败，
需要管理员补一条 sudoers 规则（只针对这个 curl 命令即可），而不是改成直接 curl。

其余 `cmd/main`、`ss` 调用同样使用 `sudo -n`。

## 排障两步

1. **看身份与权限**：脚本运行用户的 `whoami`（应为 `trim.hermes`），
   然后对比两种探活：

   ```sh
   # 普通用户：预期 rc=7（连接被拒 / EACCES），http_code 为空或 000
   curl -s -m 3 --unix-socket /var/run/trim_music.socket http://localhost/_ext/healthz -w '\n%{http_code}\n'
   echo "rc=$?"

   # sudo -n：预期返回 JSON，http_code=200
   sudo -n curl -s -m 3 --unix-socket /var/run/trim_music.socket http://localhost/_ext/healthz -w '\n%{http_code}\n'
   echo "rc=$?"
   ```

   普通 curl 得 7、sudo curl 得 JSON/200 → 脚本口径正确，之前若出现「明明能用却
   被判挂了」，就是没走 sudo 的旧版本或 sudoers 缺规则。

2. **用 `--dry` 验收**：

   ```sh
   # 以看门狗自身的身份（trim.hermes）运行，加 --dry
   sudo -u trim.hermes -H /vol1/@appdata/trim.hermes/hermes/scripts/fnmusic_watchdog.sh --dry
   ```

   `--dry` 只打印判定（是否启用、trim-music 是否在跑、healthz 状态码、连续失败计数、
   socket 持有者、将要执行的动作），不执行任何 stop/start/mv，也不动正式计数。
   确认输出为「healthz=200，正常」即说明监控视角下探活路径可用。

## 排查日志

```sh
tail -n 100 /vol1/@appdata/trim.hermes/hermes/cache/fnmusic_watchdog.log
cat /vol1/@appdata/trim.hermes/hermes/cache/fnmusic_watchdog.state
```

`healthz=000 失败计数 n/3` 连续出现且 n 不断增长、但手动 `sudo curl` 为 200，
优先检查第 1 步的 sudoers 规则与脚本版本；`socket 由 trim-music 持有 →
属正常停止状态，不动作` 表示插件被正常停止，不需要干预。
