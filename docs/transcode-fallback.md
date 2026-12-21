# 转码兜底：后续行为与两条复位路径

适用范围：1.3.8 起，`POST /music/api/v1/track/transcode`（以及 `/heartbeat`、`/quit`）
在「在线 guid + body 里 `output` 非空（开转码）」时不再透传 trim-music，直接回本地
「转码就绪」应答。实现位置：`app/proxy/app.py` 里的 `_online_transcode_fallback_hit`、
`_log_online_transcode_fallback`、`track_transcode`、`track_transcode_session`。

## 一、形状：按 GET 推断，已被实机验证（2026-12-22）

兜底返回的 `ready` 形状（`{"code":0,"msg":"ok","status":"success","data":{"guid":...,"status":"ready"}}`）
最初是**按 `GET /music/api/v1/track/transcode` 分支的应答推断**的，不是协议文档给出的证据。

真机验证结果（1.3.8，App 开转码，播在线酷狗歌）：

```
06:39:39.926 WARNING online transcode fallback route=transcode
             guid=online:kugou:50EE4821B1584DE body_len=120
             output_keys=['bitrate', 'codec', 'start']
06:39:40.779 WARNING [FALLBACK-STREAM] guid=online:kugou:50EE4821B1584DE route=track/stream
06:39:40.xxx INFO    "GET /music/api/v1/track/stream?guid=online%3Akugou%3A50EE…" 206 Partial Content
```

结论：**客户端接受该应答，并在 0.85 秒后改走 `GET /track/stream`，206 正常出声、无跳歌。**

对照组（App 关转码，播在线歌）：兜底命中 0、`[FALLBACK-STREAM]` 0、`transcode POST` 0，
24 次 `GET /track/stream` 全部 206，原路径未被影响。

边界：这是「当前客户端版本接受此应答」的行为证据，不是协议契约；App 大版本更新后
若又出现每首跳过，按第四节 B1/B2 重新取证。

## 二、可观测性：配对日志

兜底命中时：

- 打一条 WARNING：`online transcode fallback route=<transcode|transcode-session>
  guid=<前 28 字符> body_len=<请求体字节数> output_keys=<output 的键名列表>
  (客户端应改走 GET /track/stream)`；
- 把 guid → 命中时间戳记进进程内 dict（容量上限 200，超了丢最旧；同一 guid
  只保留最新时间）。

随后 `GET /music/api/v1/track/stream` 入口若发现该 guid 在 **60 秒内** 命中过兜底，
打一条 WARNING：

```
[FALLBACK-STREAM] guid=<前 28 字符> route=track/stream body_len=<命中时的请求体字节数> output_keys=<命中时的 output 键名>
```

规则：

- 每次兜底命中只配对一次：配对后立刻从 dict 里删掉该 guid，后续 stream 不再打；
- 超过 60 秒不打（条目被清掉）；不同 guid 的 stream 不会消耗别人的条目；
- **只做观测**：不改变任何响应行为，也不读写请求凭据；
- 兜底命中日志与配对日志只含 `route` / `guid`（前 28 字符）/ `body_len` / `output_keys`，
  **不含任何凭据值**（cookie、authorization、token 等）。

对应测试：`tests/test_transcode_online_fallback.py` 第 `[9]`～`[11]` 组
（60 秒内配对、59/61 秒边界、不同 guid、容量 200、日志不含凭据）。

## 三、验收两种结果与处置

在真机上让客户端播放一首在线（酷狗）歌曲，然后看代理日志里同一 guid 的两条记录。

### A. 客户端改走 `GET /track/stream` 且返回 206 → 成功

日志中先出现 `online transcode fallback`，紧接着（60 秒内）出现
`[FALLBACK-STREAM] ... route=track/stream`，且 stream 请求返回 206。
说明客户端接受了兜底的 ready 形状，真正播放已由本地 stream 接管。无需改动。

### B. 客户端仍然跳过 → 说明 POST 期待的形状与 GET 不同

判定：兜底 WARNING 出现后，60 秒内没有对应 guid 的 `[FALLBACK-STREAM]`（或虽有
stream 请求但客户端仍未开始播放）。

这时**不要**继续猜形状，按下面两条复位路径依次做，每次只改一处、只观察一轮：

- **B1. 空 200 观察**：临时把兜底返回改成 `{"code":0,"msg":"ok"}`（去掉 `status` /
  `data`），观察客户端是否继续走 `GET /track/stream` 并 206。用来判断「客户端是否只
  需要 200 + code=0」。
- **B2. 透传 + 抓真实 200 响应体**：临时关闭兜底条件（恢复原样透传给 trim-music），
  并在 `track_transcode` 一侧重新挂上响应体诊断：
  - 记录上游 **2xx** 响应的前 512 字节；
  - 按 guid 去重，避免日志刷屏；
  - 对响应体里的凭据键（如 `token`、`authorization`、`cookie`、`secret` 等）打码；
  - 抓一次真实 200 响应体，作为「客户端真正期待的 POST 形状」的证据。

两条路径都只是临时排查手段，取证完成后必须还原：兜底条件、返回体、诊断代码
全部回到本文件第二节描述的 1.3.8 状态。
