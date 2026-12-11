"""GitHub 热榜日报（增强版）：历史去重 + 分类 + 新旧标签 + 关注项目更新。

流程：
1. 抓日榜和周榜；
2. 对照本地历史（data/history.db），把项目分成 新上榜 / 回榜 / 持续在榜；
3. 对新上榜和回榜的项目，用 GitHub API 补创建时间和最近 release，再让模型分类、写简介（结果缓存）；
4. 检查 watchlist.txt 里的项目有没有新的正式版本，让模型总结更新要点；
5. 按分类组装飞书卡片并推送，推送成功后才写入历史。

用法：
    python digest.py            # 正常运行并推送
    python digest.py --dry-run  # 只生成卡片并打印，不推送、不写历史
    python digest.py --seed-file FILE  # 导入历史（每行：日期 repo1 repo2 ...）
"""

import argparse
import concurrent.futures as cf
import json
import os
import re
import sqlite3
import sys
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests
from openai import OpenAI

import github_trending_bot as bot
from github_trending_bot import log

BJ = timezone(timedelta(hours=8))
ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.getenv("DIGEST_DB", str(ROOT / "data" / "history.db")))
WATCHLIST_PATH = ROOT / "watchlist.txt"
CARD_DUMP_PATH = ROOT / "logs" / "last_card.json"

RETURN_GAP_DAYS = 3          # 离榜超过这么多天再出现，算"回榜"
MAX_WEEKLY_NEW = 8           # 每天最多从周榜补充多少个新项目
WATCH_FIRST_LOOKBACK_DAYS = 1  # 关注项目首次检查时回看的天数
MAX_CARD_BYTES = 28000        # 飞书卡片上限约 30KB，留余量
RECENT_RELEASE_DAYS = 7      # 热榜项目在这么多天内发过版，打"刚发版"标签
WORKERS = 4

# 预发布 / 每日构建类 tag 一律忽略
SKIP_TAG = re.compile(
    r"nightly|alpha|beta|preview|canary|snapshot|(?<![a-z])rc(?![a-z])|(?<![a-z])dev(?![a-z])",
    re.I,
)

CATEGORIES = {
    "agent": ("🤖 AI 应用 / Agent", "面向用户的 AI 应用、智能体、Agent 框架、AI 工作流/聊天平台"),
    "coding": ("🧩 AI 编程工具", "AI 编程助手，以及 Claude Code / Codex / Cursor 等的插件、Skill、MCP Server、提示词合集"),
    "model": ("🧠 模型 / 训练 / 推理", "模型权重、训练与微调、推理引擎、RAG / 向量检索等底层 AI 技术"),
    "devtool": ("🛠 开发工具", "不以 AI 为核心的开发者工具、库、框架、CLI、编辑器"),
    "infra": ("🏗 基础设施 / 安全", "数据库、网络、部署、监控、安全、操作系统等基础设施"),
    "learn": ("📚 教程 / 资源", "教程、书籍、课程、awesome 列表、面试资料等学习资源"),
    "other": ("📦 其他", "以上都不是，例如普通应用软件、游戏、效率工具"),
}


# ==============================================================================
# 历史记录
# ==============================================================================

class History:
    SCHEMA = """
    CREATE TABLE IF NOT EXISTS appearances(
        date TEXT, repo TEXT, source TEXT, rank INTEGER, stars INTEGER, gained INTEGER,
        PRIMARY KEY(date, repo, source));
    CREATE TABLE IF NOT EXISTS analysis(
        repo TEXT PRIMARY KEY, category TEXT, description TEXT, highlight TEXT,
        model TEXT, updated_at TEXT);
    CREATE TABLE IF NOT EXISTS watch_state(repo TEXT PRIMARY KEY, last_checked TEXT);
    """

    def __init__(self, path=DB_PATH):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.executescript(self.SCHEMA)
        self.lock = threading.RLock()  # 分析与关注检查在线程池里并发访问

    def _one(self, sql, *args):
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
        return row[0] if row else None

    def prev_daily_date(self, today):
        return self._one("SELECT MAX(date) FROM appearances WHERE source='daily' AND date<?", today)

    def daily_set(self, day):
        rows = self.db.execute(
            "SELECT repo FROM appearances WHERE source='daily' AND date=?", (day,))
        return {r[0].lower() for r in rows}

    def last_seen(self, repo, before):
        return self._one(
            "SELECT MAX(date) FROM appearances WHERE lower(repo)=lower(?) AND date<?", repo, before)

    def daily_days(self, repo, before):
        return self._one(
            "SELECT COUNT(DISTINCT date) FROM appearances "
            "WHERE lower(repo)=lower(?) AND source='daily' AND date<?", repo, before) or 0

    def record(self, day, rows):
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO appearances VALUES (?,?,?,?,?,?)",
                [(day, r["repo"], r["source"], r.get("rank"), r.get("stars"), r.get("gained"))
                 for r in rows])

    def get_analysis(self, repo):
        with self.lock:
            row = self.db.execute(
                "SELECT category, description, highlight FROM analysis WHERE lower(repo)=lower(?)",
                (repo,)).fetchone()
        if not row:
            return None
        return {"category": row[0], "description": row[1], "highlight": row[2]}

    def save_analysis(self, repo, a, model):
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO analysis VALUES (?,?,?,?,?,?)",
                (repo, a["category"], a["description"], a["highlight"], model,
                 datetime.now(timezone.utc).isoformat()))

    def watch_last_checked(self, repo):
        v = self._one("SELECT last_checked FROM watch_state WHERE repo=?", repo)
        return datetime.fromisoformat(v) if v else None

    def set_watch_checked(self, repos, when):
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO watch_state VALUES (?,?)",
                [(r, when.isoformat()) for r in repos])


# ==============================================================================
# 状态判定
# ==============================================================================

def classify_items(daily, weekly, hist, today):
    """返回 (items, stale)。items 每项含 repo / status / source / rank / days / last_seen。"""
    today_d = date.fromisoformat(today)
    prev = hist.prev_daily_date(today)
    prev_set = hist.daily_set(prev) if prev else set()

    items = []
    for rank, r in enumerate(daily, 1):
        last = hist.last_seen(r["name"], today)
        if last is None:
            status = "new"
        elif (today_d - date.fromisoformat(last)).days > RETURN_GAP_DAYS:
            status = "returning"
        else:
            status = "continuing"
        items.append({
            "repo": r, "status": status, "source": "daily", "rank": rank,
            "days": hist.daily_days(r["name"], today) + 1, "last_seen": last,
        })

    daily_names = {r["name"].lower() for r in daily}
    weekly_new = [r for r in weekly
                  if r["name"].lower() not in daily_names and hist.last_seen(r["name"], today) is None]
    weekly_new.sort(key=lambda r: r.get("today_stars", 0), reverse=True)
    for r in weekly_new[:MAX_WEEKLY_NEW]:
        items.append({"repo": r, "status": "new", "source": "weekly", "rank": None,
                      "days": 0, "last_seen": None})

    stale = bool(prev) and bool(daily_names) and daily_names == prev_set
    return items, stale


# ==============================================================================
# GitHub API
# ==============================================================================

class GitHubAPI:
    def __init__(self, token=None):
        self.s = requests.Session()
        self.s.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "trending-digest",
        })
        token = token if token is not None else os.getenv("GITHUB_TOKEN", "")
        if token:
            self.s.headers["Authorization"] = f"Bearer {token}"

    def get(self, path, **params):
        r = self.s.get("https://api.github.com" + path, params=params or None, timeout=20)
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def repo(self, name):
        return self.get(f"/repos/{name}")

    def releases(self, name, per_page=20):
        return self.get(f"/repos/{name}/releases", per_page=per_page) or []

    def readme(self, name):
        # raw 域名不占 API 配额；不带 token
        try:
            r = requests.get(f"https://raw.githubusercontent.com/{name}/HEAD/README.md",
                             timeout=20, headers={"User-Agent": "trending-digest"})
            if r.ok:
                return r.text
        except requests.RequestException:
            pass
        try:
            r = self.s.get(f"https://api.github.com/repos/{name}/readme", timeout=20,
                           headers={"Accept": "application/vnd.github.raw"})
            if r.ok:
                return r.text
        except requests.RequestException:
            pass
        return ""


def stable_releases(releases, tag_re=None):
    out = []
    for r in releases or []:
        if r.get("draft") or r.get("prerelease"):
            continue
        tag = r.get("tag_name") or ""
        if SKIP_TAG.search(tag):
            continue
        if tag_re and not re.search(tag_re, tag):
            continue
        if not r.get("published_at"):
            continue
        out.append(r)
    out.sort(key=lambda r: r["published_at"], reverse=True)
    return out


def parse_dt(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def clean_readme(text, limit=3500):
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith(("<", "[![", "![")):
            continue
        lines.append(s)
    return "\n".join(lines)[:limit]


def make_tags(meta, releases, now):
    tags = []
    if meta and meta.get("created_at"):
        age = (now - parse_dt(meta["created_at"])).days
        if age < 30:
            tags.append("🆕 新项目" if age >= 1 else "🆕 今天刚创建")
        elif age >= 365:
            years = age // 365
            tags.append(f"🕰 {years} 年老项目" if years >= 2 else "🕰 老项目")
    if releases:
        rel = releases[0]
        d = (now - parse_dt(rel["published_at"])).days
        if d <= RECENT_RELEASE_DAYS:
            when = "今天" if d == 0 else f"{d} 天前"
            tags.append(f"🚀 {when}发布 {rel['tag_name']}")
    return tags


# ==============================================================================
# 模型
# ==============================================================================

def parse_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("模型未返回 JSON")
    return json.loads(text[start:end + 1])


class LLM:
    def __init__(self):
        self.model = bot.SILICONFLOW_MODEL
        self.client = OpenAI(api_key=bot.SILICONFLOW_API_KEY, base_url=bot.SILICONFLOW_BASE_URL,
                             timeout=bot.SILICONFLOW_TIMEOUT)

    def ask_json(self, system, user, max_tokens=3000):
        err = None
        for _ in range(2):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model,
                    messages=[{"role": "system", "content": system},
                              {"role": "user", "content": user}],
                    temperature=0.3,
                    max_tokens=max_tokens,  # 推理模型会先消耗 token 思考，留足余量
                    response_format={"type": "json_object"},
                )
                return parse_json(resp.choices[0].message.content)
            except Exception as e:  # noqa: BLE001
                err = e
        raise err


ANALYZE_SYSTEM = "你是资深技术编辑，为中文开发者撰写 GitHub 热榜简报。表达具体、克制，不写空话套话。只输出 JSON。"


def analyze_repo(llm, repo, meta, readme):
    cats = "\n".join(f"- {k}: {v[1]}" for k, v in CATEGORIES.items())
    topics = ", ".join((meta or {}).get("topics") or [])
    prompt = f"""项目：{repo['name']}
简介：{repo.get('description') or (meta or {}).get('description') or '无'}
语言：{repo.get('language') or '未知'}　Star：{repo.get('stars')}
Topics：{topics or '无'}
创建时间：{(meta or {}).get('created_at', '未知')[:10]}

README 摘录：
{readme or '（无）'}

请返回 JSON：
{{
  "category": "从下列 key 中选一个",
  "description": "一句话说清它是什么、解决什么问题（不超过 70 字）",
  "highlight": "最值得关注的一点，要具体，比如独特做法、关键数据或适用场景（不超过 40 字）"
}}

分类 key：
{cats}"""
    a = llm.ask_json(ANALYZE_SYSTEM, prompt)
    cat = str(a.get("category", "")).strip().lower()
    return {
        "category": cat if cat in CATEGORIES else "other",
        "description": str(a.get("description", "")).strip() or (repo.get("description") or "暂无描述"),
        "highlight": str(a.get("highlight", "")).strip(),
    }


RELEASE_SYSTEM = "你是技术编辑，负责把开源项目的版本说明浓缩成中文要点。只输出 JSON。"


def summarize_releases(llm, repo, rels):
    notes = "\n\n".join(
        f"## {r['tag_name']}（{r['published_at'][:10]}）\n{(r.get('body') or '').strip()[:3000]}"
        for r in rels)[:8000]
    prompt = f"""以下是 {repo} 最近发布的正式版本说明：

{notes}

请返回 JSON：
{{
  "summary": "对使用者最重要的变化，具体写新增/变更了什么，多个要点用"；"分隔，不超过 80 字",
  "major": true 或 false
}}
- major 要从严：只有主版本号升级、使用者必须注意的破坏性变更、或明显的主打新功能才为 true；大多数版本应为 false。
- 如果说明里只有提交统计、贡献者名单、校验和等，没有具体功能或修复信息，summary 返回空字符串。"""
    return llm.ask_json(RELEASE_SYSTEM, prompt)


# ==============================================================================
# 关注清单
# ==============================================================================

def load_watchlist(path=WATCHLIST_PATH):
    entries = []
    if not Path(path).exists():
        return entries
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        entries.append((parts[0], parts[1] if len(parts) > 1 else None))
    return entries


def check_watchlist(api, llm, hist, now):
    """返回 (updates, checked_repos)。"""
    entries = load_watchlist()
    default_since = now - timedelta(days=WATCH_FIRST_LOOKBACK_DAYS)

    def one(entry):
        repo, tag_re = entry
        since = hist.watch_last_checked(repo) or default_since
        rels = stable_releases(api.releases(repo), tag_re)
        new = [r for r in rels if parse_dt(r["published_at"]) > since]
        if not new:
            return repo, None
        try:
            s = summarize_releases(llm, repo, new[:5])
            summary, major = str(s.get("summary", "")).strip(), bool(s.get("major"))
        except Exception as e:  # noqa: BLE001
            log(f"版本总结失败 {repo}：{e}", "WARNING")
            summary, major = (new[0].get("name") or ""), False
        return repo, {"repo": repo, "tags": [r["tag_name"] for r in new],
                      "url": new[0]["html_url"], "summary": summary, "major": major}

    updates, checked = [], []
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        futs = {ex.submit(one, e): e[0] for e in entries}
        for f in cf.as_completed(futs):
            try:
                repo, upd = f.result()
                checked.append(repo)
                if upd:
                    updates.append(upd)
            except Exception as e:  # noqa: BLE001
                log(f"检查关注项目失败 {futs[f]}：{e}", "WARNING")
    order = {e[0]: i for i, e in enumerate(entries)}
    updates.sort(key=lambda u: (not u["major"], order.get(u["repo"], 0)))
    return updates, checked


# ==============================================================================
# 卡片
# ==============================================================================

def esc(s):
    return (s or "").replace("<", "‹").replace(">", "›")


def div(md):
    return {"tag": "div", "text": {"tag": "lark_md", "content": md}}


HR = {"tag": "hr"}


def short_name(name):
    return name.split("/", 1)[-1]


def render_item(i, idx=None, compact=False):
    r, a = i["repo"], i.get("analysis") or {}
    num = f"{idx}. " if idx else ""
    period = "本周" if i["source"] == "weekly" else "今日"
    head = f"**{num}[{r['name']}]({r['url']})**　⭐ {bot.format_stars(r.get('stars', 0))}"
    if r.get("today_stars"):
        head += f"　<font color='green'>+{bot.format_stars(r['today_stars'])} {period}</font>"
    if r.get("language"):
        head += f"　{esc(r['language'])}"
    lines = [head]
    tags = list(i.get("tags") or [])
    if i["source"] == "weekly":
        tags.insert(0, "📅 来自周榜")
    if i["status"] == "returning" and i.get("last_seen"):
        tags.insert(0, f"上次在榜 {i['last_seen'][5:]}")
    if tags:
        lines.append(f"<font color='grey'>{esc(' · '.join(tags))}</font>")
    lines.append(esc(a.get("description") or r.get("description") or "暂无描述"))
    if a.get("highlight") and not compact:
        lines.append(f"💡 {esc(a['highlight'])}")
    return "\n".join(lines)


def item_sort_key(i):
    return (i["source"] != "daily", -(i["repo"].get("today_stars") or 0))


def build_card(today, items, stale, updates, model, n_daily, compact=False):
    new = [i for i in items if i["status"] == "new"]
    ret = sorted([i for i in items if i["status"] == "returning"], key=item_sort_key)
    cont = [i for i in items if i["status"] == "continuing"]

    stats = [f"🆕 新上榜 **{len(new)}**", f"↩️ 回榜 **{len(ret)}**", f"🔁 持续在榜 **{len(cont)}**"]
    if updates:
        stats.append(f"🔔 关注更新 **{len(updates)}**")
    summary = "　".join(stats)
    if stale:
        summary += "\n<font color='orange'>⚠️ 今日日榜与上次完全相同，GitHub Trending 可能没有更新</font>"
    elements = [div(summary)]

    if updates:
        lines = ["**🔔 关注项目更新**"]
        bare = []
        for u in updates:
            if not u["summary"]:
                bare.append(f"[{short_name(u['repo'])}]({u['url']}) {esc(u['tags'][0])}")
                continue
            mark = "🔥" if u["major"] else "▫️"
            extra = f"（共 {len(u['tags'])} 个版本）" if len(u["tags"]) > 1 else ""
            lines.append(f"{mark} **[{short_name(u['repo'])}]({u['url']})** "
                         f"<font color='grey'>{esc(u['tags'][0])}{extra}</font>　{esc(u['summary'])}")
        if bare:
            lines.append(f"<font color='grey'>其他发版（无具体说明）：</font>{'　·　'.join(bare)}")
        elements += [HR, div("\n".join(lines))]

    if new:
        elements += [HR, div("**🆕 新上榜**")]
        idx = 1
        for key, (label, _) in CATEGORIES.items():
            group = sorted([i for i in new if (i.get("analysis") or {}).get("category", "other") == key],
                           key=item_sort_key)
            if not group:
                continue
            blocks = [f"**{label}**"]
            for i in group:
                blocks.append(render_item(i, idx, compact))
                idx += 1
            elements.append(div("\n\n".join(blocks)))

    if ret:
        blocks = ["**↩️ 回榜**　<font color='grey'>之前上过榜，隔了几天又回来</font>"]
        blocks += [render_item(i, compact=compact) for i in ret]
        elements += [HR, div("\n\n".join(blocks))]

    if cont:
        parts = [f"[{short_name(i['repo']['name'])}]({i['repo']['url']}) 第 {i['days']} 天"
                 for i in sorted(cont, key=lambda i: -i["days"])]
        elements += [HR, div("**🔁 持续在榜**　<font color='grey'>已推送过，仅列出</font>\n"
                             + "　·　".join(parts))]

    if not new and not ret and not updates:
        elements.append(div("今天没有新面孔，也没有关注项目发版 ☕"))

    elements.append({"tag": "note", "elements": [{
        "tag": "plain_text",
        "content": f"日榜 {n_daily} 个 + 周榜新项目 · 已过滤推送过的项目 · 分析模型 {model}",
    }]})

    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text",
                             "content": f"📊 GitHub 热榜日报 · {today[5:]}"},
                   "template": "blue"},
        "elements": elements,
    }


def card_bytes(card):
    return len(json.dumps(card, ensure_ascii=False).encode())


def card_to_text(card):
    out = [card["header"]["title"]["content"], ""]
    for e in card["elements"]:
        if e["tag"] == "div":
            out += [e["text"]["content"], ""]
        elif e["tag"] == "hr":
            out.append("—" * 30)
        elif e["tag"] == "note":
            out.append(e["elements"][0]["content"])
    return "\n".join(out)


# ==============================================================================
# 主流程
# ==============================================================================

def enrich(item, api, llm, hist, now):
    name = item["repo"]["name"]
    try:
        meta = api.repo(name)
        rels = stable_releases(api.releases(name, per_page=10))
    except Exception as e:  # noqa: BLE001
        log(f"获取仓库信息失败 {name}：{e}", "WARNING")
        meta, rels = None, []
    item["tags"] = make_tags(meta, rels, now)

    cached = hist.get_analysis(name)
    if cached:
        item["analysis"] = cached
        return
    try:
        readme = clean_readme(api.readme(name))
        item["analysis"] = analyze_repo(llm, item["repo"], meta, readme)
        hist.save_analysis(name, item["analysis"], llm.model)
        log(f"已分析 {name} → {item['analysis']['category']}")
    except Exception as e:  # noqa: BLE001
        log(f"项目分析失败 {name}：{e}", "WARNING")
        item["analysis"] = {"category": "other",
                            "description": item["repo"].get("description") or "暂无描述",
                            "highlight": ""}


def run(dry_run=False):
    now = datetime.now(timezone.utc)
    today = now.astimezone(BJ).date().isoformat()
    log(f"=== GitHub 热榜日报 {today}{'（dry-run）' if dry_run else ''} ===")
    bot.validate_env()

    hist = History()
    crawler = bot.GitHubTrendingCrawler()
    crawler.since = "daily"
    daily = crawler.fetch_trending()
    if not daily:
        log("日榜抓取失败，终止", "ERROR")
        return 1
    crawler.since = "weekly"
    weekly = crawler.fetch_trending()

    items, stale = classify_items(daily, weekly, hist, today)
    focus = [i for i in items if i["status"] in ("new", "returning")]
    log(f"日榜 {len(daily)} / 周榜 {len(weekly)}；新上榜 "
        f"{sum(i['status'] == 'new' for i in items)}，回榜 "
        f"{sum(i['status'] == 'returning' for i in items)}，持续 "
        f"{sum(i['status'] == 'continuing' for i in items)}{'；榜单与上次相同' if stale else ''}")

    api, llm = GitHubAPI(), LLM()
    with cf.ThreadPoolExecutor(WORKERS) as ex:
        list(ex.map(lambda i: enrich(i, api, llm, hist, now), focus))

    updates, checked = check_watchlist(api, llm, hist, now)
    log(f"关注清单：检查 {len(checked)} 个，有更新 {len(updates)} 个")

    card = build_card(today, items, stale, updates, llm.model, len(daily))
    if card_bytes(card) > MAX_CARD_BYTES:
        log(f"卡片 {card_bytes(card)} 字节超限，改用精简版（去掉亮点行）", "WARNING")
        card = build_card(today, items, stale, updates, llm.model, len(daily), compact=True)
    CARD_DUMP_PATH.parent.mkdir(parents=True, exist_ok=True)
    CARD_DUMP_PATH.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")

    if dry_run:
        print(card_to_text(card))
        log(f"卡片大小 {card_bytes(card)} 字节（dry-run，未推送）")
        return 0

    if not bot.FeishuNotifier().send_card(card):
        log("推送失败，本次不写入历史", "ERROR")
        return 1

    rows = [{"repo": i["repo"]["name"], "source": "daily", "rank": i["rank"],
             "stars": i["repo"].get("stars"), "gained": i["repo"].get("today_stars")}
            for i in items if i["source"] == "daily"]
    rows += [{"repo": i["repo"]["name"], "source": "weekly", "rank": None,
              "stars": i["repo"].get("stars"), "gained": i["repo"].get("today_stars")}
             for i in items if i["source"] == "weekly"]
    hist.record(today, rows)
    hist.set_watch_checked(checked, now)
    log("✅ 推送成功，历史已更新")
    return 0


def seed(path):
    hist = History()
    n = 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        day, repos = parts[0], parts[1:]
        hist.record(day, [{"repo": r, "source": "daily", "rank": k} for k, r in enumerate(repos, 1)])
        n += len(repos)
    log(f"已导入 {n} 条历史记录")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dry-run", action="store_true", help="只生成并打印卡片，不推送、不写历史")
    p.add_argument("--seed-file", help="导入历史记录后退出")
    args = p.parse_args()
    if args.seed_file:
        seed(args.seed_file)
        return 0
    return run(dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
