# douyin-transcript-kb

输入一个抖音博主主页链接，把 TA 的所有视频批量转成文字，落成本地可检索的知识库。

```
python scripts/douyin_kb.py build --url "https://www.douyin.com/user/MS4wLjABAAAA..." --out ./知识库
```

产出：

```
知识库/
├── 00-视频清单.md        # 按点赞降序的索引表（点赞/收藏/评论/时长/发布日/视频ID）
└── 01-原文文案/
    ├── 01-标题.md        # YAML 头 + 分段正文
    └── …
```

## 为什么不用滚动爬页面

- 抖音网页版作品列表是无限滚动 + 动态渲染，滚动枚举慢、易断、漏条
- 抖音的 web 接口有 `a_bogus` 签名与 `verifyFp/fp/uifid` 三重校验，裸请求直接
  `403 Blocked by ArgusSecurityPlugin Uifid Not Found`
- 所以：**沿用成熟的签名实现（dtk）+ 只取一次登录 cookie**，之后纯 HTTP 翻页，
  46 条约 15 秒拿完元数据

## 前置条件

```bash
pip install -r scripts/requirements.txt
ffmpeg -version        # 需要 ffmpeg 抽音轨，不在 PATH 时用 DOUYIN_KB_FFMPEG 指定全路径
```

视频下载用 httpx 流式，不依赖系统 curl。

**关键：cookie 里必须有 `sessionid`**（即登录过抖音）。没有登录态时接口只吐最新一页
（约 20 条），这是抖音的权限限制，不是脚本 bug。

三种取 cookie 的方式（按优先级）：

1. 本机有登录态的 CloakBrowser（CDP `127.0.0.1:9333`）→ 脚本自动读
   ```bash
   python scripts/douyin_kb.py cookie --refresh
   ```
2. 手工从浏览器开发者工具复制 Cookie 头，存成 JSON：`{"name": "value", ...}`
   ```bash
   python scripts/douyin_kb.py build --url "..." --cookie ./cookie.json
   ```
3. 都没有 → 脚本自动开 headless 抓匿名 cookie，只能看第一页

## 用法

```bash
# 0. 开跑前自检（依赖 / ffmpeg / 模型 / cookie / 接口）
python scripts/douyin_kb.py doctor --url "..."

# 先看清单，确认账号对不对、条数是否正常
python scripts/douyin_kb.py build --url "..." --out ./知识库 --dry-run

# 正式采集（先跑 2 条试水）
python scripts/douyin_kb.py build --url "..." --out ./知识库 --limit 2

# 全量
python scripts/douyin_kb.py build --url "..." --out ./知识库 --model small
```

`doctor` 全绿再开跑。cookie 没登录态时它会直接标红，不会让你白跑一页。

有失败条目时退出码为 2，运行结果落在 `_state/last_run.json`，方便定时任务判读。

`--url` 支持主页链接、`v.douyin.com` 短链、整段分享口令。也接受直接的 `MS4wLjABAAAA...`。

`--only <视频ID>` 可以单独重跑指定作品（逗号分隔多条），`--model tiny/base/small/medium` 换转写精度。

已完成的条目记录在 `_state/state.json`，重跑只补新增，天然支持增量与断点续传。

## 定时追更

```bash
# crontab：每天 06:20 补当天新发的视频
20 6 * * * cd /path/to/douyin-transcript-kb && python scripts/douyin_kb.py build \
  --url "https://www.douyin.com/user/MS4w..." --out /path/to/知识库 >> /tmp/douyin_kb.log 2>&1
```

## 性能参考（8 核 CPU，faster-whisper small int8）

| 环节 | 实测 |
|---|---|
| 46 条作品元数据（3 页翻页） | 15 秒 |
| 单条详情接口 | 2.6 秒 |
| 视频下载 | 约 20 MB/s |
| 转写 | 约 3.5x 实时（419 秒音频 → 118 秒）；4 核 Windows 约 0.5x |

## 已知限制

- 图文作品（无音轨）跳过，不生成文案
- 纯音乐/BGM 视频转写为空，会在 `state.json` 记 `error`
- 编号按点赞排名，每次 build 会整体重排（标题、视频ID 不变）
- cookie 会过期，定时任务需要监控日志里的"作品数骤降"
- 仅供个人学习研究，请遵守抖音用户协议与著作权规定，不要二次分发他人内容

## 目录

```
.
├── SKILL.md                    # 给 Agent 用的 SOP（同样的流程，含失败处置表）
├── scripts/
│   ├── douyin_kb.py            # 单文件入口：build / cookie
│   └── requirements.txt
└── vendor/dtk/                 # a_bogus 签名器（Apache-2.0，见 NOTICE.md）
```

## 致谢

签名与接口参数实现来自 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)
（v5.2.0，Apache-2.0），本仓库仅保留 `signing` / `core` / `platforms` / `models` 最小子集。
转写使用 [faster-whisper](https://github.com/SYSTRAN/faster-whisper)。
