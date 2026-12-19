#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电台流代理（可部署在局域网任意小主机，如 192.168.1.7:18080）

给只认绝对地址 / 容易停流的 HLS 播放器提供一个稳定的本地入口：
  POST /play   {"url": "上游 m3u8"}  -> 起会话、拉清单改写成绝对地址、预缓冲分片
  POST /stop                         -> 停会话
  GET  /status                       -> 当前会话状态（就绪/缓冲/上游错误）
  GET  /live.m3u8                    -> 由本地缓存分片生成的直播清单
  GET  /seg/<seq>                    -> 缓存分片（TS / AAC 原样透传）

设计要点：
- 只做 m3u8（master 自动选第一路）；分片原样转发，不解码不转码。
- 把协议相对地址（//host/...）与相对路径统一改写成绝对 http(s) 地址。
- 拉清单/拉分片失败时持续重试，不会像设备内置播放器那样停流空等。
- 单会话模型：新 /play 自动顶掉旧会话。
"""

import json
import logging
import math
import os
import re
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("RADIO_PROXY_PORT", "18080"))
BASE = os.environ.get("RADIO_PROXY_PUBLIC", "http://192.168.1.7:18080").rstrip("/")
READY_TIMEOUT = float(os.environ.get("RADIO_PROXY_READY_TIMEOUT", "8"))
USER_AGENT = "Mozilla/5.0 (Linux; radio-toolkit-proxy)"

MAX_SEG_BYTES = 4 * 1024 * 1024
MAX_PLAYLIST_BYTES = 512 * 1024
CACHE_KEEP = 30          # 保留最近 N 个分片供设备回取
PLAYLIST_WINDOW = 3      # 对外清单展示最近 N 个分片
POLL_INTERVAL = 0.5
SEG_RETRY_LIMIT = 5

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("radio-proxy")

SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE


def http_get(url, timeout=8.0, limit=MAX_SEG_BYTES):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        data = r.read(limit + 1)
        if len(data) > limit:
            raise ValueError("响应体过大")
        return r.status, r.headers.get("Content-Type", ""), data


def parse_m3u8(text, base_url):
    """返回 ('master', variant_url) 或 ('media', [(abs_url, duration), ...])"""
    lines = [l.strip() for l in text.splitlines()]
    if not any(l.startswith("#EXTM3U") for l in lines[:5]):
        raise ValueError("不是 m3u8 清单")
    for i, l in enumerate(lines):
        if l.startswith("#EXT-X-STREAM-INF"):
            for j in range(i + 1, len(lines)):
                if lines[j] and not lines[j].startswith("#"):
                    return "master", urllib.parse.urljoin(base_url, lines[j])
    segs = []
    dur = 0.0
    for l in lines:
        if l.startswith("#EXTINF:"):
            try:
                dur = float(l.split(":", 1)[1].split(",")[0])
            except Exception:
                dur = 0.0
        elif l and not l.startswith("#"):
            segs.append((urllib.parse.urljoin(base_url, l), dur if dur > 0 else 5.0))
            dur = 0.0
    return "media", segs


class Session:
    def __init__(self, url):
        self.src = url
        self.playlist_url = url
        self.stop_ev = threading.Event()
        self.lock = threading.Lock()
        self.cache = {}     # seq -> (bytes, duration)
        self.url_seq = {}   # url -> seq（-1 表示放弃该分片）
        self.fail_cnt = {}
        self.next_seq = 0
        self.ready = threading.Event()
        self.upstream_ok = False
        self.last_error = ""
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self._resolved = False

    def _run(self):
        while not self.stop_ev.is_set():
            try:
                _, _, body = http_get(self.playlist_url, timeout=3.0, limit=MAX_PLAYLIST_BYTES)
                text = body.decode("utf-8", "ignore")
                kind, res = parse_m3u8(text, self.playlist_url)
                if kind == "master":
                    if self._resolved:
                        raise ValueError("清单仍为 master")
                    self.playlist_url = res
                    self._resolved = True
                    continue
                segs = res
                if not segs:
                    raise ValueError("清单无分片")
                unseen = [(u, d) for (u, d) in segs if u not in self.url_seq]
                if self.next_seq == 0:
                    # 首个清单只拉最近 2 片，其余旧分片标记跳过，避免下一轮被当新片全量补下
                    for u, _ in segs[:-2]:
                        self.url_seq[u] = -1
                    unseen = [(u, d) for (u, d) in segs[-2:] if u not in self.url_seq]
                for url, dur in unseen:
                    if self.stop_ev.is_set():
                        break
                    with self.lock:
                        self.url_seq[url] = self.next_seq
                        seq = self.next_seq
                        self.next_seq += 1
                    try:
                        _, _, data = http_get(url, timeout=8.0)
                    except Exception as e:
                        n = self.fail_cnt.get(url, 0) + 1
                        self.fail_cnt[url] = n
                        if n >= SEG_RETRY_LIMIT:
                            with self.lock:
                                self.url_seq[url] = -1
                            log.warning("放弃分片(重试%d次): %s: %s", n, url, e)
                            continue
                        with self.lock:
                            self.url_seq.pop(url, None)
                            self.next_seq -= 1
                        raise
                    with self.lock:
                        self.cache[seq] = (data, dur)
                        for k in [k for k in self.cache if k < seq - CACHE_KEEP]:
                            del self.cache[k]
                    self.ready.set()
                self.upstream_ok = True
                self.last_error = ""
            except Exception as e:
                self.upstream_ok = False
                self.last_error = ("%s: %s" % (type(e).__name__, e))[:200]
            self.stop_ev.wait(POLL_INTERVAL)

    def playlist_text(self):
        with self.lock:
            if not self.cache:
                return None
            seqs = sorted(self.cache)[-PLAYLIST_WINDOW:]
            maxdur = max(self.cache[s][1] for s in seqs)
            out = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXT-X-TARGETDURATION:%d" % max(1, int(math.ceil(maxdur))),
                "#EXT-X-MEDIA-SEQUENCE:%d" % seqs[0],
            ]
            for s in seqs:
                out.append("#EXTINF:%.3f," % self.cache[s][1])
                out.append("%s/seg/%d" % (BASE, s))
            return "\n".join(out) + "\n"

    def segment(self, seq):
        with self.lock:
            item = self.cache.get(seq)
        return item[0] if item else None

    def status(self):
        with self.lock:
            seqs = sorted(self.cache)
            buffered = sum(self.cache[s][1] for s in seqs[-PLAYLIST_WINDOW:]) if seqs else 0.0
            n = len(self.cache)
        return {
            "active": True,
            "url": self.src,
            "upstream_playlist": self.playlist_url,
            "ready": self.ready.is_set(),
            "upstream_ok": self.upstream_ok,
            "segments_cached": n,
            "buffered_sec": round(buffered, 1),
            "last_error": self.last_error,
            "uptime_sec": round(time.time() - self.started, 1),
        }


class RadioProxy:
    def __init__(self):
        self.session = None
        self.op_lock = threading.Lock()

    def stop(self):
        with self.op_lock:
            s = self.session
            self.session = None
            if s:
                s.stop_ev.set()
                s.thread.join(timeout=2.0)
                return True
            return False

    def play(self, url):
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return {"ok": False, "error": "url 必须是 http(s) 地址"}
        with self.op_lock:
            old = self.session
            self.session = None
        if old:
            old.stop_ev.set()
            old.thread.join(timeout=2.0)
        s = Session(url)
        with self.op_lock:
            self.session = s
        s.thread.start()
        ok = s.ready.wait(timeout=READY_TIMEOUT)
        if not ok:
            err = s.last_error or "预缓冲超时"
            self.stop()
            log.warning("起播失败 %s: %s", url, err)
            return {"ok": False, "error": err}
        log.info("起播 %s -> 预缓冲 %dms", url, int((time.time() - s.started) * 1000))
        return {
            "ok": True,
            "playlist": BASE + "/live.m3u8",
            "startup_ms": int((time.time() - s.started) * 1000),
        }

    def status(self):
        s = self.session
        if not s:
            return {"active": False}
        return s.status()


PROXY = RadioProxy()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/live.m3u8":
            s = PROXY.session
            text = s.playlist_text() if s else None
            if not text:
                self._json(503, {"ok": False, "error": "尚未缓冲到分片"})
                return
            self._send(200, text, "application/vnd.apple.mpegurl")
            return
        m = re.match(r"^/seg/(\d+)$", path)
        if m:
            s = PROXY.session
            data = s.segment(int(m.group(1))) if s else None
            if data is None:
                self._json(404, {"ok": False, "error": "segment not found"})
                return
            self._send(200, data, "application/octet-stream")
            return
        if path == "/status":
            self._json(200, PROXY.status())
            return
        if path == "/health":
            self._json(200, {"ok": True})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            body = {}
        if path == "/play":
            url = body.get("url", "") if isinstance(body, dict) else ""
            res = PROXY.play(url)
            self._json(200 if res.get("ok") else 502, res)
            return
        if path == "/stop":
            stopped = PROXY.stop()
            log.info("停止会话 active=%s", stopped)
            self._json(200, {"ok": True, "stopped": stopped})
            return
        self._json(404, {"ok": False, "error": "not found"})


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("radio-proxy listening on 0.0.0.0:%d public=%s", PORT, BASE)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        PROXY.stop()


if __name__ == "__main__":
    main()
