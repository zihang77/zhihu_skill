"""
知乎指定用户内容爬虫

爬取目标用户的全部回答、文章、想法，保存为 Markdown 文件。
支持断点续传、自适应限速、图片本地化。
"""

import argparse
import hashlib
import json
import logging
import random
import re
import time
from datetime import datetime
from pathlib import Path

import requests
import yaml
from markdownify import markdownify as md
from tqdm import tqdm

# ---------------------------------------------------------------------------
# 日志配置
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Safari/605.1.15",
]

VIEWPORTS = [
    {"width": 1280, "height": 800},
    {"width": 1440, "height": 900},
    {"width": 1920, "height": 1080},
    {"width": 1366, "height": 768},
]

COOKIES_FILE = Path("cookies.json")
OUTPUT_DIR = Path("output")
BROWSER_PROFILE_DIR = Path.home() / ".zhihu_crawler_profile"

# 每种内容类型在 API 中需要 include 的字段
INCLUDE_PARAMS = {
    "answers": (
        "data[*].is_normal,content,voteup_count,created_time,updated_time,question"
    ),
    "articles": (
        "data[*].title,content,voteup_count,created,updated"
    ),
    "pins": (
        "data[*].content,created,updated,like_count"
    ),
}

API_BASE = (
    "https://www.zhihu.com/api/v4/members/{url_token}/{content_type}"
)


# ---------------------------------------------------------------------------
# 登录模块
# ---------------------------------------------------------------------------
class ZhihuLogin:
    """通过 Playwright 完成知乎浏览器登录并持久化 Cookie。

    采用多层反自动化检测措施（JS 注入、Chromium 启动参数、预热浏览历史），
    避免知乎的 10001 等异常错误码。
    """

    def __init__(self, login_timeout: int = 120):
        """初始化登录器。

        Args:
            login_timeout: 等待用户在浏览器中完成登录的超时秒数。
        """
        self.login_timeout = login_timeout

    # ------------------------------------------------------------------
    # Cookie 持久化
    # ------------------------------------------------------------------
    def load_cookies(self) -> dict | None:
        """从本地文件加载已保存的 Cookie。

        Returns:
            Cookie 字典，若文件不存在或读取失败则返回 None。
        """
        if COOKIES_FILE.exists():
            try:
                with open(COOKIES_FILE, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return None
        return None

    def save_cookies(self, cookies: dict) -> None:
        """将 Cookie 持久化到本地文件。

        Args:
            cookies: 要保存的 Cookie 字典。
        """
        with open(COOKIES_FILE, "w", encoding="utf-8") as f:
            json.dump(cookies, f, ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------
    # Cookie 有效性验证
    # ------------------------------------------------------------------
    def _validate_cookies(self, cookies: dict) -> bool:
        """通过访问 /api/v4/me 验证 Cookie 是否仍有效。"""
        try:
            session = requests.Session()
            session.cookies.update(cookies)
            resp = session.get(
                "https://www.zhihu.com/api/v4/me",
                headers={
                    "User-Agent": random.choice(USER_AGENTS),
                    "Referer": "https://www.zhihu.com/",
                },
                timeout=15,
            )
            if resp.status_code == 200:
                data = resp.json()
                if data.get("id"):
                    logger.info(
                        "[✓] Cookie 有效，当前用户: %s", data.get("name", "未知")
                    )
                    return True
        except Exception:
            pass
        return False

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def get_cookies(self, force_relogin: bool = False) -> dict:
        """获取有效的 Cookie，必要时自动触发浏览器登录。

        Args:
            force_relogin: 若为 True，忽略本地缓存直接重新登录。

        Returns:
            可用于请求知乎 API 的 Cookie 字典。
        """
        if not force_relogin:
            cookies = self.load_cookies()
            if cookies:
                if self._validate_cookies(cookies):
                    return cookies
                logger.warning("[!] Cookie 已过期，需要重新登录知乎...")
            else:
                logger.info("[i] 未找到本地 Cookie，即将打开浏览器登录...")
        return self._browser_login()

    # ------------------------------------------------------------------
    # Playwright 浏览器登录
    # ------------------------------------------------------------------

    # 注入到每个页面的反检测脚本：抹去 Playwright/Chromium 自动化特征
    _STEALTH_SCRIPT = """
() => {
    // 隐藏 webdriver 标志
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

    // 修复 plugins 为非空（真实浏览器有插件）
    Object.defineProperty(navigator, 'plugins', {
        get: () => [1, 2, 3, 4, 5],
    });

    // 修复 languages
    Object.defineProperty(navigator, 'languages', {
        get: () => ['zh-CN', 'zh', 'en'],
    });

    // 删除 Playwright 注入的全局变量
    delete window.__playwright;
    delete window.__pw_manual;
    delete window.__PW_inspect;

    // 修复 chrome 对象（Chromium 自动化模式下该对象结构异常）
    if (!window.chrome) {
        window.chrome = {runtime: {}};
    }

    // 修复 permissions API（自动化环境返回值异常）
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = (parameters) =>
        parameters.name === 'notifications'
            ? Promise.resolve({state: Notification.permission})
            : originalQuery(parameters);
}
"""

    def _browser_login(self) -> dict:
        """启动 Playwright 浏览器，等待用户手动完成登录，返回 Cookie。"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.error(
                "[✗] 未安装 playwright，请执行: "
                "pip install playwright && playwright install chromium"
            )
            raise SystemExit(1)

        # 尝试加载 playwright-stealth（可选增强）
        stealth_fn = None
        try:
            from playwright_stealth import stealth_sync
            stealth_fn = stealth_sync
        except ImportError:
            logger.info("[i] playwright-stealth 未安装，将使用内置反检测脚本")

        viewport = random.choice(VIEWPORTS)
        logger.info("[i] 正在启动浏览器，请在 %d 秒内完成知乎登录...", self.login_timeout)

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=str(BROWSER_PROFILE_DIR),
                headless=False,
                viewport=viewport,
                user_agent=random.choice(USER_AGENTS),
                locale="zh-CN",
                # 禁用 Chromium 自动化控制标志，避免被网站检测
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--disable-infobars",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ],
                ignore_default_args=["--enable-automation"],
            )

            # 在所有页面加载前注入反检测脚本（优先级高于 stealth_sync）
            context.add_init_script(self._STEALTH_SCRIPT)

            page = context.new_page()

            if stealth_fn:
                stealth_fn(page)

            # 先访问主页预热，建立正常的浏览历史，再跳转登录页
            page.goto("https://www.zhihu.com/", wait_until="domcontentloaded")
            page.wait_for_timeout(random.randint(1500, 2500))
            page.goto("https://www.zhihu.com/signin", wait_until="networkidle")

            try:
                page.wait_for_function(
                    "() => !window.location.href.includes('/signin')",
                    timeout=self.login_timeout * 1000,
                )
                page.wait_for_timeout(2000)
                logger.info("[✓] 检测到登录成功，正在提取 Cookie...")
            except Exception:
                context.close()
                logger.error(
                    "[✗] 登录超时（%d 秒内未完成），请重新运行程序", self.login_timeout
                )
                raise SystemExit(1)

            raw_cookies = context.cookies()
            cookies = {c["name"]: c["value"] for c in raw_cookies}
            context.close()

        self.save_cookies(cookies)
        logger.info("[✓] Cookie 已保存至 cookies.json")
        return cookies


# ---------------------------------------------------------------------------
# 爬取模块
# ---------------------------------------------------------------------------
class ZhihuCrawler:
    """知乎用户内容爬虫。

    通过知乎 API 分页获取指定用户的回答、文章、想法，保存为 Markdown 文件。
    支持断点续传、自适应速率限制和图片本地化。
    """

    def __init__(self, url_token: str, cookies: dict, config: dict):
        """初始化爬虫。

        Args:
            url_token: 目标用户的知乎 URL token。
            cookies:   有效的登录 Cookie 字典。
            config:    从 config.yaml 读取的完整配置字典。
        """
        self.url_token = url_token
        self.crawl_cfg: dict = config.get("crawl", {})
        self.rate_cfg: dict = config.get("rate", {})

        # 自适应延迟状态
        self.current_delay: float = self.rate_cfg.get("base_delay", 2.0)
        self.consecutive_success: int = 0

        # 构建 Session
        self.session = requests.Session()
        self.session.cookies.update(cookies)
        self._refresh_headers()

        # 输出目录
        self.output_dir = OUTPUT_DIR / url_token
        self.dirs = {
            "answers": self.output_dir / "answers",
            "articles": self.output_dir / "articles",
            "pins": self.output_dir / "pins",
        }
        self.images_dir = self.output_dir / "images"
        for d in list(self.dirs.values()) + [self.images_dir]:
            d.mkdir(parents=True, exist_ok=True)

        # 断点续传
        self.progress_file = self.output_dir / "progress.json"
        self.progress = self._load_progress()

    # ------------------------------------------------------------------
    # Headers / Session
    # ------------------------------------------------------------------
    def _refresh_headers(self) -> None:
        """随机轮换 User-Agent 并更新请求头，降低指纹识别风险。"""
        self.session.headers.update(
            {
                "User-Agent": random.choice(USER_AGENTS),
                "Referer": "https://www.zhihu.com/",
                "Accept": "*/*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "sec-ch-ua": (
                    '"Not_A Brand";v="8", "Chromium";v="120", '
                    '"Google Chrome";v="120"'
                ),
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"macOS"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-origin",
                "x-requested-with": "fetch",
            }
        )

    # ------------------------------------------------------------------
    # 断点续传
    # ------------------------------------------------------------------
    def _load_progress(self) -> dict:
        """从本地文件加载已爬取的条目 ID，实现断点续传。"""
        if self.progress_file.exists():
            try:
                with open(self.progress_file, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
        return {"answers": [], "articles": [], "pins": []}

    def _save_progress(self) -> None:
        """将当前爬取进度持久化到本地文件。"""
        with open(self.progress_file, "w", encoding="utf-8") as f:
            json.dump(self.progress, f, ensure_ascii=False, indent=2)

    # ------------------------------------------------------------------
    # 延迟 & 限速
    # ------------------------------------------------------------------
    def _sleep(self) -> None:
        """按高斯分布随机休眠，模拟人工浏览节奏。"""
        base = self.current_delay
        std = self.rate_cfg.get("delay_std", 0.5)
        delay = max(0.3, random.gauss(base, std))
        time.sleep(delay)

    def _on_success(self) -> None:
        """记录成功请求，积累足够次数后尝试缩短延迟（自适应加速）。"""
        self.consecutive_success += 1
        adaptive = self.rate_cfg.get("adaptive", True)
        base = self.rate_cfg.get("base_delay", 2.0)
        if adaptive and self.consecutive_success > 50 and self.current_delay > base:
            self.current_delay = max(base, self.current_delay * 0.9)
            self.consecutive_success = 0

    def _on_rate_limited(self, attempt: int) -> None:
        """处理 429 限速：延长当前延迟，并指数退避等待。"""
        self.consecutive_success = 0
        adaptive = self.rate_cfg.get("adaptive", True)
        backoff = self.rate_cfg.get("backoff_factor", 2)
        wait = (backoff ** attempt) * self.current_delay
        if adaptive:
            self.current_delay *= backoff
            logger.warning(
                "[!] 触发限速 (429)，延迟调整为 %.1fs，等待 %.1fs 后重试...",
                self.current_delay,
                wait,
            )
        time.sleep(wait)

    # ------------------------------------------------------------------
    # HTTP 请求（带重试 + 自适应限速）
    # ------------------------------------------------------------------
    def _request(self, url: str, params: dict) -> dict | None:
        """发起带自动重试和限速处理的 GET 请求。

        Args:
            url:    请求 URL。
            params: URL 查询参数。

        Returns:
            响应 JSON 字典，或在所有重试耗尽后返回 None。
        """
        max_retry = self.rate_cfg.get("max_retry", 3)
        backoff = self.rate_cfg.get("backoff_factor", 2)

        for attempt in range(max_retry):
            if random.random() < 0.1:
                self._refresh_headers()
            try:
                resp = self.session.get(url, params=params, timeout=30)

                if resp.status_code == 200:
                    self._on_success()
                    return resp.json()

                if resp.status_code == 429:
                    self._on_rate_limited(attempt)
                    continue

                if resp.status_code == 403:
                    logger.error(
                        "[✗] 请求返回 403，Cookie 可能已失效，"
                        "请删除 cookies.json 后重新运行"
                    )
                    raise SystemExit(1)

                # 其他错误
                wait = (backoff ** attempt) * 2
                logger.warning(
                    "[!] 请求失败 (HTTP %d)，%.1fs 后重试...", resp.status_code, wait
                )
                time.sleep(wait)

            except requests.RequestException as exc:
                wait = (backoff ** attempt) * 2
                logger.warning("[!] 网络错误: %s，%.1fs 后重试...", exc, wait)
                time.sleep(wait)

        logger.error("[✗] 请求 %s 失败，已跳过", url)
        return None

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
    @staticmethod
    def _sanitize(name: str) -> str:
        """清理文件名中的非法字符，并截断至 80 个字符。"""
        name = re.sub(r'[\\/:*?"<>|\n\r]', "_", name).strip().strip(".")
        return name[:80]

    @staticmethod
    def _html_to_md(html: str) -> str:
        """将 HTML 字符串转换为 ATX 风格的 Markdown。"""
        return md(html or "", heading_style="ATX", bullets="-")

    @staticmethod
    def _ts(unix: int) -> str:
        """将 Unix 时间戳转换为可读日期时间字符串。"""
        try:
            return datetime.fromtimestamp(unix).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def _write_md(self, filepath: Path, frontmatter: dict, body: str) -> None:
        """将 YAML frontmatter 和正文写入 Markdown 文件。"""
        lines = ["---"]
        for k, v in frontmatter.items():
            lines.append(f"{k}: {json.dumps(v, ensure_ascii=False)}")
        lines.append("---\n")
        with open(filepath, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
            f.write(body)

    # ------------------------------------------------------------------
    # 图片本地化
    # ------------------------------------------------------------------
    # 匹配 Markdown 中所有来自知乎 CDN 的图片链接
    _IMG_PATTERN = re.compile(
        r'!\[([^\]]*)\]\((https?://[^\s)]*zhimg\.com[^\s)]*)\)'
    )

    def _download_images(self, content: str) -> str:
        """将 Markdown 内容中的知乎 CDN 图片下载到本地，并替换为相对路径。"""
        if not self.crawl_cfg.get("download_images", True):
            return content

        def replace(match: re.Match) -> str:
            alt = match.group(1)
            url = match.group(2)

            # 用 URL 路径最后一段作为本地文件名；去掉查询参数
            clean_url = url.split("?")[0]
            filename = clean_url.split("/")[-1]
            # 若文件名不含扩展名，用 URL MD5 兜底
            if not filename or "." not in filename:
                filename = hashlib.md5(url.encode()).hexdigest() + ".jpg"

            local_path = self.images_dir / filename

            if not local_path.exists():
                try:
                    resp = self.session.get(
                        url,
                        headers={"Accept": "image/webp,image/apng,image/*,*/*;q=0.8"},
                        timeout=30,
                        stream=True,
                    )
                    if resp.status_code == 200:
                        with open(local_path, "wb") as img_file:
                            for chunk in resp.iter_content(chunk_size=8192):
                                img_file.write(chunk)
                    else:
                        logger.warning(
                            "[!] 图片下载失败 (HTTP %d): %s", resp.status_code, url
                        )
                        return match.group(0)  # 保留原链接
                except Exception as exc:
                    logger.warning("[!] 图片下载异常: %s — %s", url, exc)
                    return match.group(0)

            # 相对路径：从 answers/articles/pins 子目录指向 images/
            return f"![{alt}](../images/{filename})"

        return self._IMG_PATTERN.sub(replace, content)

    # ------------------------------------------------------------------
    # 获取总数
    # ------------------------------------------------------------------
    def _get_total(self, content_type: str) -> int:
        """查询指定内容类型的总条目数。"""
        url = API_BASE.format(
            url_token=self.url_token, content_type=content_type
        )
        data = self._request(
            url,
            {
                "include": INCLUDE_PARAMS[content_type],
                "offset": 0,
                "limit": 1,
            },
        )
        if data:
            return data.get("paging", {}).get("totals", 0)
        return 0

    # ------------------------------------------------------------------
    # 主爬取循环
    # ------------------------------------------------------------------
    def fetch_all(self, content_type: str) -> None:
        """分页爬取指定类型的全部内容，跳过已爬取的条目。

        Args:
            content_type: 内容类型，取值为 "answers"、"articles" 或 "pins"。
        """
        if not self.crawl_cfg.get(content_type, True):
            return

        labels = {"answers": "回答", "articles": "文章", "pins": "想法"}
        label = labels[content_type]
        limit = self.crawl_cfg.get("limit", 20)
        total = self._get_total(content_type)
        completed = set(self.progress.get(content_type, []))

        logger.info("[i] 开始爬取 %s 的%s，共 %d 条", self.url_token, label, total)

        pbar = tqdm(
            total=total,
            desc=f"{self.url_token} [{label}]",
            unit="篇",
            initial=len(completed),
        )

        url = API_BASE.format(
            url_token=self.url_token, content_type=content_type
        )
        offset = 0
        is_end = False

        while not is_end:
            data = self._request(
                url,
                {
                    "include": INCLUDE_PARAMS[content_type],
                    "offset": offset,
                    "limit": limit,
                },
            )
            if not data:
                break

            is_end = data.get("paging", {}).get("is_end", True)

            for item in data.get("data", []):
                item_id = str(item.get("id", ""))
                if item_id in completed:
                    continue
                try:
                    saver = {
                        "answers": self._save_answer,
                        "articles": self._save_article,
                        "pins": self._save_pin,
                    }[content_type]
                    saver(item)
                    self.progress[content_type].append(item_id)
                    completed.add(item_id)
                    self._save_progress()
                    pbar.update(1)
                except Exception as exc:
                    logger.error("[✗] 保存 %s %s 失败: %s", content_type, item_id, exc)

            offset += limit
            if not is_end:
                self._sleep()

        pbar.close()
        logger.info("[✓] %s爬取完成", label)

    # ------------------------------------------------------------------
    # 保存各类型内容
    # ------------------------------------------------------------------
    def _save_answer(self, item: dict) -> None:
        """将单条回答保存为 Markdown 文件。"""
        answer_id = str(item.get("id", ""))
        question = item.get("question", {})
        q_title = self._sanitize(question.get("title", f"answer_{answer_id}"))
        frontmatter = {
            "title": question.get("title", ""),
            "answer_id": answer_id,
            "question_id": str(question.get("id", "")),
            "created": self._ts(item.get("created_time", 0)),
            "updated": self._ts(item.get("updated_time", 0)),
            "url": (
                f"https://www.zhihu.com/question/"
                f"{question.get('id', '')}/answer/{answer_id}"
            ),
            "voteup_count": item.get("voteup_count", 0),
        }
        body = self._download_images(self._html_to_md(item.get("content", "")))
        self._write_md(
            self.dirs["answers"] / f"{q_title}_{answer_id}.md",
            frontmatter,
            body,
        )

    def _save_article(self, item: dict) -> None:
        """将单篇文章保存为 Markdown 文件。"""
        article_id = str(item.get("id", ""))
        title = self._sanitize(item.get("title", f"article_{article_id}"))
        frontmatter = {
            "title": item.get("title", ""),
            "article_id": article_id,
            "created": self._ts(item.get("created", 0)),
            "updated": self._ts(item.get("updated", 0)),
            "url": f"https://zhuanlan.zhihu.com/p/{article_id}",
            "voteup_count": item.get("voteup_count", 0),
        }
        body = self._download_images(self._html_to_md(item.get("content", "")))
        self._write_md(
            self.dirs["articles"] / f"{title}_{article_id}.md",
            frontmatter,
            body,
        )

    def _save_pin(self, item: dict) -> None:
        """将单条想法（Pin）保存为 Markdown 文件。"""
        pin_id = str(item.get("id", ""))
        parts = []
        for seg in item.get("content", []):
            seg_type = seg.get("type", "")
            if seg_type == "text":
                parts.append(self._html_to_md(seg.get("content", "")))
            elif seg_type == "image":
                parts.append(f"![]({seg.get('url', '')})")
            elif seg_type == "link":
                url = seg.get("url", "")
                parts.append(f"[{url}]({url})")
        frontmatter = {
            "pin_id": pin_id,
            "created": self._ts(item.get("created", 0)),
            "updated": self._ts(item.get("updated", 0)),
            "url": f"https://www.zhihu.com/pin/{pin_id}",
            "like_count": item.get("like_count", 0),
        }
        body = self._download_images("\n\n".join(parts))
        self._write_md(
            self.dirs["pins"] / f"{pin_id}.md",
            frontmatter,
            body,
        )


# ---------------------------------------------------------------------------
# 索引生成模块
# ---------------------------------------------------------------------------
class IndexBuilder:
    """为指定用户的已爬取内容生成汇总索引文件（index.md）。"""

    def __init__(self, url_token: str):
        """初始化索引构建器。

        Args:
            url_token: 目标用户的知乎 URL token。
        """
        self.url_token = url_token
        self.output_dir = OUTPUT_DIR / url_token

    def _read_frontmatter(self, filepath: Path) -> dict:
        """从 Markdown 文件中解析 YAML frontmatter。"""
        fm: dict = {}
        try:
            text = filepath.read_text(encoding="utf-8")
            m = re.match(r"^---\n(.*?)\n---", text, re.DOTALL)
            if m:
                for line in m.group(1).splitlines():
                    if ": " in line:
                        k, v = line.split(": ", 1)
                        try:
                            fm[k.strip()] = json.loads(v.strip())
                        except Exception:
                            fm[k.strip()] = v.strip()
        except Exception:
            pass
        return fm

    def build(self) -> None:
        """扫描输出目录，生成包含所有内容链接的 index.md。"""
        sections = [
            ("answers", "回答"),
            ("articles", "文章"),
            ("pins", "想法"),
        ]
        lines = [
            f"# {self.url_token} 内容索引\n",
            f"> 生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n",
        ]
        for key, label in sections:
            directory = self.output_dir / key
            if not directory.exists():
                continue
            files = sorted(directory.glob("*.md"))
            if not files:
                continue
            lines.append(f"\n## {label}（{len(files)} 篇）\n")
            for md_file in files:
                fm = self._read_frontmatter(md_file)
                title = fm.get("title") or fm.get("pin_id", md_file.stem)
                url = fm.get("url", "")
                created = fm.get("created", "")
                lines.append(f"- [{title}]({url}) — {created}")

        index_path = self.output_dir / "index.md"
        index_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("[✓] 索引已生成: %s", index_path)


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------
def load_config(config_path: str = "config.yaml") -> dict:
    """加载 YAML 配置文件，文件不存在时返回空字典。

    Args:
        config_path: 配置文件路径，默认为 config.yaml。

    Returns:
        解析后的配置字典。
    """
    p = Path(config_path)
    if p.exists():
        with open(p, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    return {}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def main() -> None:
    """命令行入口：解析参数、执行登录、依次爬取每个用户的全部内容。"""
    parser = argparse.ArgumentParser(description="知乎用户内容爬虫")
    parser.add_argument(
        "--user",
        help="知乎用户 URL token（覆盖配置文件中的 users 列表）",
    )
    parser.add_argument(
        "--skip-login",
        action="store_true",
        help="跳过 Cookie 有效性检测，直接使用本地缓存",
    )
    parser.add_argument("--config", default="config.yaml", help="配置文件路径")
    args = parser.parse_args()

    config = load_config(args.config)

    users: list[str] = (
        [args.user] if args.user else config.get("users", [])
    )
    if not users:
        logger.error(
            "[✗] 未指定用户，请在 config.yaml 中配置 users 列表，"
            "或使用 --user 参数"
        )
        raise SystemExit(1)

    login = ZhihuLogin(login_timeout=config.get("login_timeout", 120))

    if args.skip_login:
        cookies = login.load_cookies()
        if not cookies:
            logger.error(
                "[✗] 本地未找到 cookies.json，请先正常运行一次以完成登录"
            )
            raise SystemExit(1)
    else:
        cookies = login.get_cookies()

    for url_token in users:
        logger.info("\n%s", "=" * 55)
        logger.info("开始处理用户: %s", url_token)
        logger.info("%s", "=" * 55)

        crawler = ZhihuCrawler(url_token, cookies, config)
        crawler.fetch_all("answers")
        crawler.fetch_all("articles")
        crawler.fetch_all("pins")

        IndexBuilder(url_token).build()

    logger.info("\n[✓] 全部任务完成，输出目录: %s", OUTPUT_DIR.resolve())


if __name__ == "__main__":
    main()
