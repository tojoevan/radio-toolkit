# radio-toolkit

给「网络电台」做两件事的小工具包（仅 Python 3 标准库，零第三方依赖）：

| 组件 | 作用 |
|---|---|
| `radiotk.py` | **全球电台收集与测试**：按标签/国家/名称从 [radio-browser.info](https://www.radio-browser.info/) 收集候选，并发探测可达性、流类型与稳定性，导出 JSON / M3U |
| `proxy/radio_proxy.py` | **HLS 流中继**：给只认绝对地址、容易停流的播放器提供本地 `live.m3u8` 入口；改写协议相对地址、预缓冲、断流重试 |

```
radiotk.py            命令行：collect / test
proxy/radio_proxy.py  HLS 代理服务（HTTP，无依赖）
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

## HLS 代理

面向「只播 http/https 绝对地址、不认 `//host` 协议相对分片、上游停顿就永久卡住」的老播放器。

接口（默认 `0.0.0.0:18080`）：

```text
POST /play   {"url": "上游 m3u8"}  -> {"ok": true, "playlist": "http://<host>:18080/live.m3u8", "startup_ms": ...}
POST /stop                        -> {"ok": true}
GET  /status                      -> 当前会话状态
GET  /live.m3u8                   -> 本地缓存分片生成的直播清单
GET  /seg/<seq>                   -> 缓存的原始分片（TS / ADTS / ID3 原样透传）
```

环境变量：`RADIO_PROXY_PORT`（默认 18080）、`RADIO_PROXY_PUBLIC`（对外地址前缀，默认 `http://192.168.1.7:18080`）、`RADIO_PROXY_READY_TIMEOUT`（预缓冲超时秒，默认 8）。

要点：
- 只处理 m3u8（master 自动取第一路）；**不解码、不转码**，分片原样透传；
- 所有相对/协议相对地址统一用 `urljoin` 转绝对；
- 拉清单/分片失败每 0.5s 重试，缓存保留最近 30 片，对外暴露最近 3 片；
- 单会话：新的 `/play` 顶掉旧会话。

部署到局域网小主机（需已配置 SSH 免密 + systemd）：

```bash
./proxy/deploy.sh root@192.168.1.7 18080 http://192.168.1.7:18080
```

## 数据与合规

`data/stations.json` 仅收录**公开的电台直播流 URL**（各电台/平台所有，版权归原方）；`collect` 数据来自 radio-browser.info 社区数据库。本项目不托管、不转存任何音频内容。请遵守当地法律及各平台条款。

## License

MIT
