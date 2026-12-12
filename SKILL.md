---
name: douyin-transcript-kb
description: 把一个抖音博主主页下的所有视频批量转成文字，落成本地知识库（00-视频清单.md + 01-原文文案/*.md）。当用户给出抖音主页链接/分享短链，要求"把这个博主的视频文案都扒下来""做成语料库/知识库""定时追更某个博主"时使用。纯 HTTP 签名采集 + faster-whisper 本地转写，不依赖人工逐条下载。
---

# 抖音博主文案 → 本地知识库

输入一个抖音主页链接，输出一套可检索的文案知识库。核心是纯 HTTP 采集（不需要滚动页面），
浏览器只用来取一次登录 cookie。

## 什么时候用

- "把这个博主的视频文案全部提取出来" / "做成知识库"
- 已有一个 `01-原文文案/` 目录，要**增量**补新视频
- 要定时追更某个账号（见"定时增量"）

不适用：只抓单条视频（直接跑 `build --limit 1` 即可，但别为一条建库）；
需要评论/直播数据（本工具只取作品列表与视频音轨）。

## 前置依赖

Python **3.12+**（签名器用到 `enum.StrEnum` 与 PEP 695 泛型），外加 ffmpeg。

```bash
pip install -r scripts/requirements.txt      # httpx pydantic structlog faster-whisper opencc numpy
ffmpeg -version                              # 抽音轨必需
python scripts/douyin_kb.py --help
```

ffmpeg 不在 PATH 里时用环境变量指全路径：`DOUYIN_KB_FFMPEG=D:\ffmpeg\bin\ffmpeg.exe`。
视频下载走 httpx，不依赖系统 curl。

`playwright` 只在自动取 cookie 时需要；已有 `cookie.json` 可以不装。

**开跑前先自检**（依赖 / ffmpeg / 模型 / cookie / 接口五关，一次看全）：

```bash
python scripts/douyin_kb.py doctor --url "https://www.douyin.com/user/MS4w..."
```

全 ✅ 才开跑。出现 ❌ 就按提示处理，别硬跑——cookie 失效时它会白跑一页。
自检判定翻页用的是接口的 `has_more` + 第二页实际条数，不再靠"≤20 条"猜（账号本身只有十几条也不会误报）。

首次部署想连模型一起备好，加 `--prefetch`（会真的下载并加载一遍模型）：

```bash
python scripts/douyin_kb.py doctor --prefetch
```

Windows 也可以一把梭：`powershell -ExecutionPolicy Bypass -File install.ps1`（macOS/Linux 用 `bash install.sh`）。

**cookie 会自愈**：build 采集中如果首个请求失败（403 / 空包），脚本会自动从 CloakBrowser(9333) 重取一次登录态 cookie 再重试，成功后会把新 cookie 写回文件。浏览器没开或没登录就照常报错退出（退出码 2）。不想让它自动取，设 `DOUYIN_KB_NO_AUTO_COOKIE=1`。

改完代码先跑单元测试（不联网、不加载模型，0.2 秒）：

```bash
python -m unittest discover -s tests -v
```

## 步骤

**1. 拿到登录态 cookie（决定能抓多少）**

抖音的作品列表接口翻页需要登录态。分三种情况：

| 情况 | 结果 |
|---|---|
| cookie 里有 `sessionid`（登录过） | 全量翻页，历史视频全拿到 |
| 只有匿名 cookie | 只能拿**最新 1 页（约 20 条）** |
| 没有 cookie | 自动开 headless 抓匿名 cookie，同上一行 |

推荐姿势：用已登录的 CloakBrowser（CDP 端口 9333）开着抖音，脚本会自动从浏览器读 cookie：

```bash
python scripts/douyin_kb.py cookie --refresh
# 输出 "有 sessionid" 才能全量；"无 sessionid" 说明浏览器没登录抖音
```

没有 9333 时，手工导出：浏览器登录抖音 → 开发者工具 → Network → 任意 `douyin.com` 请求 →
复制 Cookie 头 → 存成 JSON（`{"name":"value", ...}`）→ `--cookie path/to/cookie.json`。

cookie 文件默认 `~/.douyin-kb/cookie.json`，也可用 `DOUYIN_KB_COOKIE` 指过去，省得每次带 `--cookie`。
文件里只有匿名 cookie 时，脚本会先试 9333 的登录态，再退回匿名。

**2. 先看清单，确认账号抓对了**

```bash
python scripts/douyin_kb.py build --url "https://www.douyin.com/user/MS4wLjABAAAA..." \
    --out ./知识库 --dry-run
```

输出账号昵称、线上作品数、待抓条数与标题预览。**条数明显偏少（≈20）就是 cookie 没登录态。**

**2.5 旧版知识库先接管**（目标目录已有 `01-原文文案/*.md` 但没有 `_state/state.json` 时）

```bash
python scripts/douyin_kb.py adopt --out ./知识库
```

它会读 md 头里的视频ID/标题/点赞/时长，把正文接进 state，并登记 manifest；
之后的 build 只补新视频，编号按点赞统一重排。只保留「## 全文」，自己加的章节不会带进来。
没接管就直接 build 会被拒绝（防止重复编号）。

**3. 正式采集**

```bash
python scripts/douyin_kb.py build --url "https://www.douyin.com/user/MS4wLjABAAAA..." \
    --out ./知识库 --model small
```

流程：全量翻页 → 逐条下载 mp4 → ffmpeg 抽 16k PCM → faster-whisper 转写 → 繁转简 →
按停顿/长度分段 → 写 md。每条完成即落盘，中断可重跑续传（已完成的会跳过）。

想先小样验证：`--limit 2`。单独重跑某条：`--only <视频ID>`（可逗号分隔多条）。

**速度/质量开关**：`--beam 5`（默认，质量优先）；批量补历史用 `--beam 1`。
实测 268 秒视频：beam5 = 356 秒 / 1883 字，beam1 = 195~228 秒 / 1868~2062 字（快 1.6~1.8 倍），
但 beam1 错字略多（如"图图"→"土毒"）、偶发段首 `- ` 伪符号（1.1.0 已自动剥），
**适合先入库做草稿，正稿仍用 5**。机器慢（<1x 实时）时优先降 beam，其次降 `--model base`。

**留日志**：加 `--log-file path/to/run.log`，输出同时进日志文件，方便定时任务事后查。

**4. 验收**

```bash
ls 知识库/01-原文文案 | wc -l          # 应等于清单条数
head -20 知识库/00-视频清单.md
head -30 "知识库/01-原文文案/01-xxx.md"
```

校验四点：YAML 头字段齐全（视频ID/点赞/时长/链接）、正文是自然段不是一坨、
没有满屏繁体、编号连续无重复。

## 输出结构

```
知识库/
├── 00-视频清单.md          # 按点赞降序的索引表
├── 01-原文文案/
│   └── 01-标题.md          # NN = 点赞排名，YAML 头 + 分段正文
├── _state/state.json       # 采集状态，增量/续传靠它
├── _state/manifest.json    # 本次写入的文件名，重排编号时只删自己写过的
├── _state/last_run.json    # 最近一次运行结果（成功/失败/失败明细），给定时任务查
└── _cache/audio/           # 临时 mp4，转写完即删
```

清单与文案编号**按点赞重排**，每次 build 都会整体重排，所以编号会变，标题和视频ID不会。
1.1.0 起：只重写内容有变化的文件（其余保留原 mtime，Obsidian/Git 同步不会满屏变化）；
新文件全部落好后才删旧文件，中途崩了也不会把目录清空。

两个视频标题完全一样时，文件名会自动补视频ID尾号（如 `07-同名标题-481609.md`），不会互相覆盖。

图文作品跳过（只做视频）。有失败条目时进程退出码为 **2**，定时任务据此判断是否需要人管。

## 常见失败处置

| 现象 | 原因 | 处置 |
|---|---|---|
| 线上作品 ≈20 条，翻页只有一页 | cookie 无 `sessionid` | 登录抖音后 `cookie --refresh` |
| `被风控拦截(403)` | 签名失效 **或** cookie 和设备指纹不匹配 | 先换回原机器 cookie；仍 403 才是签名问题，更新 `vendor/dtk` |
| `cookie 失效或接口拦截` | 签名/风控/cookie 过期 | 1.2.0 起会自动从 9333 续期一次；没续上就手动 `cookie --refresh` |
| 自动续期也没成功 | CloakBrowser 没开 / 没登录抖音 | 打开 9333 的浏览器确认已登录，再跑 `cookie --refresh` |
| 视频下载失败 | 直链有时效 | 重跑一次，直链会重新签发 |
| 转写为空 | 纯音乐/无口播/音轨异常 | 该条记 error，人工补或跳过 |
| 转写又慢又糊 | Windows CPU 只有 0.5x 实时 | 加 `--beam 1`；仍慢换 8 核机器（3.5x），或 `--model base` |
| 下载中断/残片 | 直链被截断 | 1.1.0 起用 Content-Length 校验，残片会判失败并重下，不会写出半截文案 |
| `Blocked by ArgusSecurityPlugin` | 裸请求没签名 | 必须走本脚本（内置 a_bogus 签名） |

## 定时增量

同一命令重复跑即可，只处理新视频：

```bash
# Linux crontab：每天 06:20 追更
20 6 * * * cd /path/to/douyin-transcript-kb && /path/to/python scripts/douyin_kb.py build \
  --url "https://www.douyin.com/user/MS4w..." --out /path/to/知识库 >> /tmp/douyin_kb.log 2>&1
```

Windows 用计划任务调同一条命令。**cookie 过期会自动续期一次**（需 9333 的 CloakBrowser 已登录抖音）；
续期失败时日志里会出现"线上作品 21 条"这类异常，重新登录刷新 cookie 即可。
不想让定时任务碰浏览器（比如跑在无头服务器），设 `DOUYIN_KB_NO_AUTO_COOKIE=1`，失败就让退出码提醒你。

定时任务建议先 doctor 再 build，退出码非 0 就说明要人看：

```bash
python scripts/douyin_kb.py doctor --url "..." || exit 1
python scripts/douyin_kb.py build --url "..." --out /path/to/知识库
```

## 实现要点（改代码前先读）

- `scripts/douyin_kb.py`：单文件入口，`build` / `cookie` / `doctor` 三个子命令；`--version` 看版本
- `tests/test_core.py`：纯函数与落盘逻辑的回归测试，改 `render/normalize/safe/resolve_target` 前后都跑一遍
- `vendor/dtk/`：抖音 a_bogus 签名器（来自 Evil0ctal/Douyin_TikTok_Download_API v5.2.0，
  Apache-2.0，只保留 signing/core/platforms 子包），**不要手写签名，极易被风控**
- 列表接口 `aweme/v1/web/aweme/post/` 靠 `max_cursor` + `has_more` 翻页
- 401/403 不重试（重试只会多挨三次风控），429 才拉长退避
- `_state/state.json` 带 `schema` 版本号，老数据里 `duration` 的 `14:21`/毫秒/秒三种写法会自动迁成 `duration_ms`
- 转写提示词写死中文电商/知识付费语境，换领域改 `ASR_PROMPT` 提升专有名词准确率
