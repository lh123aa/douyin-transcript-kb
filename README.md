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

Python **3.12+**（签名器用到 `enum.StrEnum` 与 PEP 695 泛型），ffmpeg 一个。

```bash
# Windows 一键（装依赖 + 自检 + 预下模型）
powershell -ExecutionPolicy Bypass -File install.ps1
# macOS / Linux
bash install.sh
```

手动装也行：

```bash
pip install -r scripts/requirements.txt
ffmpeg -version        # 需要 ffmpeg 抽音轨，不在 PATH 时用 DOUYIN_KB_FFMPEG 指定全路径
python scripts/douyin_kb.py doctor --prefetch   # 自检并预先下载/加载模型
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

cookie 文件默认在 `~/.douyin-kb/cookie.json`，可用 `DOUYIN_KB_COOKIE` 指定。
本地文件只有匿名 cookie 时，脚本会先去 9333 找登录态，不会直接认命只抓一页。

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

# 已有旧版知识库（只有 md、没有 _state/state.json）？先接管再增量
python scripts/douyin_kb.py adopt --out ./知识库
python scripts/douyin_kb.py build --url "..." --out ./知识库 --dry-run   # 确认 0 条待抓
```

`doctor` 全绿再开跑。cookie 没登录态时它会直接标红，不会让你白跑一页。

采集中 cookie 过期（403 / 空包）会**自动从 CloakBrowser(9333) 续期一次**并重试，新 cookie 写回文件；
不想让它碰浏览器就设 `DOUYIN_KB_NO_AUTO_COOKIE=1`。

有失败条目时退出码为 2，运行结果落在 `_state/last_run.json`，方便定时任务判读。

`--url` 支持主页链接、`v.douyin.com` 短链、整段分享口令。也接受直接的 `MS4wLjABAAAA...`。

`--only <视频ID>` 可以单独重跑指定作品（逗号分隔多条），`--model tiny/base/small/medium` 换转写精度。

**提速**：`--beam 1` 批量模式比默认 `--beam 5` 快，但有质量代价（实测见下表），
补历史可以先用它出草稿，正式入库仍用 5；1.1.0 起会自动剥掉 beam1 常见的段首 `- ` 伪项目符号。

**留日志**：`--log-file run.log` 把同一份输出追加进文件，定时任务不用再靠 shell 重定向。

已完成的条目记录在 `_state/state.json`，重跑只补新增，天然支持增量与断点续传。

## 开发与测试

```bash
python -m unittest discover -s tests -v     # 35 个用例，不联网、不加载模型，约 0.15 秒
python scripts/douyin_kb.py --version
```

测试覆盖：链接解析、文件名去重、标点规整、分段、时长兼容（`14:21`/毫秒/秒）、
state 迁移、落盘幂等（内容没变就不重写、mtime 不动）、同名标题不互相覆盖、旧文件在写成功后清理、
cookie 失效时自动续期（命中/没登录态/被环境变量关掉三种分支）。
CI 跑 ubuntu + windows × Python 3.9/3.12，配置见 `.github/workflows/ci.yml`。

## 定时追更

```bash
# crontab：每天 06:20 补当天新发的视频
20 6 * * * cd /path/to/douyin-transcript-kb && python scripts/douyin_kb.py build \
  --url "https://www.douyin.com/user/MS4w..." --out /path/to/知识库 >> /tmp/douyin_kb.log 2>&1
```

## 性能参考（faster-whisper small int8）

| 环节 | 实测 |
|---|---|
| 46 条作品元数据（3 页翻页） | 15 秒 |
| 单条详情接口 | 2.6 秒 |
| 视频下载 | 约 20 MB/s |
| 转写（8 核，beam 5） | 约 3.5x 实时（419 秒音频 → 118 秒） |
| 转写（4 核 Windows，beam 5） | 0.7~1.2x 实时（268 秒 → 356 秒） |
| 转写（4 核 Windows，beam 1） | 1.2~1.4x 实时（268 秒 → 195~228 秒），错字略增 |

8.78 小时音频全量：本机（beam 5）约 7~12 小时，云主机约 2~2.5 小时。

## 已知限制

- 图文作品（无音轨）跳过，不生成文案
- 纯音乐/BGM 视频转写为空，会在 `state.json` 记 `error`
- 编号按点赞排名，每次 build 会整体重排（标题、视频ID 不变）
- 旧版知识库（只有 md、没有 `_state/state.json`）直接 build 会被拒绝：先 `adopt`。接管只保留「## 全文」，自己加的金句/要点等章节不会带进来
- cookie 失效时会自动续期一次，但前提是本机 9333 的 CloakBrowser 开着且登录着抖音；纯服务器环境仍需人工换 cookie
- 仅供个人学习研究，请遵守抖音用户协议与著作权规定，不要二次分发他人内容

## 目录

```
.
├── SKILL.md                    # 给 Agent 用的 SOP（同样的流程，含失败处置表）
├── install.ps1 / install.sh    # 一键装依赖 + 自检 + 预下模型
├── scripts/
│   ├── douyin_kb.py            # 单文件入口：build / cookie / doctor
│   └── requirements.txt
├── tests/test_core.py          # 35 个离线单测
├── .github/workflows/ci.yml    # ubuntu/windows × py3.12/3.13
└── vendor/dtk/                 # a_bogus 签名器（Apache-2.0，见 NOTICE.md）
```

## 变更记录

**1.2.0**

- cookie 自愈：采集中首包失败（403/空包）自动从 CloakBrowser(9333) 重取登录态并重试一次，新 cookie 写回文件；
  可用 `DOUYIN_KB_NO_AUTO_COOKIE=1` 关闭。匿名 cookie 不再覆盖已有的 cookie 文件
- `doctor --prefetch`：把模型真的下载并加载一遍，部署时一次备齐
- 新增 `install.ps1` / `install.sh` 一键部署
- 新增 GitHub Actions CI（ubuntu + windows × py3.12/3.13）
- 新增 3 个单测覆盖 cookie 续期分支；修掉 manifest 读取未关文件的 ResourceWarning
- 本地 cookie 只有匿名态时先去 9333 找登录态；支持 `DOUYIN_KB_COOKIE` 指定 cookie 路径
- Windows 非 UTF-8 控制台（cp936/cp1252）不再因 ✅/→ 等字符崩掉
- 明确最低 Python 3.12（签名器用 `enum.StrEnum` 与 PEP 695 泛型）；CI 覆盖 3.12/3.13 × ubuntu/windows，并跑 ruff
- 贴单条视频链接时，这条会被排到队首（`--limit 1` 处理的就是它，不再按点赞抢第一条）
- 新增 `adopt`：把旧版知识库（md + YAML 头）接管成 state，按点赞统一重排编号；空 state 但目录里有 md 时 build 会拒绝执行，防止重复编号
- 接管后 build 会用线上元数据补齐收藏/评论/发布时间等旧数据缺失的字段，并落盘 state

**1.1.0**

- 落盘：只重写内容有变化的文件（mtime 不动），全部写成功后才删旧文件，不再有"目录被清空"的窗口
- 同名标题不再互相覆盖，撞名自动补视频 ID 尾号
- 下载用 `Content-Length` 校验，残片判失败而不是写出半截文案
- 401/403 不再重试（省 12 秒且不加重风控），429 才拉长退避
- 新增 `--beam`（5 质量 / 1 快）、`--log-file`、`--version`
- `doctor` 改用 `has_more` + 第二页实际条数判断翻页，小账号不再误报；模型检查看真实模型文件
- state 加 `schema` 版本，老数据三种时长写法自动迁移
- 新增 24 个单元测试；启动时清理上次残留的 `.part/.tmp`
- 自动剥掉 whisper 段首 `- ` 伪项目符号

**1.0.0**：首个可用版本（build / cookie / doctor，46 条账号实测）

## 致谢

签名与接口参数实现来自 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API)
（v5.2.0，Apache-2.0），本仓库仅保留 `signing` / `core` / `platforms` / `models` 最小子集。
转写使用 [faster-whisper](https://github.com/SYSTRAN/faster-whisper)。
