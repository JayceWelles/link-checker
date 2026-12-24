# -*- coding: utf-8 -*-
"""
社交媒体链接批量有效性检测与互动数据抓取工具 (Windows 桌面版)
仅使用 Python 标准库，无需安装任何第三方包。
支持抖音、小红书、今日头条、微博等常见平台的链接状态检测、断点续传，
以及在免登录公开可见时解析点赞数 / 评论数 / 转发数。
"""

import csv
import gzip
import hashlib
import html
import json
import os
import queue
import re
import ssl
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from tkinter import filedialog, messagebox, ttk
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request
import zlib

# ==================== 状态常量 ====================
STATUS_VALID = "有效"
STATUS_DELETED = "已删除/不存在"
STATUS_LOGIN_BLOCKED = "需登录/被拦截"
STATUS_TIMEOUT = "超时/无法访问"
STATUS_MANUAL = "需人工复核"

ALL_STATUSES = [
    STATUS_VALID,
    STATUS_DELETED,
    STATUS_LOGIN_BLOCKED,
    STATUS_TIMEOUT,
    STATUS_MANUAL,
]

# ==================== 正则与关键词 ====================
URL_PATTERN = re.compile(r"https?://[^\s\"'<>，。；、（）【】《》]+", re.IGNORECASE)
TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

# 常见的浏览器 User-Agent（桌面端 Chrome）
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/128.0.0.0 Safari/537.36"
)

# 平台“已删除 / 不存在”高置信度关键词（结合标题和正文片段判断，避免误判）
DELETED_KEYWORDS = [
    "内容已删除",
    "页面不存在",
    "抱歉，您访问的页面不存在",
    "该内容已删除",
    "该笔记已被删除",
    "该笔记不存在",
    "当前笔记暂时无法浏览",
    "视频已删除",
    "视频不存在",
    "该视频已失效",
    "该作品已删除",
    "作品已删除",
    "微博不存在",
    "该微博不存在",
    "抱歉，此微博已被删除",
    "文章已删除",
    "内容不存在",
    "找不到该页面",
    "已下架",
    "已被作者删除",
    "404 not found",
    "page not found",
]

# “需登录 / 验证码 / 风控拦截”关键词
LOGIN_BLOCKED_KEYWORDS = [
    "登录后查看",
    "请先登录",
    "登录后继续",
    "扫码登录",
    "验证码",
    "安全验证",
    "人机验证",
    "访问受限",
    "访问异常",
    "请求过于频繁",
    "环境异常",
    "滑动验证",
    "点击验证",
    "login required",
    "captcha",
    "verify",
    "forbidden",
    "access denied",
]

# 明确指向登录/验证页面的 URL 片段
LOGIN_URL_HINTS = [
    "/login",
    "passport.",
    "captcha",
    "verify",
    "account/login",
    "user/login",
    "signin",
    "web_login",
    "sec.toutiao.com",
    "verify.snssdk.com",
]

# CSV 表头
RESULT_FIELDS = [
    "原始链接",
    "状态",
    "HTTP状态码",
    "点赞数",
    "评论数",
    "转发数",
    "最终链接",
    "页面标题",
    "耗时(秒)",
    "备注",
    "检测时间",
]


def clean_url(url: str) -> str:
    """清理 URL 末尾常见的标点符号。"""
    return url.rstrip(".,;:!?)]}'\">，。；：！？】》）")


def extract_urls_from_text(text: str) -> list:
    """从文本中提取所有 http/https 链接并保序去重。"""
    seen = set()
    result = []
    for match in URL_PATTERN.findall(text):
        url = clean_url(match.strip())
        if url and url not in seen:
            seen.add(url)
            result.append(url)
    return result


def read_text_with_fallback(path: str) -> str:
    """按常见编码读取文本文件。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def decode_body(raw_bytes: bytes, content_type: str, content_encoding: str) -> str:
    """解压并解码 HTTP 响应体。"""
    data = raw_bytes
    enc_hdr = (content_encoding or "").lower()
    if "gzip" in enc_hdr:
        try:
            data = gzip.decompress(data)
        except Exception:
            pass
    elif "deflate" in enc_hdr:
        try:
            data = zlib.decompress(data)
        except Exception:
            try:
                data = zlib.decompress(data, -zlib.MAX_WBITS)
            except Exception:
                pass

    charset = ""
    if content_type:
        m = re.search(r"charset=([\w-]+)", content_type, re.IGNORECASE)
        if m:
            charset = m.group(1).strip()

    candidates = [charset, "utf-8", "gb18030", "gbk"]
    for c in candidates:
        if not c:
            continue
        try:
            return data.decode(c, errors="ignore")
        except LookupError:
            continue
    return data.decode("utf-8", errors="ignore")


def extract_title(html_text: str) -> str:
    """提取 HTML 页面标题并清理空白。"""
    if not html_text:
        return ""
    m = TITLE_PATTERN.search(html_text)
    if not m:
        return ""
    title = html.unescape(m.group(1))
    title = re.sub(r"\s+", " ", title).strip()
    return title[:120]


def strip_html_tags(html_text: str) -> str:
    """粗略去除 script/style 和 HTML 标签，用于关键词检测，避免误命中 JS 代码。"""
    if not html_text:
        return ""
    cleaned = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<style[^>]*>.*?</style>", " ", cleaned, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


# ==================== 互动数据解析 ====================
def detect_platform(url: str) -> str:
    """根据域名识别平台。"""
    host = urllib_parse.urlsplit(url or "").netloc.lower()
    if any(d in host for d in ("douyin.com", "iesdouyin.com")):
        return "douyin"
    if any(d in host for d in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    if any(d in host for d in ("toutiao.com", "ixigua.com")):
        return "toutiao"
    if any(d in host for d in ("weibo.com", "weibo.cn")):
        return "weibo"
    return "other"


def normalize_count_str(raw) -> str:
    """
    将原始数字或“1.2万”、“3.5k”等字符串规范化为整数字符串。
    无法解析或明显无效时返回空字符串。
    """
    if raw is None:
        return ""
    s = str(raw).strip().replace(",", "").replace(" ", "")
    if not s:
        return ""
    if s in ("赞", "点赞", "评论", "转发", "分享", "抢首评"):
        return ""
    # 纯数字
    if re.fullmatch(r"\d+", s):
        return s
    # 带单位（万 / w / 亿 / k）
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(万|w|W|亿|k|K)\+?", s)
    if m:
        val = float(m.group(1))
        unit = m.group(2).lower()
        if unit in ("万", "w"):
            return str(int(round(val * 10000)))
        if unit == "亿":
            return str(int(round(val * 100000000)))
        if unit == "k":
            return str(int(round(val * 1000)))
    return ""


def _first_match(text: str, patterns: list) -> str:
    """依次尝试正则列表，返回首个成功规范化的数值字符串。"""
    for pat in patterns:
        m = re.search(pat, text, re.IGNORECASE)
        if m:
            val = normalize_count_str(m.group(1))
            if val != "":
                return val
    return ""


def extract_engagement_counts(final_url: str, html_text: str) -> tuple:
    """
    从免登录公开返回的 HTML / 内嵌 JSON 中提取 (点赞数, 评论数, 转发数, 是否提取到平台)。
    仅在页面公开包含相应字段时提取，不编造任何数字。
    """
    if not html_text:
        return "", "", "", detect_platform(final_url)

    platform = detect_platform(final_url)
    # 兼容 JSON 转义引号（如 \"digg_count\":123）与普通引号
    unescaped = html_text.replace('\\"', '"')

    likes = ""
    comments = ""
    shares = ""

    if platform == "douyin":
        # 抖音网页端 / RENDER_DATA / _ROUTER_DATA 常见字段
        likes = _first_match(unescaped, [
            r'"digg_count"\s*:\s*(\d+)',
            r'"diggCount"\s*:\s*(\d+)',
        ])
        comments = _first_match(unescaped, [
            r'"comment_count"\s*:\s*(\d+)',
            r'"commentCount"\s*:\s*(\d+)',
        ])
        shares = _first_match(unescaped, [
            r'"share_count"\s*:\s*(\d+)',
            r'"shareCount"\s*:\s*(\d+)',
        ])

    elif platform == "xiaohongshu":
        # 小红书 __INITIAL_STATE__ 常见字段（likedCount / commentCount / shareCount）
        likes = _first_match(unescaped, [
            r'"likedCount"\s*:\s*"?([\d.万wWkK+]+)"?',
            r'"like_count"\s*:\s*"?([\d.万wWkK+]+)"?',
            r'<meta[^>]+name=["\']og:xhs:note_like["\'][^>]+content=["\']([^"\']+)["\']',
        ])
        comments = _first_match(unescaped, [
            r'"commentCount"\s*:\s*"?([\d.万wWkK+]+)"?',
            r'"comment_count"\s*:\s*"?([\d.万wWkK+]+)"?',
            r'<meta[^>]+name=["\']og:xhs:note_comment["\'][^>]+content=["\']([^"\']+)["\']',
        ])
        shares = _first_match(unescaped, [
            r'"shareCount"\s*:\s*"?([\d.万wWkK+]+)"?',
            r'"share_count"\s*:\s*"?([\d.万wWkK+]+)"?',
        ])

    elif platform == "toutiao":
        # 今日头条常见内嵌 JSON 字段
        likes = _first_match(unescaped, [
            r'"digg_count"\s*:\s*(\d+)',
            r'"like_count"\s*:\s*(\d+)',
            r'"repin_count"\s*:\s*(\d+)',
        ])
        comments = _first_match(unescaped, [
            r'"comment_count"\s*:\s*(\d+)',
            r'"commentCount"\s*:\s*(\d+)',
        ])
        shares = _first_match(unescaped, [
            r'"share_count"\s*:\s*(\d+)',
            r'"forward_count"\s*:\s*(\d+)',
            r'"repost_count"\s*:\s*(\d+)',
        ])

    elif platform == "weibo":
        # 微博网页端 / H5 常见字段
        likes = _first_match(unescaped, [
            r'"attitudes_count"\s*:\s*(\d+)',
            r'"like_count"\s*:\s*(\d+)',
        ])
        comments = _first_match(unescaped, [
            r'"comments_count"\s*:\s*(\d+)',
            r'"comment_count"\s*:\s*(\d+)',
        ])
        shares = _first_match(unescaped, [
            r'"reposts_count"\s*:\s*(\d+)',
            r'"repost_count"\s*:\s*(\d+)',
        ])

    return likes, comments, shares, platform


def classify_response(
    original_url: str,
    final_url: str,
    status_code: int,
    html_text: str,
    title: str,
    content_type: str,
) -> tuple:
    """
    综合 HTTP 状态码、最终跳转 URL、标题和可见正文进行分类。
    返回 (status, note)。
    """
    # 1. 明确的 HTTP 错误码
    if status_code in (404, 410):
        return STATUS_DELETED, f"HTTP {status_code}"
    if status_code in (401, 403, 429):
        return STATUS_LOGIN_BLOCKED, f"HTTP {status_code}"
    if status_code >= 500:
        return STATUS_TIMEOUT, f"服务端错误 HTTP {status_code}"
    if status_code < 200 or status_code >= 400:
        return STATUS_MANUAL, f"异常状态码 HTTP {status_code}"

    # 2. 非 HTML 资源（例如直接图片/视频链接，200 通常有效）
    ct = (content_type or "").lower()
    if ct and ("text/html" not in ct and "application/xhtml" not in ct and "text/plain" not in ct):
        return STATUS_VALID, f"非网页资源 ({ct.split(';')[0]})"

    final_lower = (final_url or "").lower()
    title_lower = (title or "").lower()
    visible_text = strip_html_tags(html_text)[:6000].lower()

    # 3. URL 跳转到登录/验证页
    for hint in LOGIN_URL_HINTS:
        if hint in final_lower and hint not in original_url.lower():
            return STATUS_LOGIN_BLOCKED, f"跳转到验证/登录页 ({hint})"

    # 4. 标题中命中“已删除”关键词（置信度最高）
    for kw in DELETED_KEYWORDS:
        if kw.lower() in title_lower:
            return STATUS_DELETED, f"标题命中: {kw}"

    # 5. 标题中命中“需登录/拦截”关键词
    for kw in LOGIN_BLOCKED_KEYWORDS:
        if kw.lower() in title_lower:
            return STATUS_LOGIN_BLOCKED, f"标题命中: {kw}"

    # 6. 可见正文中命中“已删除”
    for kw in DELETED_KEYWORDS:
        kw_l = kw.lower()
        if kw_l in visible_text:
            if len(visible_text) < 1500 or kw in (
                "抱歉，您访问的页面不存在",
                "该笔记已被删除",
                "该笔记不存在",
                "当前笔记暂时无法浏览",
                "抱歉，此微博已被删除",
                "该微博不存在",
                "该作品已删除",
                "该视频已失效",
            ):
                return STATUS_DELETED, f"正文命中: {kw}"
            return STATUS_MANUAL, f"长页面疑似含删除提示: {kw}"

    # 7. 可见正文中命中“需登录/拦截”
    for kw in LOGIN_BLOCKED_KEYWORDS:
        kw_l = kw.lower()
        if kw_l in visible_text:
            if len(visible_text) < 1800:
                return STATUS_LOGIN_BLOCKED, f"正文命中: {kw}"
            break

    # 8. 页面过短且无标题（常见于前端风控空壳页 / JS 挑战页）
    if len(visible_text) < 40 and not title:
        return STATUS_MANUAL, "响应内容过短或需JS渲染"

    # 9. 默认判为有效
    note = "正常访问"
    if final_url and urllib_parse.urlsplit(final_url).netloc != urllib_parse.urlsplit(original_url).netloc:
        note = "跨域名跳转后正常访问"
    return STATUS_VALID, note


class NoRedirectAbortHandler(urllib_request.HTTPRedirectHandler):
    """标准重定向跟随，同时限制最大跳转次数。"""
    max_redirections = 10


def check_single_url(url: str, timeout: float, max_retries: int = 1) -> dict:
    """检测单个链接，若有效则尝试从 HTML/内嵌 JSON 提取点赞/评论/转发数。"""
    start_ts = time.perf_counter()
    last_err = ""
    ssl_ctx = ssl.create_default_context()
    ssl_ctx.check_hostname = False
    ssl_ctx.verify_mode = ssl.CERT_NONE

    opener = urllib_request.build_opener(
        urllib_request.HTTPSHandler(context=ssl_ctx),
        NoRedirectAbortHandler(),
    )

    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": "gzip, deflate",
        "Connection": "close",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }

    for attempt in range(max_retries + 1):
        try:
            req = urllib_request.Request(url, headers=headers, method="GET")
            with opener.open(req, timeout=timeout) as resp:
                status_code = getattr(resp, "status", 200)
                final_url = resp.geturl() or url
                content_type = resp.headers.get("Content-Type", "")
                content_encoding = resp.headers.get("Content-Encoding", "")
                # 读取最多 1MB，以尽量覆盖抖音/小红书等页面的内嵌 JSON 数据
                raw_bytes = resp.read(1048576)
                html_text = decode_body(raw_bytes, content_type, content_encoding)
                title = extract_title(html_text)
                status, note = classify_response(
                    url, final_url, status_code, html_text, title, content_type
                )

                likes = ""
                comments = ""
                shares = ""
                if status == STATUS_VALID:
                    likes, comments, shares, platform = extract_engagement_counts(final_url, html_text)
                    if platform in ("douyin", "xiaohongshu", "toutiao", "weibo"):
                        if not (likes or comments or shares):
                            note = f"{note}; 互动数据未公开/需登录"
                        elif not (likes and comments and shares):
                            note = f"{note}; 部分互动数据未公开/需登录"

                elapsed = round(time.perf_counter() - start_ts, 2)
                return {
                    "原始链接": url,
                    "状态": status,
                    "HTTP状态码": str(status_code),
                    "点赞数": likes,
                    "评论数": comments,
                    "转发数": shares,
                    "最终链接": final_url,
                    "页面标题": title,
                    "耗时(秒)": f"{elapsed:.2f}",
                    "备注": note,
                    "检测时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }

        except urllib_error.HTTPError as e:
            status_code = e.code
            final_url = e.geturl() or url
            content_type = e.headers.get("Content-Type", "") if e.headers else ""
            content_encoding = e.headers.get("Content-Encoding", "") if e.headers else ""
            raw_bytes = b""
            try:
                raw_bytes = e.read(131072)
            except Exception:
                pass
            html_text = decode_body(raw_bytes, content_type, content_encoding) if raw_bytes else ""
            title = extract_title(html_text)
            status, note = classify_response(
                url, final_url, status_code, html_text, title, content_type
            )
            if status_code in (429, 500, 502, 503, 504) and attempt < max_retries:
                time.sleep(0.5)
                last_err = note
                continue
            elapsed = round(time.perf_counter() - start_ts, 2)
            return {
                "原始链接": url,
                "状态": status,
                "HTTP状态码": str(status_code),
                "点赞数": "",
                "评论数": "",
                "转发数": "",
                "最终链接": final_url,
                "页面标题": title,
                "耗时(秒)": f"{elapsed:.2f}",
                "备注": note,
                "检测时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            if attempt < max_retries:
                time.sleep(0.4)
                continue

    elapsed = round(time.perf_counter() - start_ts, 2)
    return {
        "原始链接": url,
        "状态": STATUS_TIMEOUT,
        "HTTP状态码": "",
        "点赞数": "",
        "评论数": "",
        "转发数": "",
        "最终链接": "",
        "页面标题": "",
        "耗时(秒)": f"{elapsed:.2f}",
        "备注": f"请求失败(已重试{max_retries}次): {last_err[:120]}",
        "检测时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def make_progress_path(urls: list) -> str:
    """根据当前 URL 列表生成稳定的断点续传记录文件路径。"""
    digest = hashlib.md5("\n".join(urls).encode("utf-8")).hexdigest()[:12]
    progress_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "检测进度缓存")
    os.makedirs(progress_dir, exist_ok=True)
    return os.path.join(progress_dir, f"progress_{digest}.jsonl")


class LinkCheckerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("社交媒体链接批量检测工具 (标准库单文件版)")
        self.root.geometry("1280x740")
        self.root.minsize(1024, 620)

        self.urls = []                  # 待检测的全部去重链接
        self.results = []               # 已完成的所有结果记录
        self.results_by_url = {}        # url -> record
        self.counts = {s: 0 for s in ALL_STATUSES}
        self.progress_file = ""

        self.is_running = False
        self.stop_event = threading.Event()
        self.ui_queue = queue.Queue()
        self.file_lock = threading.Lock()
        self.worker_thread = None

        self._build_ui()
        self._poll_queue()

    # ==================== 构建界面 ====================
    def _build_ui(self):
        pad = {"padx": 8, "pady": 4}

        # 顶部：导入与参数区
        top_frame = ttk.LabelFrame(self.root, text="1. 导入链接与参数设置", padding=8)
        top_frame.pack(fill="x", **pad)

        row1 = ttk.Frame(top_frame)
        row1.pack(fill="x", pady=2)

        ttk.Button(row1, text="选择 TXT/CSV 文件", command=self.load_file).pack(side="left", padx=(0, 6))
        ttk.Button(row1, text="粘贴链接导入", command=self.open_paste_dialog).pack(side="left", padx=(0, 12))

        self.lbl_source = ttk.Label(row1, text="尚未导入链接（支持自动提取 http/https 并保序去重）")
        self.lbl_source.pack(side="left", fill="x", expand=True)

        row2 = ttk.Frame(top_frame)
        row2.pack(fill="x", pady=(6, 2))

        ttk.Label(row2, text="并发数:").pack(side="left")
        self.var_concurrency = tk.IntVar(value=20)
        ttk.Spinbox(row2, from_=1, to=100, width=5, textvariable=self.var_concurrency).pack(side="left", padx=(4, 14))

        ttk.Label(row2, text="超时(秒):").pack(side="left")
        self.var_timeout = tk.IntVar(value=10)
        ttk.Spinbox(row2, from_=2, to=60, width=5, textvariable=self.var_timeout).pack(side="left", padx=(4, 14))

        self.var_resume = tk.BooleanVar(value=True)
        ttk.Checkbutton(row2, text="启用断点续传（自动跳过已检测链接）", variable=self.var_resume).pack(side="left", padx=(0, 16))

        self.btn_start = ttk.Button(row2, text="开始检测", command=self.start_check)
        self.btn_start.pack(side="left", padx=(0, 6))

        self.btn_stop = ttk.Button(row2, text="停止", command=self.stop_check, state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 16))

        ttk.Button(row2, text="导出全部 CSV", command=self.export_csv).pack(side="left", padx=(0, 6))
        ttk.Button(row2, text="导出有效链接 TXT", command=self.export_valid_txt).pack(side="left")

        # 中部：进度与实时统计
        prog_frame = ttk.LabelFrame(self.root, text="2. 检测进度与实时统计", padding=8)
        prog_frame.pack(fill="x", **pad)

        self.progress_bar = ttk.Progressbar(prog_frame, mode="determinate")
        self.progress_bar.pack(fill="x", pady=(0, 6))

        stat_row = ttk.Frame(prog_frame)
        stat_row.pack(fill="x")

        self.lbl_progress = ttk.Label(stat_row, text="进度: 0 / 0 (0.0%)", font=("Microsoft YaHei", 9, "bold"))
        self.lbl_progress.pack(side="left", padx=(0, 18))

        self.lbl_counts = {}
        for status in ALL_STATUSES:
            lbl = ttk.Label(stat_row, text=f"{status}: 0")
            lbl.pack(side="left", padx=(0, 14))
            self.lbl_counts[status] = lbl

        # 底部：筛选与结果表格
        table_frame = ttk.LabelFrame(self.root, text="3. 检测结果", padding=8)
        table_frame.pack(fill="both", expand=True, **pad)

        filter_row = ttk.Frame(table_frame)
        filter_row.pack(fill="x", pady=(0, 6))

        ttk.Label(filter_row, text="按状态筛选:").pack(side="left")
        self.var_filter = tk.StringVar(value="全部")
        filter_box = ttk.Combobox(
            filter_row,
            textvariable=self.var_filter,
            values=["全部"] + ALL_STATUSES,
            state="readonly",
            width=16,
        )
        filter_box.pack(side="left", padx=(6, 16))
        filter_box.bind("<<ComboboxSelected>>", lambda e: self.refresh_table())

        ttk.Label(filter_row, text="提示：双击任意行可复制最终链接/原始链接；有效链接会尝试免登录提取点赞/评论/转发数").pack(side="left")

        columns = (
            "原始链接",
            "状态",
            "HTTP状态码",
            "点赞数",
            "评论数",
            "转发数",
            "页面标题",
            "耗时(秒)",
            "备注",
            "最终链接",
        )
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")

        col_widths = {
            "原始链接": 230,
            "状态": 100,
            "HTTP状态码": 75,
            "点赞数": 65,
            "评论数": 65,
            "转发数": 65,
            "页面标题": 190,
            "耗时(秒)": 70,
            "备注": 190,
            "最终链接": 200,
        }
        for col in columns:
            self.tree.heading(col, text=col)
            self.tree.column(col, width=col_widths[col], anchor="w")

        vsb = ttk.Scrollbar(table_frame, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        self.tree.pack(side="left", fill="both", expand=True)
        vsb.pack(side="right", fill="y")
        hsb.pack(side="bottom", fill="x")

        self.tree.bind("<Double-1>", self._on_row_double_click)

        # 状态栏
        self.lbl_statusbar = ttk.Label(self.root, text="就绪", relief="sunken", anchor="w", padding=(6, 2))
        self.lbl_statusbar.pack(fill="x", side="bottom")

    # ==================== 导入逻辑 ====================
    def load_file(self):
        if self.is_running:
            messagebox.showwarning("提示", "检测正在进行中，请先停止后再导入新文件。")
            return
        path = filedialog.askopenfilename(
            title="选择包含链接的 TXT 或 CSV 文件",
            filetypes=[("文本/CSV 文件", "*.txt *.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            content = read_text_with_fallback(path)
            urls = extract_urls_from_text(content)
            if not urls:
                messagebox.showinfo("未找到链接", "所选文件中未提取到任何 http/https 链接。")
                return
            self._set_urls(urls, f"文件: {os.path.basename(path)}（共 {len(urls)} 条去重链接）")
        except Exception as e:
            messagebox.showerror("读取失败", f"读取文件时出错：\n{e}")

    def open_paste_dialog(self):
        if self.is_running:
            messagebox.showwarning("提示", "检测正在进行中，请先停止后再导入。")
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("粘贴链接导入")
        dlg.geometry("620x400")
        dlg.transient(self.root)
        dlg.grab_set()

        ttk.Label(dlg, text="请在下方粘贴包含链接的任意文本（会自动提取所有 http/https 并保序去重）：").pack(
            anchor="w", padx=10, pady=(10, 4)
        )
        text_box = tk.Text(dlg, wrap="word")
        text_box.pack(fill="both", expand=True, padx=10, pady=4)

        def on_confirm():
            raw = text_box.get("1.0", "end")
            urls = extract_urls_from_text(raw)
            if not urls:
                messagebox.showinfo("未找到链接", "粘贴内容中未提取到任何 http/https 链接。", parent=dlg)
                return
            dlg.destroy()
            self._set_urls(urls, f"粘贴导入（共 {len(urls)} 条去重链接）")

        btn_frame = ttk.Frame(dlg)
        btn_frame.pack(fill="x", padx=10, pady=8)
        ttk.Button(btn_frame, text="提取并导入", command=on_confirm).pack(side="right", padx=(6, 0))
        ttk.Button(btn_frame, text="取消", command=dlg.destroy).pack(side="right")

    def _set_urls(self, urls: list, source_desc: str):
        self.urls = urls
        self.progress_file = make_progress_path(urls)
        self.results.clear()
        self.results_by_url.clear()
        self.counts = {s: 0 for s in ALL_STATUSES}

        if self.var_resume.get() and os.path.exists(self.progress_file):
            loaded = 0
            try:
                with open(self.progress_file, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line)
                        u = rec.get("原始链接", "")
                        if u and u not in self.results_by_url:
                            # 兼容旧版缓存缺少新字段的情况
                            rec.setdefault("点赞数", "")
                            rec.setdefault("评论数", "")
                            rec.setdefault("转发数", "")
                            self.results_by_url[u] = rec
                            self.results.append(rec)
                            st = rec.get("状态", STATUS_MANUAL)
                            self.counts[st] = self.counts.get(st, 0) + 1
                            loaded += 1
            except Exception:
                pass
            if loaded > 0:
                source_desc += f" | 已从缓存恢复 {loaded} 条"

        self.lbl_source.config(text=source_desc)
        self.progress_bar.config(maximum=len(self.urls), value=len(self.results))
        self._update_stats_ui()
        self.refresh_table()
        self.lbl_statusbar.config(text=f"已导入 {len(urls)} 条链接，进度缓存文件: {os.path.basename(self.progress_file)}")

    # ==================== 检测控制 ====================
    def start_check(self):
        if self.is_running:
            return
        if not self.urls:
            messagebox.showinfo("提示", "请先导入 TXT/CSV 文件或粘贴链接。")
            return

        if not self.var_resume.get():
            self.results.clear()
            self.results_by_url.clear()
            self.counts = {s: 0 for s in ALL_STATUSES}
            if os.path.exists(self.progress_file):
                try:
                    os.remove(self.progress_file)
                except Exception:
                    pass
            self.refresh_table()
            self._update_stats_ui()

        pending = [u for u in self.urls if u not in self.results_by_url]
        if not pending:
            messagebox.showinfo("已完成", "当前列表中的所有链接均已检测完成！如需重测，请取消勾选“启用断点续传”。")
            return

        concurrency = max(1, min(100, int(self.var_concurrency.get() or 20)))
        timeout = max(2, min(60, int(self.var_timeout.get() or 10)))

        self.is_running = True
        self.stop_event.clear()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.lbl_statusbar.config(text=f"正在检测（待测 {len(pending)} 条，并发 {concurrency}，超时 {timeout}s）...")

        self.worker_thread = threading.Thread(
            target=self._run_batch,
            args=(pending, concurrency, timeout),
            daemon=True,
        )
        self.worker_thread.start()

    def stop_check(self):
        if self.is_running:
            self.stop_event.set()
            self.btn_stop.config(state="disabled")
            self.lbl_statusbar.config(text="正在停止，等待当前在途请求完成（已完成结果已自动保存）...")

    def _run_batch(self, pending_urls: list, concurrency: int, timeout: float):
        """后台线程池并发检测并增量写入 JSONL 缓存文件。"""
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            future_map = {}
            url_iter = iter(pending_urls)

            initial_batch = min(concurrency * 2, len(pending_urls))
            for _ in range(initial_batch):
                if self.stop_event.is_set():
                    break
                try:
                    u = next(url_iter)
                except StopIteration:
                    break
                future_map[executor.submit(check_single_url, u, timeout, 1)] = u

            while future_map:
                done_futures = []
                for fut in as_completed(list(future_map.keys())):
                    done_futures.append(fut)
                    break

                for fut in done_futures:
                    future_map.pop(fut, None)
                    try:
                        rec = fut.result()
                    except Exception as e:
                        rec = {
                            "原始链接": "未知",
                            "状态": STATUS_TIMEOUT,
                            "HTTP状态码": "",
                            "点赞数": "",
                            "评论数": "",
                            "转发数": "",
                            "最终链接": "",
                            "页面标题": "",
                            "耗时(秒)": "0.00",
                            "备注": f"线程异常: {e}",
                            "检测时间": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        }

                    with self.file_lock:
                        try:
                            with open(self.progress_file, "a", encoding="utf-8") as f:
                                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        except Exception:
                            pass

                    self.ui_queue.put(("result", rec))

                    if not self.stop_event.is_set():
                        try:
                            next_url = next(url_iter)
                            future_map[executor.submit(check_single_url, next_url, timeout, 1)] = next_url
                        except StopIteration:
                            pass

        self.ui_queue.put(("done", self.stop_event.is_set()))

    # ==================== UI 队列更新 ====================
    def _poll_queue(self):
        processed = 0
        try:
            while processed < 80:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "result":
                    rec = payload
                    u = rec["原始链接"]
                    if u not in self.results_by_url:
                        self.results_by_url[u] = rec
                        self.results.append(rec)
                        st = rec["状态"]
                        self.counts[st] = self.counts.get(st, 0) + 1
                        cur_filter = self.var_filter.get()
                        if cur_filter == "全部" or cur_filter == st:
                            self._insert_tree_row(rec)
                elif kind == "done":
                    was_stopped = payload
                    self.is_running = False
                    self.btn_start.config(state="normal")
                    self.btn_stop.config(state="disabled")
                    if was_stopped:
                        self.lbl_statusbar.config(
                            text=f"已停止。已完成 {len(self.results)} / {len(self.urls)} 条（结果已保存，下次可断点续传）。"
                        )
                    else:
                        self.lbl_statusbar.config(
                            text=f"检测完成！共 {len(self.results)} 条结果，点击右上角按钮可导出 CSV 或有效链接 TXT。"
                        )
                processed += 1
        except queue.Empty:
            pass

        if processed > 0:
            self._update_stats_ui()

        self.root.after(100, self._poll_queue)

    def _update_stats_ui(self):
        total = len(self.urls)
        done = len(self.results)
        pct = (done / total * 100.0) if total > 0 else 0.0
        self.progress_bar.config(maximum=max(1, total), value=done)
        self.lbl_progress.config(text=f"进度: {done} / {total} ({pct:.1f}%)")
        for status, lbl in self.lbl_counts.items():
            lbl.config(text=f"{status}: {self.counts.get(status, 0)}")

    def _insert_tree_row(self, rec: dict):
        self.tree.insert(
            "",
            "end",
            values=(
                rec.get("原始链接", ""),
                rec.get("状态", ""),
                rec.get("HTTP状态码", ""),
                rec.get("点赞数", ""),
                rec.get("评论数", ""),
                rec.get("转发数", ""),
                rec.get("页面标题", ""),
                rec.get("耗时(秒)", ""),
                rec.get("备注", ""),
                rec.get("最终链接", ""),
            ),
        )

    def refresh_table(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        cur_filter = self.var_filter.get()
        for rec in self.results:
            if cur_filter == "全部" or rec.get("状态") == cur_filter:
                self._insert_tree_row(rec)

    def _on_row_double_click(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        if not vals:
            return
        target = vals[9] or vals[0]  # 优先复制最终链接，否则原始链接
        self.root.clipboard_clear()
        self.root.clipboard_append(target)
        self.lbl_statusbar.config(text=f"已复制到剪贴板: {target}")

    # ==================== 导出 ====================
    def export_csv(self):
        if not self.results:
            messagebox.showinfo("提示", "暂无可导出的结果。")
            return
        default_name = f"链接检测结果_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path = filedialog.asksaveasfilename(
            title="导出全部结果为 CSV (UTF-8 BOM)",
            initialfile=default_name,
            defaultextension=".csv",
            filetypes=[("CSV 文件", "*.csv")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=RESULT_FIELDS)
                writer.writeheader()
                for rec in self.results:
                    writer.writerow({k: rec.get(k, "") for k in RESULT_FIELDS})
            messagebox.showinfo("导出成功", f"已导出 {len(self.results)} 条结果至：\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", f"写入 CSV 时出错：\n{e}")

    def export_valid_txt(self):
        valid_urls = [r["原始链接"] for r in self.results if r.get("状态") == STATUS_VALID]
        if not valid_urls:
            messagebox.showinfo("提示", "当前没有分类为“有效”的链接。")
            return
        default_name = f"有效链接_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        path = filedialog.asksaveasfilename(
            title="导出有效链接为 TXT",
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("TXT 文件", "*.txt")],
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(valid_urls) + "\n")
            messagebox.showinfo("导出成功", f"已导出 {len(valid_urls)} 条有效链接至：\n{path}")
        except Exception as e:
            messagebox.showerror("导出失败", f"写入 TXT 时出错：\n{e}")


def main():
    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except Exception:
        pass
    app = LinkCheckerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()