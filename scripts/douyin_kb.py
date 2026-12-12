#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""douyin_kb.py —— 输入一个抖音主页链接，把该博主全部视频转成文案，落成本地知识库。

纯 HTTP 采集（dtk 签名器，a_bogus），浏览器只在取 cookie 时用一次。

用法:
    python douyin_kb.py build  --url "https://www.douyin.com/user/MS4wLjABAAAA..." --out ./知识库
    python douyin_kb.py build  --url "https://v.douyin.com/xxxxxxx/" --out ./知识库 --limit 2
    python douyin_kb.py build  --url "..." --dry-run          # 只列清单，不下载不转写
    python douyin_kb.py cookie --refresh                      # 刷新登录 cookie
"""
import argparse
import asyncio
import datetime
import json
import os
import re
import subprocess
import sys
import time

# Windows 老控制台编码（cp936/cp1252）遇到 ✅/→ 会直接抛 UnicodeEncodeError，这里只放宽错误处理，
# 不改编码（换编码反而会让中文变乱码）。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(errors="replace")
    except Exception:
        pass

if sys.version_info < (3, 12):
    raise SystemExit("需要 Python 3.12+（内置签名器用到 enum.StrEnum / PEP 695 泛型）")

__version__ = "1.2.0"
STATE_SCHEMA = 2

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "vendor"))

import httpx
from dtk.core.types import Platform
from dtk.platforms.douyin.endpoints import DouyinAPIEndpoints as EP
from dtk.platforms.douyin.params import author_posts_params, content_detail_params
from dtk.signing.base import RequestSpec, SigningSession, StaticFingerprint
from dtk.signing.native.signer import NativeSigner

# dtk 默认打 debug 日志，压到 WARNING 免得刷屏
try:
    import logging as _logging

    import structlog as _structlog
    _structlog.configure(wrapper_class=_structlog.make_filtering_bound_logger(_logging.WARNING))
except Exception:
    pass

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HOME = os.path.expanduser("~")
COOKIE_FILE = os.environ.get("DOUYIN_KB_COOKIE") or os.path.join(HOME, ".douyin-kb", "cookie.json")
CDP_ENDPOINT = "http://127.0.0.1:9333"
ASR_PROMPT = "以下是普通话口播，可能涉及跨境电商、独立站、AI、RPA、供应链、选品。"


_LOG_FP = None


def set_log_file(path):
    """可选：把同样的输出追加写进日志文件（定时任务排查用）。"""
    global _LOG_FP
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    _LOG_FP = open(path, "a", encoding="utf-8")


def log(*a):
    line = " ".join(str(x) for x in a)
    print(line, flush=True)
    if _LOG_FP:
        _LOG_FP.write(line + "\n")
        _LOG_FP.flush()


# ---------------------------------------------------------------- 链接解析
def resolve_target(text):
    """解析输入，返回 ("user", sec_uid) 或 ("video", aweme_id)。

    支持：主页链接、主页短链、单条视频链接（后续用详情接口反查作者）、
    含链接的分享口令、裸 sec_uid。
    """
    text = (text or "").strip()
    if re.fullmatch(r"MS4wLjABAAAA[\w\-]{10,}", text):
        return "user", text

    m = re.search(r"https?://[^\s\u4e00-\u9fa5]+", text)
    url = m.group(0).rstrip("/") if m else None
    if not url:
        raise SystemExit("没找到链接。请贴抖音主页链接，例如 https://www.douyin.com/user/MS4wLjABAAAA...")

    def pick(u):
        if "/user/" in u:
            uid = u.split("/user/")[1].split("?")[0].split("/")[0]
            if uid.startswith("MS4w"):
                return "user", uid
        for key in ("/video/", "/note/"):
            if key in u:
                vid = u.split(key)[1].split("?")[0].split("/")[0]
                if vid.isdigit():
                    return "video", vid
        return None

    got = pick(url)
    if got:
        return got

    # 短链：跟随跳转，从最终地址或跳转链里抠
    log(f"解析短链 {url} …")
    with httpx.Client(follow_redirects=True, timeout=20, headers={"User-Agent": UA}) as c:
        r = c.get(url)
        cands = [str(r.url)] + [str(h.headers.get("location", "")) for h in r.history]
    for u in cands:
        got = pick(u)
        if got:
            return got
    raise SystemExit("短链解析失败（可能已过期）。请直接贴主页地址 https://www.douyin.com/user/MS4w... ，或单条视频地址。")


# ---------------------------------------------------------------- cookie
def load_cookie(path=None):
    path = path or COOKIE_FILE
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return {k: v for k, v in json.load(f).items() if k}
        except Exception:
            return {}
    return {}


def save_cookie(ck, path=None):
    path = path or COOKIE_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ck, f, ensure_ascii=False, indent=1)
    log(f"cookie 已保存 → {path}（{len(ck)} 条）")


def cookie_from_cdp():
    """从已登录的 CloakBrowser（9333）读 cookie —— 唯一能拿到全量历史的方式。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {}
    try:
        with sync_playwright() as p:
            b = p.chromium.connect_over_cdp(CDP_ENDPOINT, timeout=8000)
            cks = {}
            for ctx in b.contexts:
                for c in ctx.cookies():
                    if c.get("name") and "douyin" in (c.get("domain") or ""):
                        cks[c["name"]] = c["value"]
            return cks
    except Exception:
        return {}


def cookie_from_harvest():
    """没有登录态浏览器时兜底：开一个 headless 首页拿匿名 cookie（只能看最新 20 条）。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {}
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx = b.new_context(user_agent=UA, viewport={"width": 1440, "height": 900}, locale="zh-CN")
            pg = ctx.new_page()
            pg.goto("https://www.douyin.com/", wait_until="domcontentloaded", timeout=60000)
            pg.wait_for_timeout(6000)
            cks = {c["name"]: c["value"] for c in ctx.cookies() if c.get("name")}
            b.close()
            return cks
    except Exception as e:
        log(f"浏览器取 cookie 失败：{e}")
        return {}


def get_cookie(refresh=False, path=None):
    """取 cookie：优先本地文件；无登录态时尝试 CloakBrowser(9333)，再兜底 headless。"""
    path = path or COOKIE_FILE
    ck = {} if refresh else load_cookie(path)
    if ck and ck.get("sessionid"):
        log(f"复用本地 cookie（有登录态，{len(ck)} 条）")
        return ck
    if ck:
        log(f"本地 cookie {len(ck)} 条但无 sessionid，先看看 9333 有没有登录态")
    cdp = cookie_from_cdp()
    if cdp.get("sessionid"):
        log("从 CloakBrowser(9333) 读到登录态 cookie")
        save_cookie(cdp, path)
        return cdp
    if ck:
        log(f"复用本地 cookie（{len(ck)} 条，⚠ 无 sessionid：只能取最新 1 页）")
        return ck
    log("9333 上没有登录态浏览器，尝试 headless 匿名取 cookie")
    ck2 = cookie_from_harvest()
    if ck2 and not os.path.exists(path):
        # 不拿匿名 cookie 覆盖已有文件：那份文件可能是已失效的登录态，留着才对得上设备指纹
        save_cookie(ck2, path)
    return ck2 or ck


async def retry_with_fresh_cookie(cli, ck, ck_path, fn):
    """先用手上的 cookie 跑 fn；失败就尝试从浏览器续期一次。

    返回 (可用 client 或 None, 当前 cookie, fn 结果 或 None)。
    """
    res = await fn(cli)
    if res is not None:
        return cli, ck, res
    await cli.close()
    if os.environ.get("DOUYIN_KB_NO_AUTO_COOKIE"):
        return None, ck, None
    log("请求失败，尝试自动续期 cookie（CloakBrowser 9333 需开着且已登录抖音）…")
    try:
        ck2 = get_cookie(True, ck_path)
    except Exception as e:
        log(f"自动续期异常：{e}")
        ck2 = {}
    if not ck2 or not ck2.get("sessionid") or ck2 == ck:
        log("没拿到新的登录态（浏览器没开或没登录），保持原样")
        return None, ck, None
    cli2 = Client(ck2)
    res2 = await fn(cli2)
    if res2 is None:
        await cli2.close()
        return None, ck2, None
    log(f"cookie 已自动续期（{len(ck2)} 条），继续")
    return cli2, ck2, res2


# ---------------------------------------------------------------- 采集
def slim(item):
    v = item.get("video") or {}
    st = item.get("statistics") or {}
    return {
        "aweme_id": item.get("aweme_id"),
        "desc": (item.get("desc") or "").strip(),
        "create_time": item.get("create_time"),
        "duration_ms": v.get("duration"),
        "likes": st.get("digg_count") or 0,
        "collects": st.get("collect_count") or 0,
        "comments": st.get("comment_count") or 0,
        "play_url": ((v.get("play_addr") or {}).get("url_list") or [None])[0],
        "is_image": bool(item.get("images")),
    }


class Client:
    def __init__(self, cookie):
        self.cookie = cookie
        self.ck = "; ".join(f"{k}={v}" for k, v in cookie.items())
        self.signer = NativeSigner(Platform.DOUYIN)
        self.fp = StaticFingerprint(user_agent=UA, browser_platform="Win32",
                                    screen_width=1440, screen_height=900)
        self.sess = SigningSession(cookies=cookie)
        self.http = httpx.AsyncClient(timeout=30, headers={"User-Agent": UA,
                                                           "Referer": "https://www.douyin.com/"})

    async def get(self, url, params, retries=3):
        self.last_status, self.last_body = None, ""
        for attempt in range(retries):
            try:
                s = await self.signer.sign(RequestSpec.get(url, params, {"User-Agent": UA}),
                                           self.fp, self.sess)
                r = await self.http.get(f"{url}?{s.query}", headers={"Cookie": self.ck})
                self.last_status = r.status_code
                self.last_body = (r.text or "")[:300]
                if r.status_code == 200 and r.text.strip():
                    j = r.json()
                    if j.get("aweme_list") or j.get("aweme_detail"):
                        return j
                elif r.status_code in (401, 403):
                    # 风控/登录态失效：重试只会多挨三次 403，直接交给 explain_block
                    return None
                elif r.status_code == 429:
                    await asyncio.sleep(10 * (attempt + 1))   # 限流：拉长退避
                    continue
            except Exception as e:
                self.last_body = f"{type(e).__name__}: {e}"[:300]
            await asyncio.sleep(2 * (attempt + 1))
        return None

    async def close(self):
        await self.http.aclose()


def explain_block(cli, body=""):
    """把“接口返回空”翻译成能直接照做的处置建议。"""
    st = getattr(cli, "last_status", None)
    body = body or getattr(cli, "last_body", "") or ""
    if st == 403 or "ArgusSecurityPlugin" in body or "Blocked" in body:
        return ("被风控拦截(403)：要么 a_bogus 签名失效（需更新 vendor/dtk），"
                "要么 cookie 与设备指纹不匹配（换回原来那台机器的 cookie 再试）")
    if st == 200 and not body.strip():
        return "接口返回空包：cookie 已过期或没有登录态 → 重新登录抖音后跑 cookie --refresh"
    if st in (401, 403) or "login" in body.lower():
        return "登录态失效：重新登录抖音后跑 cookie --refresh"
    if st is None:
        return f"请求全部失败（网络/DNS/代理）：{body[:120]}"
    return f"接口异常 HTTP {st}：{body[:160]}"


async def fetch_all(cli, sec_uid, cap=2000):
    """全量翻页。翻页能力取决于 cookie 是否有登录态（sessionid）。

    返回 (作品列表, 错误说明, 作者昵称)；首包顺带取作者名，省一次请求。
    """
    out, cursor, page, seen, author = [], "0", 0, set(), None
    while True:
        j = await cli.get(EP.USER_POST, author_posts_params(sec_user_id=sec_uid, cursor=cursor, count=20))
        if not j:
            if page == 0:
                return None, explain_block(cli), None
            log(f"  第{page+1}页无数据，停止翻页")
            break
        raw = j.get("aweme_list") or []
        if author is None and raw:
            author = (raw[0].get("author") or {}).get("nickname") or None
        batch = [slim(x) for x in raw]
        page += 1
        new = [b for b in batch if b["aweme_id"] not in seen]
        for b in new:
            seen.add(b["aweme_id"])
        out.extend(new)
        log(f"  第{page}页 +{len(new)}  累计 {len(out)}")
        has_more = j.get("has_more")
        nxt = str(j.get("max_cursor") or "0")
        if not new or not has_more or nxt == cursor or len(out) >= cap:
            break
        cursor = nxt
        await asyncio.sleep(1.2)
    return out, None, author


# ---------------------------------------------------------------- 下载 + 转写
def download(url, dst):
    """纯 httpx 流式下载，不依赖系统 curl（PATH 里没有 curl 的环境也能跑）。

    用 Content-Length 校验完整性，避免把被截断的残片当成功。
    """
    if os.path.exists(dst) and os.path.getsize(dst) > 1024 * 100:
        return True
    if not url:
        return False
    tmp = dst + ".part"
    try:
        with httpx.Client(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=True,
                          headers={"User-Agent": UA, "Referer": "https://www.douyin.com/"}) as c:
            with c.stream("GET", url) as r:
                r.raise_for_status()
                expected = int(r.headers.get("content-length") or 0)
                got = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1024 * 256):
                        f.write(chunk)
                        got += len(chunk)
        size = os.path.getsize(tmp)
        if expected and size != expected:
            raise RuntimeError(f"下载不完整：{size}/{expected} 字节")
        os.replace(tmp, dst)
    except Exception as e:
        log(f"  下载异常：{e}")
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
    return os.path.getsize(dst) > 1024 * 100


def find_ffmpeg():
    """ffmpeg 定位：环境变量 → PATH → 常见安装位置（Windows 下 PATH 常被裁掉）。"""
    env = os.environ.get("DOUYIN_KB_FFMPEG")
    if env and os.path.exists(env):
        return env
    import shutil
    for name in ("ffmpeg", "ffmpeg.exe"):
        p = shutil.which(name)
        if p:
            return p
    cands = [
        os.path.join(HOME, ".local", "bin", "ffmpeg.exe"),
        os.path.join(HOME, ".local", "bin", "ffmpeg"),
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"D:\ffmpeg\bin\ffmpeg.exe",
        "/usr/bin/ffmpeg",
        "/usr/local/bin/ffmpeg",
    ]
    for p in cands:
        if os.path.exists(p):
            return p
    raise RuntimeError("找不到 ffmpeg。装一个，或用环境变量 DOUYIN_KB_FFMPEG 指定全路径。")


def load_asr(model_size, download_root):
    import opencc
    from faster_whisper import WhisperModel
    model = WhisperModel(model_size, device="cpu", compute_type="int8", download_root=download_root)
    return model, opencc.OpenCC("t2s")


def transcribe(path, model, beam=5):
    """beam=5 质量优先；beam=1 批量时约快一倍，个别字词会有差异。"""
    import numpy as np
    pcm = subprocess.run([find_ffmpeg(), "-v", "error", "-i", path, "-f", "s16le",
                          "-ac", "1", "-ar", "16000", "-"], capture_output=True, check=True).stdout
    if not pcm:
        return []
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
    segs, _ = model.transcribe(audio, language="zh", vad_filter=True, beam_size=beam,
                               initial_prompt=ASR_PROMPT)
    return [{"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip()} for s in segs]


def normalize(t):
    """whisper 中文输出常见的小逗号/多余符号，统一成全角标点。"""
    t = t.replace("﹐", "，").replace("﹑", "、").replace("﹒", "。")
    t = re.sub(r"(?<=[\u4e00-\u9fa5])\s*,\s*", "，", t)
    t = re.sub(r"\s*,\s*(?=[\u4e00-\u9fa5])", "，", t)
    t = re.sub(r"[，]{2,}", "，", t)
    t = re.sub(r"^[，、。\s]+", "", t)
    return t


BULLET_RE = re.compile(r"^[\-–—•·]\s*")


def paragraphs(rows, cc, gap=1.2, maxlen=220):
    """按停顿和长度切自然段，避免整篇一坨。

    whisper 偶尔会在段首吐 "- " 之类的项目符号（beam=1 时更常见），这里统一剥掉。
    """
    out, buf, n, last = [], [], 0, 0.0
    for r in rows:
        if buf and (r["start"] - last > gap or n >= maxlen):
            out.append("".join(buf))
            buf, n = [], 0
        t = BULLET_RE.sub("", normalize(cc.convert(r["text"]))).strip()
        buf.append(t)
        n += len(t)
        last = r["end"]
    if buf:
        out.append("".join(buf))
    return [p for p in (x.strip() for x in out) if p]


def safe(name):
    return re.sub(r'[\\/:*?"<>|\n\r\t#,，。！？]', "_", name).strip("_ ")[:50] or "untitled"


def title_of(p):
    t = re.split(r"[#\n]", p.get("desc") or "")[0].strip()
    return (t or p["aweme_id"])[:60]


def build_md(p, account):
    ymd = datetime.datetime.fromtimestamp(p["create_time"]).strftime("%Y-%m-%d") if p.get("create_time") else ""
    return f"""---
博主: {account}
视频ID: {p['aweme_id']}
标题: {title_of(p)}
点赞: {p.get('likes')}
收藏: {p.get('collects')}
评论: {p.get('comments')}
时长: {(p.get('duration_ms') or 0)/1000:.0f}秒
发布时间: {ymd}
链接: https://www.douyin.com/video/{p['aweme_id']}
采集方式: dtk 签名接口 + faster-whisper + 繁转简
抓取时间: {datetime.date.today()}
---

# {title_of(p)}

""" + "\n\n".join(normalize(p) for p in (p.get("paras") or [])) + "\n"


# ---------------------------------------------------------------- 渲染知识库
def atomic_write(path, text):
    """先写 .tmp 再替换，单个文件不会出现半截内容。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def unique_name(base, used, aid=""):
    """同名标题不互相覆盖：撞名时补视频ID尾号，再撞就加序号。"""
    if base not in used:
        used.add(base)
        return base
    stem = base[:-3]
    tail = f"-{aid[-6:]}" if aid else ""
    name = f"{stem}{tail or '-2'}.md"
    n = 2
    while name in used:
        name = f"{stem}{tail}-{n}.md" if tail else f"{stem}-{n}.md"
        n += 1
    used.add(name)
    return name


def render(ws, account, state):
    """把 state 渲染成知识库。

    1.1.0 起：只写内容有变化的文件（其余保留原 mtime）；全部写成功后才删旧文件，
    中途崩了也不会出现目录被清空的窗口。
    """
    md_dir = os.path.join(ws, "01-原文文案")
    os.makedirs(md_dir, exist_ok=True)
    man_path = os.path.join(ws, "_state", "manifest.json")
    os.makedirs(os.path.dirname(man_path), exist_ok=True)
    old = []
    if os.path.exists(man_path):
        try:
            with open(man_path, encoding="utf-8") as f:
                old = json.load(f)
        except Exception:
            old = []
    if not isinstance(old, list):
        old = []

    done = [v for v in state["videos"].values() if v.get("paras")]
    done.sort(key=lambda v: (-(v.get("likes") or 0), -(v.get("create_time") or 0)))
    used, written, rows = set(), [], []
    for i, v in enumerate(done, 1):
        base = f"{i:02d}-{safe(title_of(v))}.md"
        fn = unique_name(base, used, v.get("aweme_id") or "")
        content = build_md(v, account)
        path = os.path.join(md_dir, fn)
        same = False
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    same = f.read() == content
            except Exception:
                same = False
        if not same:
            atomic_write(path, content)
        written.append(fn)
        v["file"] = fn
        ymd = datetime.datetime.fromtimestamp(v["create_time"]).strftime("%Y-%m-%d") if v.get("create_time") else ""
        rows.append(f"| {i:02d} | {title_of(v)} | {v.get('likes')} | {v.get('collects')} | "
                    f"{v.get('comments')} | {(v.get('duration_ms') or 0)//1000}s | {ymd} | {v['aweme_id']} |")

    total_chars = sum(sum(len(x) for x in (v.get("paras") or [])) for v in done)
    idx = [f"# {account} 视频文案清单", "",
           f"- 博主主页: https://www.douyin.com/user/{state['sec_uid']}",
           f"- 入库条数: {len(done)} 条（失败/跳过的见 _state/state.json）",
           f"- 累计字数: {total_chars} 字",
           f"- 更新日期: {datetime.date.today()}",
           "- 编号规则: 按点赞数从高到低（新视频插队会整体顺延，视频ID 不变）",
           "",
           "| 编号 | 标题 | 点赞 | 收藏 | 评论 | 时长 | 发布 | 视频ID |",
           "|---|---|---|---|---|---|---|---|"] + rows
    atomic_write(os.path.join(ws, "00-视频清单.md"), "\n".join(idx) + "\n")

    # 新文件都落好了，再清理已经不在清单里的旧文件
    for fn in old:
        if fn in used:
            continue
        fp = os.path.join(md_dir, fn)
        try:
            if os.path.exists(fp):
                os.remove(fp)
        except OSError:
            pass
    atomic_write(man_path, json.dumps(written, ensure_ascii=False, indent=1))
    return len(done), total_chars


# ---------------------------------------------------------------- 状态文件
def _duration_seconds(v):
    """兼容老状态里的三种写法：14:21 / 728084(毫秒) / 861(秒)。"""
    d = v.get("duration")
    if isinstance(d, bool) or d in (None, ""):
        return 0
    if isinstance(d, (int, float)):
        return int(d / 1000) if d > 10000 else int(d)
    if isinstance(d, str):
        if ":" in d:
            try:
                m, s = d.split(":")[:2]
                return int(m) * 60 + int(s)
            except Exception:
                return 0
        if d.isdigit():
            n = int(d)
            return int(n / 1000) if n > 10000 else n
    return 0


def load_state(path):
    """读 state.json 并做轻量迁移：统一成 duration_ms，写入 schema 版本。"""
    st = {"videos": {}}
    if os.path.exists(path):
        try:
            st = json.load(open(path, encoding="utf-8"))
        except Exception:
            st = {"videos": {}}
    vids = st.setdefault("videos", {})
    for v in vids.values():
        if not v.get("duration_ms"):
            sec = _duration_seconds(v)
            if sec:
                v["duration_ms"] = sec * 1000
    st["schema"] = STATE_SCHEMA
    return st


def prioritize(items, pinned=None):
    """用户贴的是单条视频链接时，把这条排到最前（--limit 1 才符合直觉）。"""
    if not pinned:
        return items
    return sorted(items, key=lambda x: 0 if x.get("aweme_id") == pinned else 1)


def cleanup_leftovers(ws, max_age=3600):
    """清掉上次被强杀留下的 .part/.tmp（超过 1 小时才算残留，不干扰并发任务）。"""
    now = time.time()
    for d in ("01-原文文案", "_cache/audio", "_state"):
        full = os.path.join(ws, d)
        if not os.path.isdir(full):
            continue
        for fn in os.listdir(full):
            if not fn.endswith((".part", ".tmp")):
                continue
            fp = os.path.join(full, fn)
            try:
                if now - os.path.getmtime(fp) > max_age:
                    os.remove(fp)
                    log(f"  清理残留 {d}/{fn}")
            except OSError:
                pass


# ---------------------------------------------------------------- 接管旧知识库
FM_RE = re.compile(r"^---\s*\n(.*?)\n---\s*\n", re.S)


def parse_meta(text):
    """拆出 md 的 YAML 头（只认 `键: 值`，不引第三方 yaml）。"""
    m = FM_RE.match(text)
    if not m:
        return {}, text
    meta = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta, text[m.end():]


def parse_count(v):
    """'8.5万' / '142,755' / '1.2k' → 整数。"""
    s = str(v or "").replace(",", "").strip()
    mult = 1
    for unit, mu in (("万", 10000), ("w", 10000), ("W", 10000),
                     ("千", 1000), ("k", 1000), ("K", 1000)):
        if s.endswith(unit):
            mult, s = mu, s[:-len(unit)]
            break
    m = re.search(r"\d+(?:\.\d+)?", s)
    return int(float(m.group()) * mult) if m else 0


def body_paras(body):
    """取「## 全文」之后的正文，按空行分段；遇到下一个二级标题就停。"""
    m = re.search(r"^##\s*全文\s*$", body, re.M)
    seg = body[m.end():] if m else body
    seg = re.split(r"^##\s+", seg, maxsplit=1, flags=re.M)[0]
    out = []
    for block in re.split(r"\n\s*\n", seg):
        t = block.strip()
        if not t or t.startswith("#") or t.startswith(">"):
            continue
        out.append(re.sub(r"\s*\n\s*", " ", t))
    return out


def adopt(ws, account=None):
    """把旧版知识库的 01-原文文案/*.md 接管进 state，之后就能增量更新、统一编号。"""
    ws = os.path.abspath(ws)
    md_dir = os.path.join(ws, "01-原文文案")
    if not os.path.isdir(md_dir):
        log(f"没有目录：{md_dir}")
        return 2
    state_path = os.path.join(ws, "_state", "state.json")
    man_path = os.path.join(ws, "_state", "manifest.json")
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    state = load_state(state_path)
    vids = state.setdefault("videos", {})
    man = []
    if os.path.exists(man_path):
        try:
            with open(man_path, encoding="utf-8") as f:
                man = json.load(f)
        except Exception:
            man = []
    man = man if isinstance(man, list) else []

    added = skipped = 0
    name = account or state.get("account") or ""
    for fn in sorted(os.listdir(md_dir)):
        if not fn.endswith(".md"):
            continue
        with open(os.path.join(md_dir, fn), encoding="utf-8-sig") as f:
            text = f.read()
        meta, body = parse_meta(text)
        aid = (meta.get("视频ID") or "").strip()
        if not aid:
            log(f"  跳过（没有视频ID）：{fn}")
            skipped += 1
            continue
        if aid in vids and vids[aid].get("paras"):
            skipped += 1
            continue
        name = name or meta.get("博主") or ""
        paras = body_paras(body)
        vids[aid] = {
            "aweme_id": aid,
            "desc": meta.get("标题") or re.sub(r"^\d+-|\.md$", "", fn),
            "create_time": 0,
            "duration_ms": _duration_seconds({"duration": meta.get("时长")}) * 1000,
            "likes": parse_count(meta.get("点赞")),
            "collects": parse_count(meta.get("收藏")),
            "comments": parse_count(meta.get("评论")),
            "paras": paras,
        }
        if fn not in man:
            man.append(fn)
        added += 1

    state["account"] = name or "未命名"
    atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=1))
    atomic_write(man_path, json.dumps(man, ensure_ascii=False, indent=1))
    log(f"接管完成：新增 {added} 条，跳过 {skipped} 条，state 共 {len(vids)} 条")
    log("下一步跑 build 会按点赞统一重排编号；旧的同名文件会被安全替换。")
    return 0


def merge_online(vids, items):
    """用线上元数据补齐已有条目（收藏/评论/时长/发布时间等），但保留已转写的 paras。"""
    n = 0
    for x in items:
        aid = x["aweme_id"]
        if aid in vids and vids[aid].get("paras"):
            vids[aid] = {**vids[aid], **x, "paras": vids[aid]["paras"]}
            n += 1
    return n


# ---------------------------------------------------------------- 主流程
async def run_build(args, ck, ck_path):
    ws = os.path.abspath(args.out)
    for d in ("01-原文文案", "_cache/audio", "_state"):
        os.makedirs(os.path.join(ws, d), exist_ok=True)
    cleanup_leftovers(ws)
    state_path = os.path.join(ws, "_state", "state.json")
    state = load_state(state_path)
    vids = state.setdefault("videos", {})

    stale = [f for f in os.listdir(os.path.join(ws, "01-原文文案")) if f.endswith(".md")]
    if stale and not vids:
        raise SystemExit(
            f"{ws}\\01-原文文案 里已有 {len(stale)} 个 md，但 _state/state.json 是空的。\n"
            f"这像是旧版知识库；直接 build 会重抓全部并产生重复编号。\n"
            f"先接管：python douyin_kb.py adopt --out \"{ws}\"，然后再 build。")

    kind, val = resolve_target(args.url)

    cli = Client(ck)
    if kind == "video":
        # 单条视频链接：用详情接口反查作者，再按作者整体采集
        log(f"这是单条视频 {val}，反查作者…")

        async def _detail(c):
            d = await c.get(EP.POST_DETAIL, content_detail_params(aweme_id=val))
            au = ((d or {}).get("aweme_detail") or {}).get("author") or {}
            return d if au.get("sec_uid") else None

        cli, ck, d = await retry_with_fresh_cookie(cli, ck, ck_path, _detail)
        if d is None:
            raise SystemExit("视频详情拿不到作者信息（cookie 失效，自动续期也没成功）。"
                             "请直接贴主页地址，或先跑 cookie --refresh。")
        au = ((d or {}).get("aweme_detail") or {}).get("author") or {}
        sec_uid = au.get("sec_uid")
        log(f"作者：{au.get('nickname')}  {sec_uid}")
    else:
        sec_uid = val
    state["sec_uid"] = sec_uid
    log(f"sec_user_id: {sec_uid}")

    last_err = {"msg": ""}

    async def _posts(c):
        its, e, au2 = await fetch_all(c, sec_uid)
        if its is None:
            last_err["msg"] = e
            return None
        return its, e, au2

    cli, ck, res = await retry_with_fresh_cookie(cli, ck, ck_path, _posts)
    if res is None:
        raise SystemExit(f"采集失败：{last_err['msg'] or 'cookie 失效且自动续期没成功'}")
    items, err, author = res
    name = args.account or author or sec_uid[-8:]
    await cli.close()
    state["account"] = name

    log(f"账号：{name}")
    log(f"线上作品 {len(items)} 条（图文 {sum(1 for x in items if x['is_image'])} 条会被跳过）")

    # 接管来的旧数据只有正文，缺收藏/评论/时长/发布时间等线上字段，这里用线上元数据补齐，
    # 但保留已有的 paras（不重复转写）。
    merge_online(vids, items)

    todo = [x for x in items if not x["is_image"] and not (vids.get(x["aweme_id"], {}).get("paras"))]
    if args.only:
        want = {s.strip() for s in args.only.split(",") if s.strip()}
        todo = [x for x in todo if x["aweme_id"] in want] or \
               [x for x in items if x["aweme_id"] in want]  # 已入库的也允许重跑
    if kind == "video":
        todo = prioritize(todo, val)
    if args.limit:
        todo = todo[:args.limit]
    log(f"待处理 {len(todo)} 条（已有 {len(vids)} 条）")

    if args.dry_run:
        for x in todo[:80]:
            log(f"  待抓 {x['aweme_id']}  {x['likes']}赞  {title_of(x)[:36]}")
        n, chars = render(ws, name, state)
        atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=1))
        log(f"[dry-run] 知识库现有 {n} 条 / {chars} 字 → 00-视频清单.md")
        return 0

    if not todo:
        n, chars = render(ws, name, state)
        atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=1))
        log(f"没有新作品。知识库 {n} 条 / {chars} 字")
        return 0

    model_dir = os.environ.get("DOUYIN_KB_MODEL_DIR") or os.path.join(HOME, ".douyin-kb", "models")
    model, cc = load_asr(args.model, model_dir)
    ok, fail = 0, []
    for i, x in enumerate(todo, 1):
        aid = x["aweme_id"]
        t0 = time.time()
        mp4 = os.path.join(ws, "_cache", "audio", f"{aid}.mp4")
        done_ok = False
        try:
            if not download(x["play_url"], mp4):
                raise RuntimeError("视频下载失败（直链过期，重跑一次即可）")
            rows = transcribe(mp4, model, args.beam)
            if not rows:
                raise RuntimeError("没有音轨或识别为空")
            paras = paragraphs(rows, cc)
            vids[aid] = {**x, "paras": paras}
            ok += 1
            done_ok = True
            log(f"[{i}/{len(todo)}] ✓ {title_of(x)[:28]}  段落{len(paras)} 字数{sum(len(p) for p in paras)}  "
                f"耗时{time.time()-t0:.0f}s")
        except Exception as e:
            fail.append((aid, title_of(x)[:30], str(e)))
            vids.setdefault(aid, {**x, "error": str(e)})
            log(f"[{i}/{len(todo)}] ✗ {title_of(x)[:28]}  {e}")
        atomic_write(state_path, json.dumps(state, ensure_ascii=False, indent=1))
        if done_ok:
            render(ws, name, state)  # 单条完成即落盘，中断也不丢已转写的内容
        try:
            os.remove(mp4)
        except OSError:
            pass

    n, chars = render(ws, name, state)
    log("")
    log(f"本次完成 {ok} 条，失败 {len(fail)} 条；知识库累计 {n} 条 / {chars} 字")
    log(f"清单 → {os.path.join(ws, '00-视频清单.md')}")
    log(f"文案 → {os.path.join(ws, '01-原文文案')}")
    if fail:
        log("失败清单：")
        for aid, t, e in fail:
            log(f"  {aid}  {t}  {e}")

    # 给定时任务/人留一份可查的运行结果，失败就落到 _state/last_run.json 并在退出码上体现
    status = {
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "account": name,
        "sec_uid": state.get("sec_uid"),
        "online_total": len(items),
        "done_this_run": ok,
        "failed": [{"aweme_id": a, "title": t, "error": e} for a, t, e in fail],
        "kb_total": n,
        "kb_chars": chars,
        "ok": not fail,
    }
    os.makedirs(os.path.join(ws, "_state"), exist_ok=True)
    with open(os.path.join(ws, "_state", "last_run.json"), "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    if fail:
        log("")
        log("!!!! 需要人工处理 !!!!")
        log(f"   {len(fail)} 条失败，明细见 {os.path.join(ws, '_state', 'last_run.json')}")
        log("   常见原因：直链过期（重跑即可）、无音轨、网络中断")
    return 2 if fail else 0


async def probe_pages(cli, sec_uid):
    """自检专用：看第一页的 has_more 和 cursor 能不能推进，不靠条数猜。"""
    j = await cli.get(EP.USER_POST, author_posts_params(sec_user_id=sec_uid, cursor="0", count=20))
    if not j:
        return None, explain_block(cli)
    raw = j.get("aweme_list") or []
    meta = {"page1": len(raw), "has_more": bool(j.get("has_more")), "page2": 0,
            "author": (raw[0].get("author") or {}).get("nickname") if raw else None}
    if not meta["has_more"]:
        return meta, None
    nxt = str(j.get("max_cursor") or "0")
    j2 = await cli.get(EP.USER_POST, author_posts_params(sec_user_id=sec_uid, cursor=nxt, count=20))
    meta["page2"] = len((j2 or {}).get("aweme_list") or [])
    if not meta["page2"]:
        return None, "第一页 has_more=true，第二页却空 → cookie 没有登录态或已过期"
    return meta, None


def _model_ready(d):
    """目录存在 ≠ 模型完整：至少要看得到一个像样的 .bin，避免半下载的模型跑到一半才炸。"""
    for root, _, files in os.walk(d):
        for f in files:
            if f.endswith(".bin"):
                try:
                    if os.path.getsize(os.path.join(root, f)) > 10 * 1024 * 1024:
                        return True
                except OSError:
                    pass
    return False


def doctor(args, ck_path):
    """开跑前自检：依赖、ffmpeg、模型、cookie、磁盘、接口连通性。"""
    bad = 0

    def ok(msg):
        log(f"  ✅ {msg}")

    def warn(msg):
        log(f"  ⚠  {msg}")

    def err(msg):
        nonlocal bad
        bad += 1
        log(f"  ❌ {msg}")

    log("【1/5】Python 依赖")
    for mod in ("httpx", "pydantic", "structlog", "numpy", "faster_whisper", "opencc"):
        try:
            __import__(mod)
            ok(mod)
        except Exception as e:
            err(f"{mod} 缺失：{e} → pip install -r scripts/requirements.txt")

    log("【2/5】ffmpeg")
    try:
        ok(find_ffmpeg())
    except Exception as e:
        err(str(e))

    log("【3/5】转写模型")
    model_dir = os.environ.get("DOUYIN_KB_MODEL_DIR") or os.path.join(HOME, ".douyin-kb", "models")
    want = os.path.join(model_dir, f"models--Systran--faster-whisper-{args.model}")
    if os.path.isdir(want) and _model_ready(want):
        ok(f"{args.model} 已缓存（{model_dir}）")
    elif os.path.isdir(want):
        err(f"{args.model} 目录存在但没有完整模型文件（像是下了一半）→ 删掉 {want} 重新跑一次")
    else:
        warn(f"{args.model} 未缓存，首次运行会下载约 500MB → {model_dir}")

    log("【4/5】cookie")
    ck = load_cookie(ck_path)
    if not ck:
        err(f"没有 cookie 文件：{ck_path} → 先跑 cookie --refresh")
    elif ck.get("sessionid"):
        ok(f"{len(ck)} 条，有 sessionid（可全量翻页）")
    else:
        err(f"{len(ck)} 条，无 sessionid → 只能取最新 1 页，去浏览器登录抖音后 cookie --refresh")

    log("【5/5】接口连通性")
    if args.url:
        try:
            kind, val = resolve_target(args.url)
            _cli = Client(ck)

            async def probe():
                if kind == "video":
                    d = await _cli.get(EP.POST_DETAIL, content_detail_params(aweme_id=val))
                    au = ((d or {}).get("aweme_detail") or {}).get("author") or {}
                    sec = au.get("sec_uid")
                    log(f"     视频 {val} → 作者 {au.get('nickname') or '?'}")
                else:
                    sec = val
                if not sec:
                    await _cli.close()
                    return None, "拿不到 sec_uid"
                r, e = await probe_pages(_cli, sec)
                await _cli.close()
                return r, e

            meta, e = asyncio.run(probe())
            if meta is None:
                err(f"接口不通：{e}")
            elif meta.get("page2"):
                ok(f"{meta.get('author') or '账号'}：第1页 {meta['page1']} 条 / 第2页 {meta['page2']} 条，翻页正常")
            else:
                ok(f"{meta.get('author') or '账号'}：{meta['page1']} 条作品，has_more=false（账号到底，翻页能力未验证）")
        except SystemExit as e:
            err(str(e))
    else:
        warn("没给 --url，跳过接口连通性检查（加 --url 可实测）")

    if getattr(args, "prefetch", False):
        log("【附加】模型预加载")
        try:
            load_asr(args.model, model_dir)
            ok(f"{args.model} 可加载（模型已就绪）")
        except Exception as e:
            err(f"模型加载失败：{e}")

    log("")
    log("结论：" + ("全部通过，可以开跑" if bad == 0 else f"{bad} 项需要先处理"))
    return 0 if bad == 0 else 1


def main():
    ap = argparse.ArgumentParser(description="抖音博主视频文案 → 本地知识库")
    ap.add_argument("--version", action="version", version=f"douyin-kb {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="采集并转写整个账号")
    b.add_argument("--url", required=True, help="抖音主页链接 / 短链 / 分享口令")
    b.add_argument("--out", default="./抖音知识库", help="输出目录")
    b.add_argument("--account", help="账号名（默认从接口读）")
    b.add_argument("--limit", type=int, help="只处理前 N 条（测试用）")
    b.add_argument("--only", help="只处理指定视频ID，逗号分隔（重跑某条）")
    b.add_argument("--model", default="small", help="faster-whisper 模型: tiny/base/small/medium")
    b.add_argument("--beam", type=int, default=5, help="beam_size：5=质量优先（默认），1=批量提速约一倍")
    b.add_argument("--dry-run", action="store_true", help="只列清单")
    b.add_argument("--refresh-cookie", action="store_true", help="强制重新取 cookie")
    b.add_argument("--cookie", help="指定 cookie.json 路径")
    b.add_argument("--log-file", help="同时把输出追加写进这个日志文件")
    a = sub.add_parser("adopt", help="接管旧版知识库（已有 md 但没有 state）")
    a.add_argument("--out", required=True, help="旧知识库目录")
    a.add_argument("--account", help="账号名（默认从 md 头读）")
    a.add_argument("--log-file", help="同时把输出追加写进这个日志文件")
    c = sub.add_parser("cookie", help="取/刷新 cookie")
    c.add_argument("--refresh", action="store_true")
    c.add_argument("--cookie", help="指定 cookie.json 路径")
    c.add_argument("--log-file", help="同时写日志文件")
    d = sub.add_parser("doctor", help="开跑前自检（依赖/ffmpeg/模型/cookie/接口）")
    d.add_argument("--url", help="给一个主页或视频链接，顺便实测接口能否翻页")
    d.add_argument("--model", default="small", help="要检查的模型名")
    d.add_argument("--cookie", help="指定 cookie.json 路径")
    d.add_argument("--log-file", help="同时写日志文件")
    d.add_argument("--prefetch", action="store_true", help="顺手把模型下载/加载一遍（首次部署用）")
    args = ap.parse_args()

    set_log_file(getattr(args, "log_file", None))
    ck_path = os.path.abspath(args.cookie) if getattr(args, "cookie", None) else COOKIE_FILE

    if args.cmd == "doctor":
        raise SystemExit(doctor(args, ck_path))

    if args.cmd == "cookie":
        ck = get_cookie(True, ck_path)
        if not ck:
            raise SystemExit("取 cookie 失败：没有可用的浏览器")
        log(f"{len(ck)} 条 cookie，登录态: {'有 sessionid' if ck.get('sessionid') else '无（无法翻页）'}")
        return

    if args.cmd == "adopt":
        raise SystemExit(adopt(args.out, args.account))

    ck = get_cookie(args.refresh_cookie, ck_path)
    if not ck:
        raise SystemExit("拿不到 cookie。请先在有登录态浏览器的机器上跑，或用 --cookie 指定 cookie.json。")
    raise SystemExit(asyncio.run(run_build(args, ck, ck_path)))


if __name__ == "__main__":
    main()
