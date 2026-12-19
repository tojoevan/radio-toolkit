# radio-toolkit

给「网络电台」做两件事的小工具包（仅 Python 3 标准库，零第三方依赖）：

| 组件 | 作用 |
|---|---|
| `radiotk.py` | **全球电台收集与测试**：按标签/国家/名称从 [radio-browser.info](https://www.radio-browser.info/) 收集候选，并发探测可达性、流类型与稳定性，导出 JSON / M3U |
| `proxy/radio_proxy.py` | **电台流中继**：HLS 改写协议相对地址、预缓冲分片；直连流（MP3/AAC/OGG）在代理侧缓冲后按码率匀速输出；断流自动重试/重连 |
| `proxy/ui.html` | **监控页面**：浏览器打开代理地址即可看当前代理会话与电台检测结果，可单台/批量检测、点播/停止 |

```
radiotk.py            命令行：collect / test
proxy/radio_proxy.py  HLS 代理服务（HTTP，无依赖）
proxy/ui.html         监控页面（代理同端口 /）
proxy/radio-proxy.service  systemd 单元
proxy/deploy.sh       scp + systemctl 一键部署
data/stations.json    173 台已实测可解码电台（示例数据集，源自智伴面板）
```

## 安装

```bash
git clone https://github.com/tojoevan/radio-toolkit.git
cd radio-toolkit
python3 --version   # 需要 3.8+
```

## 收集 + 测试

```bash
# 1) 收集候选：按标签（可多个）、名称、国家/语言
./radiotk.py collect --tag "video game music" --limit 50 -o candidates.json
./radiotk.py collect --tag jazz --country US --min-bitrate 96 -o candidates.json

# 2) 并发测试（默认每源 12 秒）：HLS 轮询分片，直连流持续读取
./radiotk.py test candidates.json -s 12 -w 12 -o results.json --m3u stations.m3u

# 也可以直接测单个 URL
./radiotk.py test http://icecast.omroep.nl/radio1-bb-mp3
```

`test` 的结果字段：

| 字段 | 说明 |
|---|---|
| `status` | `ok` 全程无失败 / `warn` 有数据但有失败 / `fail` |
| `kind` | `HLS/TS`、`HLS/ADTS`、`HLS/ID3`、`DIRECT/MP3`、`DIRECT/ADTS`、`DIRECT/OGG`、`DIRECT/OGG-FLAC` 等 |
| `proto_rel` | HLS 清单里出现 `//host/...` 协议相对地址（部分播放器不解析，需代理改写） |
| `ok_segments` / `fail_segments` / `seg_kb` / `seg_dur` | HLS 分片统计 |
| `kbps` / `latency_ms` | 直连流估算码率 / 首个响应延迟 |

> 注意：`status=ok` 只说明「流可拉取且格式识别正常」，不代表特定播放器能解码（如 fMP4、FLAC、HE-AAC 需自行确认）。

## 电台流代理（HLS + 直连流）

面向「只播 http/https 绝对地址、不认 `//host` 协议相对分片、上游停顿就永久卡住」的老播放器；对 MP3/AAC/OGG 直连流则提供**代理侧缓冲**，吸收上游抖动。

接口（默认 `0.0.0.0:18080`）：

```text
POST /play   {"url": "上游 m3u8 或直连流", "name": "可选电台名"} -> {"ok": true, "kind": "hls|direct", "name": "...", "playlist": "http://<host>:18080/live.m3u8 或 /live.mp3|aac|ogg", "startup_ms": ...}
POST /stop                                -> {"ok": true}
GET  /status                              -> 当前会话状态（含 kind / buffered_sec / last_error）
GET  /live.m3u8                           -> 本地缓存分片生成的直播清单（HLS 会话）
GET  /live.mp3|aac|ogg                    -> 直连流会话的匀速输出入口（Connection: close）
GET  /seg/<seq>                           -> 缓存的原始分片（TS / ADTS / ID3 原样透传）
```

`/play` 按 URL 路径识别：含 `.m3u8` 走 HLS 中继，否则走直连中继（直连会话拉流时若发现上游其实是 m3u8 清单会报错，由调用方回退直连）。

环境变量：`RADIO_PROXY_PORT`（默认 18080）、`RADIO_PROXY_PUBLIC`（对外地址前缀，默认 `http://192.168.1.7:18080`）、`RADIO_PROXY_READY_TIMEOUT`（HLS 预缓冲超时秒，默认 8）、`RADIO_PROXY_DIRECT_READY_TIMEOUT`（直连流起播超时秒，含上游握手与预缓冲，默认 25）、`RADIO_PROXY_DIRECT_SOFT_READY`（慢源兜底：等满该秒数且缓冲≥2秒也可起播，默认 10）、`RADIO_PROXY_DIRECT_PREBUFFER`（直连流缓冲余量/起播延迟，默认 8 秒）、`RADIO_PROXY_DIRECT_MAX_BUFFER`（直连流缓冲上限，默认 60 秒）、`RADIO_PROXY_DIRECT_KBPS`（上游未给 `icy-br` 时的默认码率，默认 128）。

要点：
- HLS：master 自动取第一路；所有相对/协议相对地址统一用 `urljoin` 转绝对；拉清单/分片失败每 0.5s 重试，缓存保留最近 30 片，对外暴露最近 3 片；
- 直连流：后台线程持续读上游写入内存缓冲（上限 `MAX_BUFFER`），客户端连 `/live.<ext>` 后按标称码率（优先 `icy-br` 头）匀速取走；上游停顿由缓冲吸收，断流/超时 1 秒后自动重连；
- **不解码、不转码**，字节原样透传；
- 单会话：新的 `/play` 顶掉旧会话。

部署到局域网小主机（需已配置 SSH 免密 + systemd）：

```bash
./proxy/deploy.sh root@192.168.1.7 18080 http://192.168.1.7:18080
```

脚本会同时上传 `radiotk.py`、`data/stations.json`、`proxy/ui.html` 到 `/opt/radio-proxy/`。

如需让代理拉流走本机 HTTP 代理（如 mihomo/clash 的 7890），在目标主机加 systemd drop-in（不改仓库里的单元文件，部署也不会覆盖）：

```bash
mkdir -p /etc/systemd/system/radio-proxy.service.d
cat > /etc/systemd/system/radio-proxy.service.d/proxy.conf <<'EOF'
[Service]
Environment=http_proxy=http://127.0.0.1:7890
Environment=https_proxy=http://127.0.0.1:7890
Environment=no_proxy=localhost,127.0.0.1,::1
EOF
systemctl daemon-reload && systemctl restart radio-proxy
```

代码用 `urllib`，会自动读取 `http_proxy`/`https_proxy`/`no_proxy`；`radiotk.py test` 同样遵守 shell 里的同名环境变量。

## 监控页面

部署后浏览器直接打开代理地址（如 `http://192.168.1.7:18080/`）：

- **代理会话**：会话类型（HLS 中继 / 直连中继）、当前源、上游是否正常、缓冲时长、运行时长、最近错误，可一键停止；
- **电台检测**：列出 `stations.json` 全部电台，按 正常 / 部分 / 异常 / 未检测 筛选与搜索；每行可 **检测**（在代理主机本机直连源站实测，约 6 秒）或 **播放**（让代理起会话）；
- 检测结果落盘到 `/opt/radio-proxy/probes.json`，重启后保留；页面每 3 秒自动刷新，仅内容变化的行才更新 DOM；列表每页 20 条，底部分页栏（上一页 / 第 x / y 页（共 n 台）/ 下一页 / 页码输入+跳转，越界自动收敛到首末页，回车即跳），切换筛选或搜索回到第 1 页；「检测本页」批量测当前页。
- **后台巡检**：默认每 10 秒自动检测一台（挑最久没测过的；**正常电台 7 天内、部分/异常电台 1 天内检测过的自动跳过**），每次记录检测时间 `tested_at` 写入 `probes.json`；**播放期间巡检继续，但改为独立低优先级子进程（`nice 19` + `ionice -c 3`）执行，且仅在代理缓冲充足（默认 ≥5 秒）时运行，不再抢占代理进程 GIL/CPU**；`RADIO_PROXY_SWEEP_DURING_PLAY=0` 可恢复「播放时暂停」，`RADIO_PROXY_SWEEP_MIN_BUFFER` 调缓冲门槛；`RADIO_PROXY_SWEEP=0` 可关闭，`RADIO_PROXY_SWEEP_INTERVAL` 调间隔。

相关接口：

```text
GET  /               监控页面（ui.html）
GET  /api/overview   代理状态 + 电台清单（含各自最近检测结果）
POST /probe          {"url","name","seconds"} 检测单台；{"urls":[...],"names":{url:name}} 批量（最多 32，并发 6）
```

环境变量补充：`RADIO_PROXY_STATIONS`（电台清单路径）、`RADIO_PROXY_PROBES`（结果文件路径）、`RADIO_PROXY_PROBE_SECONDS`（单次检测秒数，默认 6）、`RADIO_PROXY_SWEEP`（后台巡检开关，默认开）、`RADIO_PROXY_SWEEP_INTERVAL`（巡检间隔秒，默认 10）、`RADIO_PROXY_SWEEP_SKIP`（部分/异常跳过时长秒，默认 86400 即 1 天）、`RADIO_PROXY_SWEEP_SKIP_OK`（正常跳过时长秒，默认 604800 即 7 天）、`RADIO_PROXY_SWEEP_DURING_PLAY`（播放期间是否继续巡检，默认 1）、`RADIO_PROXY_SWEEP_MIN_BUFFER`（播放期巡检所需缓冲秒数，默认 5）。

## 数据与合规

`data/stations.json` 仅收录**公开的电台直播流 URL**（各电台/平台所有，版权归原方）；`collect` 数据来自 radio-browser.info 社区数据库。本项目不托管、不转存任何音频内容。请遵守当地法律及各平台条款。

## License

MIT
