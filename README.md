# GitHub Trending 每日推送机器人

🤖 每天抓取 [GitHub Trending](https://github.com/trending)，去掉已经推送过的项目，按类别整理，用 AI 写中文简介，再追踪一批重点项目的新版本，最后以飞书卡片推送。

## ✨ 功能

- **历史去重**：本地 SQLite 记录每天的榜单，项目分为三种状态
  - 🆕 **新上榜**：从未推送过，完整展示
  - ↩️ **回榜**：离榜超过 3 天后重新上榜，单独列出并注明上次在榜日期
  - 🔁 **持续在榜**：已推送过，只用一行列出名称和"第 N 天"
  - 日榜与上次完全相同时（GitHub Trending 偶尔会停止更新），卡片会给出提示
- **周榜补充**：每天额外补充最多 8 个从未推送过的周榜项目，保证去重后仍有新内容
- **AI 分类**：新上榜项目分为 AI 应用 / Agent、AI 编程工具、模型 / 训练 / 推理、开发工具、基础设施 / 安全、教程 / 资源、其他七类，按类展示
- **新旧标签**：通过 GitHub API 补充元数据，标出 🆕 新项目（创建不足 30 天）、🕰 N 年老项目、🚀 N 天前发布某版本
- **关注项目更新**：每天检查 [`watchlist.txt`](watchlist.txt) 中仓库的新正式版，AI 总结更新要点，重大更新标 🔥
- **结果缓存**：同一项目只分析一次，持续在榜的项目不会重复调用模型

## 📸 卡片结构

```
📊 GitHub 热榜日报 · 12-11
🆕 新上榜 6　↩️ 回榜 1　🔁 持续在榜 8　🔔 关注更新 4

🔔 关注项目更新
🔥 dify 1.21.0　新增 MCP 接入、日志 CSV 导出；Agent 认证改为 fail-closed …
▫️ claude-code v2.1.345　新增 /workflows 续跑中断的工作流 …

🆕 新上榜
🤖 AI 应用 / Agent
1. owner/repo ⭐ 10.0k +800 今日 Python
   🕰 2 年老项目 · 🚀 今天发布 v4.9.0
   一句话简介
   💡 亮点
🧩 AI 编程工具
2. …

↩️ 回榜
…
🔁 持续在榜
context-mode 第 3 天 · LangBot 第 3 天 · …
```

## 🚀 本机部署（推荐）

GitHub Actions 的定时任务在高峰期经常延迟数小时，而且没有持久存储，无法做历史去重。推荐在自己的服务器上用 cron 运行。

```bash
git clone https://github.com/KissFeng/GitHubTrendingBot-Feishu.git
cd GitHubTrendingBot-Feishu
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

创建 `.env`（已在 `.gitignore` 中，建议 `chmod 600 .env`）：

```env
FEISHU_WEBHOOK_URL=https://open.feishu.cn/open-apis/bot/v2/hook/xxxxxxxx
SILICONFLOW_API_KEY=sk-xxxxxxxx
# 可选：任意 OpenAI 兼容接口
SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
SILICONFLOW_MODEL=deepseek-ai/DeepSeek-V3
SILICONFLOW_TIMEOUT=120
# 可选：GitHub API token。不填时 run.sh 会尝试 `gh auth token`；
# 免认证每小时只有 60 次请求，可能不够用。只读权限即可。
# GITHUB_TOKEN=github_pat_xxxxxxxx
```

先预览，确认无误后再正式推送：

```bash
./run.sh --force --dry-run   # 打印卡片内容，不推送、不写历史
./run.sh --force             # 立即推送
```

添加定时任务（`crontab -e`）。`run.sh` 内部只在**北京时间 08 点**才真正执行，所以无论服务器在哪个时区，只要让 cron 在对应时刻前后触发即可。以太平洋时间的服务器为例，同时兼容冬令时和夏令时：

```cron
0 16,17 * * * /path/to/GitHubTrendingBot-Feishu/run.sh
```

服务器本身就是北京时间的话，写 `0 8 * * * /path/to/run.sh` 即可。

运行日志在 `logs/bot.log`，最近一次的卡片 JSON 在 `logs/last_card.json`，历史库在 `data/history.db`。

## ⚙️ 配置

| 环境变量 | 说明 | 默认值 |
|---|---|---|
| `FEISHU_WEBHOOK_URL` | 飞书机器人 Webhook（必填） | — |
| `FEISHU_EXTRA_WEBHOOK_URLS` | 额外的 Webhook，逗号或换行分隔，所有目标收到相同内容 | 空 |
| `SILICONFLOW_API_KEY` | 模型 API Key（必填） | — |
| `SILICONFLOW_BASE_URL` | OpenAI 兼容接口地址 | `https://api.siliconflow.cn/v1` |
| `SILICONFLOW_MODEL` | 模型名称 | `deepseek-ai/DeepSeek-V3` |
| `SILICONFLOW_TIMEOUT` | 模型请求超时（秒） | `60` |
| `GITHUB_TOKEN` | GitHub API token，用于读取仓库信息和 release | 空 |
| `DIGEST_DB` | 历史库路径 | `data/history.db` |
| `REQUEST_TIMEOUT` / `MAX_RETRIES` / `RETRY_DELAY` | 抓取 Trending 的超时与重试 | `30` / `5` / `5` |
| `LOG_ENABLED` / `LOG_LEVEL` | 日志开关与级别 | `true` / `INFO` |

可调整的常量都在 `digest.py` 顶部，例如回榜间隔 `RETURN_GAP_DAYS`、周榜补充数量 `MAX_WEEKLY_NEW` 和分类定义 `CATEGORIES`。

### 关注清单

编辑 [`watchlist.txt`](watchlist.txt)，每行一个仓库，可以附带一个 tag 正则，只关注匹配的版本（适合一个仓库发布多个包的情况）：

```text
anthropics/claude-code
langchain-ai/deepagents       ^deepagents==
```

预发布版本，以及 tag 中带 nightly / alpha / beta / rc / preview / canary / dev 的版本会被自动忽略。同一仓库一天内的多个版本合并成一行。如果版本说明里没有具体内容（例如只有提交统计），只列出版本号。

### 导入历史

首次部署时可以导入已有的推送记录，避免第一天把所有项目都当作新上榜。文件每行格式为 `日期 repo1 repo2 ...`：

```bash
.venv/bin/python digest.py --seed-file history.txt
```

## 🗂 项目结构

```
├── digest.py               # 日报主流程：去重、分类、关注更新、卡片
├── github_trending_bot.py  # Trending 爬虫、飞书推送（及旧版单文件流程）
├── watchlist.txt           # 关注清单
├── run.sh                  # cron 入口：加载 .env，按北京时间判断是否执行
├── tests/                  # 离线单元测试
└── .github/workflows/      # 旧版 GitHub Actions 工作流
```

## 🕰 GitHub Actions（旧方式）

`.github/workflows/github-trending-bot.yml` 仍然保留，运行的是旧版单文件流程 `github_trending_bot.py`：只推送当日热榜前 10 个项目，没有去重、分类和关注更新。在仓库 Secrets 中配置 `SILICONFLOW_API_KEY` 和 `FEISHU_WEBHOOK_URL`，然后在 Actions 页面启用工作流即可使用。注意 GitHub 的定时触发可能延迟数小时。

## 🧪 测试

```bash
.venv/bin/python -m unittest discover -s tests -v
```

测试全部离线运行，屏蔽真实网络请求，不需要任何密钥。

## 📄 许可证

MIT License
