#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
电台流代理（可部署在局域网任意小主机，如 192.168.1.7:18080）

给只认绝对地址 / 容易停流的 HLS 播放器提供一个稳定的本地入口：
  POST /play   {"url": "上游 m3u8 或直连流"}  -> 起会话（自动识别 HLS / 直连流）
  POST /stop                         -> 停会话
  GET  /status                       -> 当前会话状态（就绪/缓冲/上游错误）
  GET  /live.m3u8                    -> 由本地缓存分片生成的直播清单（HLS 会话）
  GET  /seg/<seq>                    -> 缓存分片（TS / AAC 原样透传）

设计要点：
- HLS（m3u8）：master 自动选第一路；分片原样转发，不解码不转码；改写协议相对地址为绝对地址；失败持续重试。
- 直连流（MP3/AAC/OGG）：后台持续读上游进内存缓冲，/live.<ext> 按标称码率匀速吐给播放器，
  用 4–10 秒余量吸收上游抖动；上游断流自动重连；不解码不转码。
- 单会话模型：新 /play 自动顶掉旧会话。
"""

import concurrent.futures
import json
import logging
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("RADIO_PROXY_PORT", "18080"))
BASE = os.environ.get("RADIO_PROXY_PUBLIC", "http://192.168.1.7:18080").rstrip("/")
READY_TIMEOUT = float(os.environ.get("RADIO_PROXY_READY_TIMEOUT", "8"))
USER_AGENT = "Mozilla/5.0 (Linux; radio-toolkit-proxy)"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _first_existing(*paths):
    for p in paths:
        if os.path.exists(p):
            return p
    return paths[0]


STATIONS_FILE = os.environ.get("RADIO_PROXY_STATIONS") or _first_existing(
    os.path.join(BASE_DIR, "stations.json"),
    os.path.join(BASE_DIR, "..", "data", "stations.json"),
)
PROBES_FILE = os.environ.get("RADIO_PROXY_PROBES", os.path.join(BASE_DIR, "probes.json"))
UI_FILE = os.path.join(BASE_DIR, "ui.html")
PROBE_SECONDS = float(os.environ.get("RADIO_PROXY_PROBE_SECONDS", "6"))
SWEEP_ENABLED = os.environ.get("RADIO_PROXY_SWEEP", "1").lower() not in ("0", "false", "off", "no")
SWEEP_INTERVAL = float(os.environ.get("RADIO_PROXY_SWEEP_INTERVAL", "10"))
SWEEP_SKIP = float(os.environ.get("RADIO_PROXY_SWEEP_SKIP", "86400"))  # 部分/异常 1 天内检测过的跳过
SWEEP_SKIP_OK = float(os.environ.get("RADIO_PROXY_SWEEP_SKIP_OK", "604800"))  # 正常 7 天内检测过的跳过
SWEEP_DURING_PLAY = os.environ.get("RADIO_PROXY_SWEEP_DURING_PLAY", "1").lower() not in ("0", "false", "off", "no")
SWEEP_MIN_BUFFER = float(os.environ.get("RADIO_PROXY_SWEEP_MIN_BUFFER", "5"))  # 播放缓冲低于此秒数时不巡检
DIRECT_PREBUFFER = float(os.environ.get("RADIO_PROXY_DIRECT_PREBUFFER", "8"))   # 直连流缓冲余量秒数（也是起播延迟）
DIRECT_MAX_BUFFER = float(os.environ.get("RADIO_PROXY_DIRECT_MAX_BUFFER", "60"))  # 直连流缓冲上限秒数
DIRECT_DEFAULT_KBPS = float(os.environ.get("RADIO_PROXY_DIRECT_KBPS", "128"))  # 上游没给码率时的默认码率
SWEEP_STATE = {"last_at": None, "last_name": None, "last_status": None, "last_isolated": False}
RADIOTK_FILE = next((p for p in (os.path.join(BASE_DIR, "radiotk.py"),
                                 os.path.join(BASE_DIR, "..", "radiotk.py"))
                     if os.path.exists(p)), os.path.join(BASE_DIR, "radiotk.py"))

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
    kind = "hls"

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
            "kind": "hls",
            "url": self.src,
            "upstream_playlist": self.playlist_url,
            "entry": "/live.m3u8",
            "ready": self.ready.is_set(),
            "upstream_ok": self.upstream_ok,
            "segments_cached": n,
            "buffered_sec": round(buffered, 1),
            "last_error": self.last_error,
            "uptime_sec": round(time.time() - self.started, 1),
        }


DIRECT_READY_TIMEOUT = float(os.environ.get("RADIO_PROXY_DIRECT_READY_TIMEOUT", "25"))  # 直连流起播超时（含上游握手与预缓冲）
DIRECT_SOFT_READY = float(os.environ.get("RADIO_PROXY_DIRECT_SOFT_READY", "10"))  # 慢源兜底：等满该秒数且缓冲≥2s 也可起播
def _ext_for(ctype):
    ct = ctype or ""
    if "aac" in ct:
        return "aac"
    if "ogg" in ct or "opus" in ct:
        return "ogg"
    return "mp3"


class DirectSession:
    """直连流（MP3/AAC/OGG）中继：后台把上游读进内存缓冲，客户端按码率匀速取走。"""

    kind = "direct"

    def __init__(self, url):
        self.src = url
        self.ctype = "audio/mpeg"
        self.ext = "mp3"
        self.kbps = DIRECT_DEFAULT_KBPS
        self.rate = self.kbps * 1000.0 / 8.0          # 字节/秒
        self.prebuf_bytes = int(DIRECT_PREBUFFER * self.rate)
        self.max_bytes = int(DIRECT_MAX_BUFFER * self.rate)
        self.stop_ev = threading.Event()
        self.cond = threading.Condition()
        self.client_lock = threading.Lock()
        self.buf = bytearray()
        self.ready = threading.Event()
        self.upstream_ok = False
        self.last_error = ""
        self.started = time.time()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _apply_meta(self, ct, br):
        """按上游响应头校正内容类型 / 码率（仅在起播前、缓冲为空时调用）。"""
        if ct:
            if "mpegurl" in ct:
                raise ValueError("上游返回 m3u8 清单，需走 HLS 中继")
            if ct.startswith("audio/") or "ogg" in ct or "octet-stream" in ct:
                self.ctype = ct
                self.ext = _ext_for(ct)
        if br:
            try:
                kb = float(br)
            except (TypeError, ValueError):
                kb = 0.0
            if kb > 0:
                self.kbps = kb
                self.rate = kb * 1000.0 / 8.0
                self.prebuf_bytes = int(DIRECT_PREBUFFER * self.rate)
                self.max_bytes = int(DIRECT_MAX_BUFFER * self.rate)

    def _run(self):
        while not self.stop_ev.is_set():
            resp = None
            try:
                req = urllib.request.Request(self.src, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
                resp = urllib.request.urlopen(req, timeout=6.0, context=SSL_CTX)
                if not self.ready.is_set() and not self.buf:
                    self._apply_meta((resp.headers.get("Content-Type") or "").strip().lower(),
                                     resp.headers.get("icy-br") or resp.headers.get("ice-bitrate") or "")
                self.upstream_ok = True
                self.last_error = ""
                read = getattr(resp, "read1", resp.read)
                while not self.stop_ev.is_set():
                    chunk = read(4096)
                    if not chunk:
                        raise EOFError("上游关闭连接")
                    with self.cond:
                        while len(self.buf) >= self.max_bytes and not self.stop_ev.is_set():
                            self.cond.wait(0.5)
                        if self.stop_ev.is_set():
                            break
                        self.buf.extend(chunk)
                        if len(self.buf) >= self.prebuf_bytes or (
                            time.time() - self.started >= DIRECT_SOFT_READY and len(self.buf) >= 2 * self.rate
                        ):
                            self.ready.set()
                        self.cond.notify_all()
            except Exception as e:
                self.upstream_ok = False
                self.last_error = ("%s: %s" % (type(e).__name__, e))[:200]
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
            self.stop_ev.wait(1.0 if self.ready.is_set() else 0.3)

    def stream(self, write):
        """按标称码率把缓冲匀速写给客户端；写失败/会话停止即返回。"""
        with self.client_lock:
            pace_start = time.time()
            sent = 0
            while not self.stop_ev.is_set():
                with self.cond:
                    while not self.buf and not self.stop_ev.is_set():
                        self.cond.wait(1.0)
                    if self.stop_ev.is_set():
                        return
                    # 缓冲见底时先攒一点再发，把细碎断流合并成一次短停顿
                    if 0 < len(self.buf) < int(1.5 * self.rate):
                        deadline = time.time() + 4.0
                        while (len(self.buf) < int(3 * self.rate) and not self.stop_ev.is_set()
                               and time.time() < deadline):
                            self.cond.wait(0.3)
                        if self.stop_ev.is_set():
                            return
                    n = min(4096, len(self.buf))
                    chunk = bytes(self.buf[:n])
                    del self.buf[:n]
                    self.cond.notify_all()
                write(chunk)
                sent += len(chunk)
                delay = sent / self.rate - (time.time() - pace_start)
                if delay > 0.05:
                    time.sleep(min(delay, 1.0))
                elif delay < -0.5:
                    # 上游停顿后恢复：重置节拍基准，避免一次性追赶式突发送光缓冲
                    pace_start = time.time() - sent / self.rate

    def status(self):
        with self.cond:
            buf_len = len(self.buf)
        return {
            "active": True,
            "kind": "direct",
            "url": self.src,
            "upstream_playlist": self.src,
            "content_type": self.ctype,
            "kbps": round(self.kbps),
            "entry": "/live." + self.ext,
            "ready": self.ready.is_set(),
            "upstream_ok": self.upstream_ok,
            "buffered_sec": round(buf_len / self.rate, 1),
            "last_error": self.last_error,
            "uptime_sec": round(time.time() - self.started, 1),
        }


class RadioProxy:
    def __init__(self):
        self.session = None
        self.op_lock = threading.Lock()

    def _drop(self, s):
        if not s:
            return
        s.stop_ev.set()
        cond = getattr(s, "cond", None)
        if cond is not None:
            with cond:
                cond.notify_all()
        s.thread.join(timeout=2.0)

    def stop(self):
        with self.op_lock:
            s = self.session
            self.session = None
        if s:
            self._drop(s)
            return True
        return False

    def play(self, url, name=""):
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return {"ok": False, "error": "url 必须是 http(s) 地址"}
        name = str(name or "").strip()[:80]
        if not name:
            for st in load_stations():
                if isinstance(st, dict) and st.get("url") == url:
                    name = str(st.get("name") or "").strip()[:80]
                    break
        with self.op_lock:
            old = self.session
            self.session = None
        if old:
            self._drop(old)
        path = urllib.parse.urlsplit(url).path.lower()
        if ".m3u8" in path:
            s = Session(url)
        else:
            s = DirectSession(url)
        s.name = name
        with self.op_lock:
            self.session = s
        s.thread.start()
        ok = s.ready.wait(timeout=READY_TIMEOUT if s.kind == "hls" else DIRECT_READY_TIMEOUT)
        if not ok:
            err = s.last_error or "预缓冲超时"
            self.stop()
            log.warning("起播失败 %s: %s", url, err)
            return {"ok": False, "error": err}
        entry = "/live.m3u8" if s.kind == "hls" else "/live." + s.ext
        log.info("起播(%s) %s%s -> 预缓冲 %dms", s.kind, (name + " ") if name else "", url, int((time.time() - s.started) * 1000))
        return {
            "ok": True,
            "kind": s.kind,
            "name": name,
            "playlist": BASE + entry,
            "startup_ms": int((time.time() - s.started) * 1000),
        }

    def status(self):
        s = self.session
        if not s:
            return {"active": False}
        d = s.status()
        d["name"] = getattr(s, "name", "")
        return d


PROXY = RadioProxy()


# ---------------------------------------------------------------- 检测（供页面）

class ProbeStore:
    """把每个电台的最近一次检测结果落盘，重启后仍可查看。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.probing = set()
        self.data = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.data = d
        except Exception:
            self.data = {}

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except Exception as e:
            log.warning("保存检测结果失败: %s", e)

    def get(self, url):
        with self.lock:
            return self.data.get(url)

    def set(self, url, res):
        with self.lock:
            self.data[url] = res
            self._save()

    def all(self):
        with self.lock:
            return dict(self.data)


PROBES = ProbeStore(PROBES_FILE)
_stations_cache = {"mtime": None, "rows": []}


def load_stations():
    try:
        m = os.path.getmtime(STATIONS_FILE)
    except OSError:
        return []
    if _stations_cache["mtime"] != m:
        try:
            with open(STATIONS_FILE, "r", encoding="utf-8") as f:
                rows = json.load(f)
            _stations_cache["rows"] = rows if isinstance(rows, list) else []
            _stations_cache["mtime"] = m
        except Exception as e:
            log.warning("读取电台清单失败: %s", e)
    return _stations_cache["rows"]


def _probe_isolated(url, name, sec):
    """在独立子进程里以最低优先级跑 radiotk.probe，不占用代理进程的 GIL/CPU。"""
    fd, out = tempfile.mkstemp(prefix="rtk_", suffix=".json")
    os.close(fd)
    cmd = [sys.executable, RADIOTK_FILE, "test", url, "-s", str(int(sec)), "-w", "1", "-o", out]
    for tool, args in (("ionice", ["-c", "3", "-n", "7"]), ("nice", ["-n", "19"])):
        path = shutil.which(tool)
        if path:
            cmd = [path] + args + cmd
    try:
        subprocess.run(cmd, timeout=sec + 25, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       check=False)
        with open(out, "r", encoding="utf-8") as f:
            rows = json.load(f)
        if isinstance(rows, list) and rows:
            return rows[0]
        return None
    except Exception as e:
        log.warning("独立进程检测失败 %s: %s", url, e)
        return None
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


def do_probe(url, name="", seconds=None, isolated=False):
    """用 radiotk.probe 在本机（无代理）实测一个源，并记录结果。"""
    try:
        sec = float(seconds) if seconds else PROBE_SECONDS
    except Exception:
        sec = PROBE_SECONDS
    sec = max(2.0, min(sec, 30.0))
    PROBES.probing.add(url)
    res = None
    try:
        if isolated:
            res = _probe_isolated(url, name, sec)
        if not res and not isolated:
            if BASE_DIR not in sys.path:
                sys.path.insert(0, BASE_DIR)
            import radiotk
            res = radiotk.probe(name or url, url, sec)
    except Exception as e:
        res = None
        log.warning("检测异常 %s: %s", url, e)
    finally:
        PROBES.probing.discard(url)
    if not res:
        res = {
            "name": name or url, "url": url, "status": "fail", "kind": "?",
            "error": "独立进程检测超时或失败",
            "tested_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
    res["name"] = name or res.get("name") or url
    res["url"] = url
    res["source"] = "host"
    PROBES.set(url, res)
    return res


def build_overview():
    probes = PROBES.all()
    rows = []
    for st in load_stations():
        if not isinstance(st, dict) or not st.get("url"):
            continue
        row = dict(st)
        row["probe"] = probes.get(st["url"])
        row["probing"] = st["url"] in PROBES.probing
        rows.append(row)
    return {
        "now": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "port": PORT,
        "base": BASE,
        "proxy": PROXY.status(),
        "probing": sorted(PROBES.probing),
        "stations_count": len(rows),
        "stations": rows,
        "sweep": dict(SWEEP_STATE, enabled=SWEEP_ENABLED, interval=SWEEP_INTERVAL,
                      skip_seconds=SWEEP_SKIP, skip_ok_seconds=SWEEP_SKIP_OK,
                      during_play=SWEEP_DURING_PLAY,
                      min_buffer=SWEEP_MIN_BUFFER, playing=PROXY.session is not None,
                      paused=PROXY.session is not None and not _can_sweep()),
    }


def _can_sweep():
    """播放中是否允许巡检：允许时改用独立低优先级子进程，且缓冲充足。"""
    cur = PROXY.session
    if cur is None:
        return True
    if not SWEEP_DURING_PLAY:
        return False
    st = cur.status()
    return bool(st.get("upstream_ok") and (st.get("buffered_sec") or 0) >= SWEEP_MIN_BUFFER)


def _ts(val):
    try:
        return time.mktime(time.strptime(val, "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return 0.0


def _pick_next_station():
    """选最久未检测的一台；跳过 1 天内检测过的、正在检测的与当前代理会话的源。"""
    rows = [s for s in load_stations() if isinstance(s, dict) and s.get("url")]
    if not rows:
        return None
    probes = PROBES.all()
    cur = PROXY.session
    cur_url = cur.src if cur else None
    now = time.time()

    def stale(st):
        p = probes.get(st["url"])
        if not p:
            return True
        ts = _ts(p.get("tested_at") or "")
        skip = SWEEP_SKIP_OK if p.get("status") == "ok" else SWEEP_SKIP
        return skip <= 0 or (now - ts) >= skip

    cands = [s for s in rows if s["url"] not in PROBES.probing
             and s["url"] != cur_url and stale(s)]
    if not cands:
        return None

    def last_at(st):
        p = probes.get(st["url"])
        return (p or {}).get("tested_at") or ""

    return min(cands, key=last_at)


def sweep_loop():
    log.info("后台巡检启动：每 %.0fs 检测一台（RADIO_PROXY_SWEEP=0 可关闭）", SWEEP_INTERVAL)
    while True:
        t0 = time.time()
        try:
            if not _can_sweep():
                # 播放缓冲不足或关闭了播放期巡检：跳过本轮
                pass
            else:
                st = _pick_next_station()
                if st:
                    isolated = PROXY.session is not None
                    res = do_probe(st["url"], st.get("name") or "", isolated=isolated)
                    SWEEP_STATE.update(
                        last_at=res.get("tested_at"),
                        last_name=st.get("name"),
                        last_status=res.get("status"),
                        last_isolated=isolated,
                    )
        except Exception as e:
            log.warning("后台巡检异常: %s", e)
        time.sleep(max(1.0, SWEEP_INTERVAL - (time.time() - t0)))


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
            text = s.playlist_text() if s and getattr(s, "kind", "hls") == "hls" else None
            if not text:
                self._json(503, {"ok": False, "error": "尚未缓冲到分片"})
                return
            self._send(200, text, "application/vnd.apple.mpegurl")
            return
        m = re.match(r"^/live\.(mp3|aac|ogg)$", path)
        if m:
            s = PROXY.session
            if not s or getattr(s, "kind", "") != "direct":
                self._json(503, {"ok": False, "error": "当前不是直连流会话"})
                return
            self.close_connection = True
            self.send_response(200)
            self.send_header("Content-Type", s.ctype or "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            try:
                s.stream(self.wfile.write)
            except Exception:
                pass
            return
        m = re.match(r"^/seg/(\d+)$", path)
        if m:
            s = PROXY.session
            data = s.segment(int(m.group(1))) if s and getattr(s, "kind", "hls") == "hls" else None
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
        if path in ("/", "/ui", "/ui/"):
            try:
                with open(UI_FILE, "rb") as f:
                    html = f.read()
            except OSError:
                self._json(404, {"ok": False, "error": "ui.html 未部署"})
                return
            self._send(200, html, "text/html; charset=utf-8")
            return
        if path == "/api/overview":
            self._json(200, build_overview())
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
            name = body.get("name", "") if isinstance(body, dict) else ""
            res = PROXY.play(url, name)
            self._json(200 if res.get("ok") else 502, res)
            return
        if path == "/stop":
            stopped = PROXY.stop()
            log.info("停止会话 active=%s", stopped)
            self._json(200, {"ok": True, "stopped": stopped})
            return
        if path == "/probe":
            urls = body.get("urls") if isinstance(body, dict) else None
            if isinstance(urls, list):
                names = body.get("names") if isinstance(body.get("names"), dict) else {}
                targets = [u for u in urls if isinstance(u, str) and u.startswith(("http://", "https://"))][:32]
                if not targets:
                    self._json(400, {"ok": False, "error": "urls 为空或非法"})
                    return
                seconds = body.get("seconds")
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(targets))) as ex:
                    results = list(ex.map(lambda u: do_probe(u, str(names.get(u, "")), seconds), targets))
                self._json(200, {"ok": True, "results": results})
                return
            url = body.get("url", "") if isinstance(body, dict) else ""
            if not isinstance(url, str) or not url.startswith(("http://", "https://")):
                self._json(400, {"ok": False, "error": "url 必须是 http(s) 地址"})
                return
            res = do_probe(url, str(body.get("name", "")), body.get("seconds"))
            self._json(200, res)
            return
        self._json(404, {"ok": False, "error": "not found"})


def main():
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("radio-proxy listening on 0.0.0.0:%d public=%s", PORT, BASE)
    if SWEEP_ENABLED:
        threading.Thread(target=sweep_loop, name="sweep", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        PROXY.stop()


if __name__ == "__main__":
    main()
