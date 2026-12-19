#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""radiotk —— 全球网络电台收集与测试（仅 Python 标准库）

  collect   从 radio-browser.info 按标签/国家/名称收集候选电台
  test      并发测试候选（HLS 分片轮询 / 直连流读取），判定可达性、流类型与稳定性
            输出结果 JSON，并可导出 M3U 播放列表

示例：
  ./radiotk.py collect --tag "video game" --country US --limit 50 -o candidates.json
  ./radiotk.py test candidates.json --seconds 12 --workers 12 -o results.json --m3u stations.m3u
  ./radiotk.py test http://icecast.omroep.nl/radio1-bb-mp3
"""

import argparse
import concurrent.futures
import datetime
import json
import ssl
import sys
import time
import urllib.parse
import urllib.request

RB_API = "https://all.api.radio-browser.info/json/stations/search"
UA = "Mozilla/5.0 (radio-toolkit/1.0)"
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

MAX_PLAYLIST = 512 * 1024
MAX_SEGMENT = 4 * 1024 * 1024


# ---------------------------------------------------------------- collect

def cmd_collect(a):
    queries = []
    if a.tag:
        queries += [{"tag": t} for t in a.tag]
    if a.name:
        queries += [{"name": n} for n in a.name]
    if not queries:
        queries = [{}]
    out, seen = [], set()
    for q in queries:
        p = dict(q, hidebroken="true", order="clickcount", reverse="true",
                 limit=str(a.limit), bitrateMin=str(a.min_bitrate))
        if a.country:
            p["countrycode"] = a.country.upper()
        if a.language:
            p["language"] = a.language
        url = RB_API + "?" + urllib.parse.urlencode(p)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=20, context=SSL_CTX) as r:
                rows = json.load(r)
        except Exception as e:
            print(f"[collect] {q} 失败: {e}", file=sys.stderr)
            continue
        added = 0
        for s in rows:
            u = (s.get("url_resolved") or s.get("url") or "").strip()
            if not u or u in seen:
                continue
            seen.add(u)
            out.append({
                "name": (s.get("name") or "").strip(),
                "url": u,
                "country": s.get("countrycode") or s.get("country") or "",
                "tags": s.get("tags") or "",
                "codec": s.get("codec") or "",
                "bitrate": s.get("bitrate") or 0,
            })
            added += 1
        print(f"[collect] {q or 'top'} -> +{added} (累计 {len(out)})")
    target = a.output or "-"
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if target == "-":
        print(text)
    else:
        with open(target, "w", encoding="utf-8") as f:
            f.write(text + "\n")
        print(f"[collect] 写入 {target}: {len(out)} 条")


# ------------------------------------------------------------------ test

def _open(url, timeout=6.0, limit=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX)


def _read_limited(r, limit):
    data = r.read(limit)
    return data


def _seg_kind(b):
    if b[:1] == b"\x47":
        return "TS"
    if b[:2] in (b"\xff\xf1", b"\xff\xf9", b"\xff\xf0", b"\xff\xf8"):
        return "ADTS"
    if b[:3] == b"ID3":
        return "ID3"
    if b[:4] == b"OggS":
        return "OGG"
    return "?"


def _direct_kind(first, ctype):
    if first[:4] == b"OggS":
        return "OGG-FLAC" if b"fLaC" in first[:64] else "OGG"
    if first[:3] == b"ID3":
        return "MP3"
    if first[:2] in (b"\xff\xf1", b"\xff\xf9", b"\xff\xf0", b"\xff\xf8"):
        return "ADTS"
    if first[:1] == b"\xff" and (first[1] & 0xE0) == 0xE0:
        return "MP3"
    ct = (ctype or "").lower()
    if "mpeg" in ct or "mp3" in ct:
        return "MP3"
    if "aac" in ct:
        return "ADTS"
    if "ogg" in ct or "opus" in ct:
        return "OGG"
    if "mp4" in ct:
        return "MP4"
    if "html" in ct or first[:1] == b"<":
        return "HTML"
    return "?"


def _probe_hls(url, deadline, res):
    # 1) 拉取并解析清单（master 自动选第一路）
    t0 = time.time()
    with _open(url, 6) as r:
        txt = _read_limited(r, MAX_PLAYLIST).decode("utf-8", "ignore")
    res["latency_ms"] = int((time.time() - t0) * 1000)
    if "#EXTM3U" not in txt[:200]:
        res["error"] = "非 HLS 清单"
        res["status"] = "fail"
        return
    base = url
    if "#EXT-X-STREAM-INF" in txt:
        variants = [x.strip() for x in txt.splitlines() if x.strip() and not x.startswith("#")]
        if not variants:
            res["error"] = "master 无变体"
            res["status"] = "fail"
            return
        v = variants[0]
        if v.startswith("//"):
            res["proto_rel"] = True
            v = "https:" + v
        base = v if v.startswith("http") else urllib.parse.urljoin(url, v)
        with _open(base, 6) as r:
            txt = _read_limited(r, MAX_PLAYLIST).decode("utf-8", "ignore")
    lines = txt.splitlines()
    segs = [x.strip() for x in lines if x.strip() and not x.startswith("#")]
    if segs and segs[0].startswith("//"):
        res["proto_rel"] = True
    durs = [x for x in lines if x.startswith("#EXTINF:")]
    if durs:
        try:
            res["seg_dur"] = float(durs[0].split(":", 1)[1].split(",")[0])
        except Exception:
            pass
    seen, ok, fail, kinds, sizes = set(), 0, 0, set(), []
    errors = []
    while time.time() < deadline:
        try:
            with _open(base, 6) as r:
                cur = _read_limited(r, MAX_PLAYLIST).decode("utf-8", "ignore")
            cur_segs = [x.strip() for x in cur.splitlines() if x.strip() and not x.startswith("#")]
            if cur_segs and cur_segs[0].startswith("//"):
                res["proto_rel"] = True
            new = [s for s in cur_segs if s not in seen]
            if new:
                s = new[-1]
                seen.add(s)
                su = s if s.startswith("http") else urllib.parse.urljoin(base, s.replace("//", "https://", 1) if s.startswith("//") else s)
                with _open(su, 8) as r:
                    data = _read_limited(r, MAX_SEGMENT)
                k = _seg_kind(data)
                kinds.add(k)
                if data and k != "?":
                    ok += 1
                    sizes.append(len(data))
                elif data:
                    ok += 1
                    sizes.append(len(data))
                else:
                    fail += 1
                    errors.append("空分片")
        except Exception as e:
            fail += 1
            errors.append(type(e).__name__)
        if time.time() < deadline:
            time.sleep(1.0)
    res["kind"] = "HLS/" + ("+".join(sorted(kinds)) if kinds else "?")
    res["ok_segments"] = ok
    res["fail_segments"] = fail
    res["seg_kb"] = round(sum(sizes) / len(sizes) / 1024, 1) if sizes else 0
    if errors:
        res["error"] = ",".join(sorted(set(errors))[:3])
    res["status"] = "ok" if ok and not fail else ("warn" if ok else "fail")


def _probe_direct(url, deadline, res):
    t0 = time.time()
    total = 0
    kind, ctype = "?", ""
    err = None
    first_time = None
    try:
        with _open(url, 6) as r:
            ctype = r.headers.get("Content-Type", "")
            while time.time() < deadline:
                b = r.read(8192)
                if not b:
                    break
                if total == 0:
                    first_time = time.time()
                total += len(b)
    except Exception as e:
        err = type(e).__name__
    elapsed = (time.time() - (first_time or t0)) or 0.01
    res["latency_ms"] = int(((first_time or time.time()) - t0) * 1000)
    res["bytes"] = total
    if total:
        res["kbps"] = int(total * 8 / elapsed / 1000)
    # Content-Type 仅在拿到首字节时才能判断，这里用响应头 + 已读数据兜底
    if not err and not total:
        res["error"] = "无数据"
        res["status"] = "fail"
        return
    res["kind"] = "DIRECT/" + (res.get("kind") or "?")
    res["status"] = "ok" if total and not err else "warn"
    if err:
        res["error"] = err


def probe(name, url, seconds):
    res = {
        "name": name, "url": url, "status": "fail", "kind": "?",
        "latency_ms": None, "proto_rel": False, "error": None,
        "tested_at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
    }
    try:
        with _open(url, 6) as r:
            head = r.read(2048)
            ctype = r.headers.get("Content-Type", "")
        if head[:7] == b"#EXTM3U":
            _probe_hls(url, time.time() + seconds, res)
        else:
            res["kind"] = _direct_kind(head, ctype)
            if res["kind"] == "HTML":
                res["error"] = "返回 HTML"
                res["status"] = "fail"
            else:
                _probe_direct(url, time.time() + seconds, res)
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:80]}"
        res["status"] = "fail"
    return res


def _load_targets(targets):
    out = []
    for t in targets:
        if t.startswith(("http://", "https://")):
            out.append({"name": t, "url": t})
        else:
            with open(t, encoding="utf-8") as f:
                rows = json.load(f)
            for r in rows:
                if isinstance(r, str):
                    out.append({"name": r, "url": r})
                elif r.get("url"):
                    out.append({"name": r.get("name") or r["url"], "url": r["url"],
                                "country": r.get("country", ""), "tags": r.get("tags", "")})
    return out


def cmd_test(a):
    targets = _load_targets(a.targets)
    results = [None] * len(targets)

    def work(i, t):
        r = probe(t.get("name", t["url"]), t["url"], a.seconds)
        for k in ("country", "tags"):
            if t.get(k):
                r[k] = t[k]
        return i, r

    with concurrent.futures.ThreadPoolExecutor(a.workers) as ex:
        futs = [ex.submit(work, i, t) for i, t in enumerate(targets)]
        done = 0
        for f in concurrent.futures.as_completed(futs):
            i, r = f.result()
            results[i] = r
            done += 1
            print(f"[{done}/{len(targets)}] {r['status']:4} {r['kind']:14} {r['name'][:40]}", flush=True)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            f.write(json.dumps(results, ensure_ascii=False, indent=1) + "\n")
    good = [r for r in results if r["status"] in ("ok", "warn")]
    if a.m3u:
        with open(a.m3u, "w", encoding="utf-8") as f:
            f.write("#EXTM3U\n")
            for r in good:
                f.write(f"#EXTINF:-1,{r['name']}\n{r['url']}\n")
    cnt = {s: sum(1 for r in results if r["status"] == s) for s in ("ok", "warn", "fail")}
    print(f"完成: ok={cnt['ok']} warn={cnt['warn']} fail={cnt['fail']} / 共 {len(results)}")
    if a.json:
        print(f"结果: {a.json}")
    if a.m3u:
        print(f"播放列表: {a.m3u} ({len(good)} 台)")


# ------------------------------------------------------------------- cli

def main():
    ap = argparse.ArgumentParser(prog="radiotk", description="全球网络电台收集与测试")
    sub = ap.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("collect", help="从 radio-browser.info 收集候选")
    c.add_argument("--tag", action="append", help="标签，可多次（如 jazz、video game music）")
    c.add_argument("--name", action="append", help="按名称搜索，可多次")
    c.add_argument("--country", help="国家代码，如 US / GB / CN")
    c.add_argument("--language", help="语言，如 english / chinese")
    c.add_argument("--limit", type=int, default=50, help="每个查询条数上限")
    c.add_argument("--min-bitrate", type=int, default=64)
    c.add_argument("-o", "--output", help="输出 JSON（默认打印到 stdout）")
    c.set_defaults(func=cmd_collect)

    t = sub.add_parser("test", help="并发测试候选电台")
    t.add_argument("targets", nargs="+", help="候选 JSON 文件或 URL")
    t.add_argument("-s", "--seconds", type=int, default=12, help="每个源测试秒数")
    t.add_argument("-w", "--workers", type=int, default=12)
    t.add_argument("-o", "--json", dest="json", help="输出结果 JSON")
    t.add_argument("--m3u", help="输出通过电台的 M3U 播放列表")
    t.set_defaults(func=cmd_test)

    a = ap.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
