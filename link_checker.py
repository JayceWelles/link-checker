#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
社交媒体链接批量有效性检测工具（Windows / macOS 跨平台单文件版）
- 仅使用 Python 标准库（tkinter + http.client + threading 等），零第三方依赖。建议 Python 3.12 或 3.13
- 支持 TXT/CSV 自动提取链接与粘贴导入，自动去重并保留原始顺序
- 仅直连公网 HTTP(S)，不使用系统代理或登录凭据。并发检测、自动跟随重定向、失败重试、状态智能分类（避免误判）
- 对有效链接尽力解析页面/内嵌 JSON 中的公开互动数（点赞/评论/转发），绝不编造
- 增量落盘缓存（JSONL）+ 断点续传，缓存统一写入系统用户可写目录；原生 PyInstaller 包须实机验证
"""

from __future__ import annotations

import csv
import datetime
import gc
import hashlib
import http.client
import http.cookiejar
import io
import ipaddress
import json
import os
import platform
import queue
import re
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import webbrowser
import zlib
from dataclasses import asdict, dataclass, replace
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

# =============================================================================
# 全局常量与配置
# =============================================================================

APP_NAME = "SocialLinkChecker"
APP_TITLE = "社媒链接批量有效性检测工具 v1.1.1"
APP_VERSION = "1.1.1"
CACHE_SCHEMA = 3
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_URL_LENGTH = 8192
MAX_URLS = 50000
MAX_CACHE_RECORD = 160 * 1024

# 状态枚举（五类标准结果）
STATUS_VALID = "有效"
STATUS_DELETED = "已删除/不存在"
STATUS_LOGIN_BLOCKED = "需登录/受限"
STATUS_TIMEOUT = "超时/无法访问"
STATUS_MANUAL = "需人工复核"
STATUS_PENDING = "未检测"

ALL_STATUSES = [
    STATUS_VALID,
    STATUS_DELETED,
    STATUS_LOGIN_BLOCKED,
    STATUS_TIMEOUT,
    STATUS_MANUAL,
]

# 单次响应最多读取 2.5MB，防止大文件或流媒体链接撑爆内存
MAX_BODY_BYTES = int(2.5 * 1024 * 1024)
MAX_REDIRECTS = 10

# 贴近真实桌面浏览器的请求头（避免被最基础的 UA 策略直接拦截）
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
    "Cache-Control": "no-cache",
    "Pragma": "no-cache",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Connection": "close",
}

# 链接提取正则（匹配 ASCII 合法 URL 字符，自动避开中文标点与文字）
URL_EXTRACT_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+", re.I)

# 合法互动数格式校验（纯数字或带万/w/k/+的公开数值，防止提取到垃圾文本）
VALID_COUNT_RE = re.compile(r"(?:[0-9]+(?:[万亿wWkKmM])?|[0-9]+\.[0-9]+[万亿wWkKmM])\+?\Z")

# =============================================================================
# 平台识别与状态判定关键词库
# =============================================================================

PLATFORM_DOMAINS: List[Tuple[str, Tuple[str, ...]]] = [
    ("抖音", ("douyin.com", "iesdouyin.com", "douyinvod.com")),
    ("小红书", ("xiaohongshu.com", "xhslink.com")),
    ("今日头条", ("toutiao.com", "snssdk.com", "ixigua.com", "toutiaocdn.com")),
    ("微博", ("weibo.com", "weibo.cn", "t.cn", "sina.com.cn")),
    ("哔哩哔哩", ("bilibili.com", "b23.tv")),
    ("知乎", ("zhihu.com",)),
    ("快手", ("kuaishou.com", "chenzhongtech.com", "kwai.com")),
    ("微信公众号", ("mp.weixin.qq.com",)),
]

# 明确的删除/不存在提示（仅用于独立提示及保守分类，不匹配原始 JS 代码）
DELETED_KEYWORDS = (
    "内容已删除",
    "该内容已被发布者删除",
    "此内容因违规无法查看",
    "此内容已被投诉",
    "该内容暂时无法查看",
    "页面不存在",
    "你访问的页面不存在",
    "您访问的页面不存在",
    "你访问的页面不见了",
    "抱歉，页面无法访问",
    "内容不见了",
    "文章已删除",
    "文章不存在",
    "该文章已删除",
    "作品已删除",
    "作品不存在",
    "视频已删除",
    "视频不见了",
    "视频去哪了呢",
    "稿件不存在",
    "当前笔记暂时无法浏览",
    "笔记不存在",
    "该笔记已被删除",
    "笔记已被删除",
    "该微博不存在",
    "此微博已被作者删除",
    "这条微博已被删除",
    "由于作者设置，你暂时没有这条微博的查看权限",
    "由于博主设置，目前内容暂不可见",
    "该内容暂无法查看",
    "作品已不见",
    "已设为私密",
    "仅作者自己可见",
    "你似乎来到了没有知识存在的荒原",
    "问题已删除",
    "回答已删除",
    "内容已被删除",
    "该页面不存在",
    "404 not found",
    "page not found",
)

# 明确的登录墙/风控/验证码提示
# 强风控/验证码关键词（出现即大概率被拦截）
STRONG_BLOCK_KEYWORDS = (
    "sina visitor system",
    "新浪访客系统",
    "访客系统",
    "验证码中间页",
    "请完成安全验证",
    "请进行安全验证",
    "滑动验证",
    "人机验证",
    "安全验证",
    "环境异常",
    "完成验证后即可继续访问",
    "访问频繁",
    "操作过于频繁",
    "请求过于频繁",
    "您的访问受限",
    "当前访问受限",
    "安全限制",
    "系统检测到您的网络存在异常",
)

# 弱登录提示（很多正常页面底栏也会有“登录后查看更多”，需结合正文内容综合判断，避免误判）
SOFT_LOGIN_KEYWORDS = (
    "登录后查看",
    "请先登录",
    "登录后即可查看",
    "登录后查看更多",
    "扫码登录",
    "登录以继续",
    "账号登录",
    "需要登录",
    "请登录",
)

# 平台通用空壳标题（仅有此类标题且无正文/JSON 数据时，不宜直接判为有效）
GENERIC_SHELL_TITLES = {
    "",
    "抖音",
    "抖音-记录美好生活",
    "小红书",
    "小红书 - 你的生活指南",
    "小红书 - 你的生活兴趣社区",
    "今日头条",
    "微博",
    "微博-随时随地发现新鲜事",
    "微博 – 随时随地发现新鲜事",
    "快手",
    "知乎",
    "知乎 - 有问题，就会有答案",
    "微信公众平台",
    "验证",
    "安全验证",
    "loading",
    "just a moment...",
}

# =============================================================================
# 数据模型
# =============================================================================


@dataclass
class CheckResult:
    """单条链接的检测结果结构"""

    index: int
    original_url: str
    platform: str = "其他"
    status: str = STATUS_PENDING
    http_status: str = ""
    title: str = ""
    likes: str = ""
    comments: str = ""
    shares: str = ""
    elapsed: float = 0.0
    final_url: str = ""
    note: str = ""
    checked_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CheckResult":
        return cls(
            index=int(data.get("index", 0)),
            original_url=str(data.get("original_url", "")),
            platform=str(data.get("platform", "其他")),
            status=str(data.get("status", STATUS_PENDING)),
            http_status=str(data.get("http_status", "")),
            title=str(data.get("title", "")),
            likes=str(data.get("likes", "")),
            comments=str(data.get("comments", "")),
            shares=str(data.get("shares", "")),
            elapsed=float(data.get("elapsed", 0.0)),
            final_url=str(data.get("final_url", "")),
            note=str(data.get("note", "")),
            checked_at=str(data.get("checked_at", "")),
        )


# =============================================================================
# 系统路径、缓存与工具函数
# =============================================================================


def get_cache_dir() -> Path:
    """缓存只写入当前用户的持久目录。失败时明确报错，不静默降级。"""
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif system == "Darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache"))
    if not base.is_absolute():
        raise OSError("缓存目录必须是绝对路径")
    target = base / APP_NAME / "cache"
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(dir=target, prefix=".probe-"):
        pass
    return target


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """同目录临时文件 + fsync + 原子替换；避免中断时覆盖旧文件。"""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding=encoding, newline="",
                                         dir=path.parent, delete=False, prefix=".tmp-") as f:
            tmp = Path(f.name)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def open_path_in_file_manager(path: Path) -> None:
    """跨平台打开本地目录"""
    try:
        system = platform.system()
        if system == "Windows":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif system == "Darwin":
            subprocess.Popen(["/usr/bin/open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as exc:
        messagebox.showerror("打开失败", f"无法打开目录：\n{path}\n\n原因：{exc}")


def compute_task_id(urls: Sequence[str]) -> str:
    """根据有序去重后的链接列表生成确定性任务 ID，用于断点续传识别"""
    hasher = hashlib.sha256()
    for u in urls:
        hasher.update(u.encode("utf-8", errors="ignore"))
        hasher.update(b"\n")
    return hasher.hexdigest()[:16]


def clean_extracted_url(raw: str) -> str:
    """仅清理混合文案的尾部标点。普通查询参数不得用 html.unescape 改写。"""
    if len(raw) > MAX_URL_LENGTH:
        return ""
    url = raw.strip().replace("&amp;", "&")
    extra_round = url.count(")") - url.count("(")
    extra_square = url.count("]") - url.count("[")
    n = len(url)
    while n:
        ch = url[n-1]
        if ch == ")" and extra_round > 0:
            extra_round -= 1
        elif ch == "]" and extra_square > 0:
            extra_square -= 1
        elif ch not in ".,;:'\"!":
            break
        n -= 1
    return url[:n]


def _ascii_host(host: str) -> str:
    if "%" in host or not host or len(host) > 254:
        raise ValueError("主机名无效或包含转义字符")
    if ":" in host:
        return str(ipaddress.IPv6Address(host))
    name = host.encode("idna").decode("ascii").lower().removesuffix(".")
    if len(name) > 253 or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", s)
                                  for s in name.split(".")):
        raise ValueError("无效主机名")
    return name


def parsed_http_url(url: str):
    """仅接受无凭据、无歧义主机的 http(s) 链接。网络边界另行检查实际地址。"""
    if (not isinstance(url, str) or len(url) > MAX_URL_LENGTH or
            not re.match(r"(?i)^https?://", url) or
            re.search(r"[\s\x00-\x1f\x7f-\x9f\ud800-\udfff\\]", url)):
        raise ValueError("URL 无效，超长或含有空白、反斜线、控制字符")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise ValueError("仅支持不含账户密码的 HTTP/HTTPS URL")
    if parts.port is not None and not 1 <= parts.port <= 65535:
        raise ValueError("无效端口")
    if parts.netloc.endswith(":") or ("[" in parts.netloc and ":" not in parts.hostname):
        raise ValueError("无效端口或方括号")
    _ascii_host(parts.hostname)
    return parts


def extract_urls_from_text(text: str) -> List[str]:
    if len(text) > MAX_INPUT_BYTES:
        raise ValueError("粘贴文本过长，请分批导入")
    seen: Dict[str, None] = {}
    # 整行 URL 支持原始 Unicode 路径；混合分享文案采用 ASCII 边界，
    # 避免把紧随 URL 的中文分享说明误当成路径。
    for line in text.splitlines():
        line = line.strip()
        # 相邻的多个分享链接可能只用逗号或分号分隔。保留查询中嵌入的 URL。
        line = re.sub(r"[,;](?=https?://)", " ", line, flags=re.I)
        if re.fullmatch(r"https?://[^\s<>\"，。；、]+", line, flags=re.I) and not re.search(
            r"https?://", line[8:], flags=re.I
        ):
            candidates = [line.replace("&amp;", "&")]
        else:
            candidates = (clean_extracted_url(m.group(0)) for m in URL_EXTRACT_RE.finditer(line))
        for url in candidates:
            try:
                sanitize_url_for_request(url)
            except (ValueError, UnicodeError):
                continue
            seen.setdefault(url, None)
            if len(seen) > MAX_URLS:
                raise ValueError("每批最多 50000 个链接，请拆分输入")
    return list(seen)


def extract_urls_from_file_text(text: str, is_csv: bool = False) -> List[str]:
    if not is_csv:
        return extract_urls_from_text(text)
    if len(text) > MAX_INPUT_BYTES:
        raise ValueError("CSV 过大")
    # 按前几行的列数一致性选择分隔符。包含分隔符的字段应使用 CSV 引号。
    sample = text[:8192]
    def score(delimiter):
        try:
            sizes = [len(row) for row in csv.reader(io.StringIO(sample), delimiter=delimiter) if row][:30]
        except csv.Error:
            return 0, 0
        if not sizes or sizes[0] < 2:
            return 0, 0
        return sizes.count(sizes[0]), -abs(sizes[0] - 2)
    delimiter = max((",", ";", "\t"), key=score)
    seen = {}
    for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter):
        for cell in row:
            raw = cell.strip()
            if re.fullmatch(r'https?://[^\s<>"]+', raw, re.I) and not re.search("https?://", raw[8:], re.I):
                try:
                    sanitize_url_for_request(raw)
                except ValueError:
                    continue
                seen.setdefault(raw, None)
            else:
                for url in extract_urls_from_text(cell):
                    seen.setdefault(url, None)
            if len(seen) > MAX_URLS:
                raise ValueError("每批最多 50000 个链接，请拆分输入")
    return list(seen)


def read_text_file_auto_encoding(file_path: str) -> str:
    path = Path(file_path)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("只支持普通文本或 CSV 文件")
    with path.open("rb") as f:
        raw = f.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("文件超过 32 MiB，请拆分后导入")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    # 无 BOM 的 UTF-16 常见于某些表格导出。
    if b"\x00" in raw[:4096]:
        for enc in ("utf-16-le", "utf-16-be"):
            try:
                decoded = raw.decode(enc)
                if "http://" in decoded.lower() or "https://" in decoded.lower():
                    return decoded
            except UnicodeError:
                pass
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            pass
    raise UnicodeError("无法识别文件编码，请另存为 UTF-8 或 UTF-16")


def detect_platform(url: str, final_url: str = "") -> str:
    for candidate in (final_url, url):
        try:
            host = _ascii_host(parsed_http_url(candidate).hostname)
        except ValueError:
            continue
        for name, domains in PLATFORM_DOMAINS:
            if any(host == d or host.endswith("." + d) for d in domains):
                return name
    return "其他"


def sanitize_url_for_request(url: str) -> str:
    parts = parsed_http_url(url)
    host = _ascii_host(parts.hostname)
    host = "[" + host + "]" if ":" in host else host
    netloc = host + (":" + str(parts.port) if parts.port is not None else "")
    path = urllib.parse.quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    query = urllib.parse.quote(parts.query, safe="=&/:@!$'()*+,;?-._~%")
    result = urllib.parse.urlunsplit((parts.scheme.lower(), netloc, path, query, ""))
    if len(result) > MAX_URL_LENGTH:
        raise ValueError("转义后的链接超过 8192 字符")
    return result


def build_ssl_context(ignore_ssl: bool = False) -> ssl.SSLContext:
    """构建 SSL 上下文，兼容 macOS PyInstaller 环境可能缺失默认证书路径的情况"""
    if ignore_ssl:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    ctx = ssl.create_default_context()
    if ssl.HAS_ALPN:
        ctx.set_alpn_protocols(["http/1.1"])
    # macOS 某些 Python/PyInstaller 打包环境默认 CA 路径为空，尝试补充系统常见路径
    if platform.system() == "Darwin":
        verify_paths = ssl.get_default_verify_paths()
        if not verify_paths.cafile or not os.path.exists(verify_paths.cafile):
            for candidate in (
                "/etc/ssl/cert.pem",
                "/private/etc/ssl/cert.pem",
                "/opt/homebrew/etc/openssl@3/cert.pem",
                "/usr/local/etc/openssl/cert.pem",
            ):
                if os.path.exists(candidate):
                    try:
                        ctx.load_verify_locations(cafile=candidate)
                        break
                    except Exception:
                        pass
    return ctx


# =============================================================================
# 增量缓存管理器（JSONL 实时追加 + 断点续传）
# =============================================================================


class CacheManager:
    """任务元数据 + 版本化 JSONL。整个应用独占缓存目录，避免多个进程同时修改。"""

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self.cache_dir = cache_dir or get_cache_dir()
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.Lock()
        self.last_session_file = self.cache_dir / "last_session.json"
        lock_path = self.cache_dir / ".instance.lock"
        self._instance = lock_path.open("a+b")
        try:
            if lock_path.stat().st_size == 0:
                self._instance.write(b"0")
                self._instance.flush()
            self._instance.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._instance.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._instance.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self._instance.close()
            raise OSError("缓存目录正在被另一实例使用或无法获取锁")

    def close(self) -> None:
        self._instance.close()

    @staticmethod
    def _validate_id(task_id: str) -> None:
        if not isinstance(task_id, str) or not re.fullmatch(r"[0-9a-f]{16}", task_id):
            raise ValueError("无效任务 ID")

    def urls_file(self, task_id: str) -> Path:
        self._validate_id(task_id)
        return self.cache_dir / f"task_{task_id}_urls.txt"

    def results_file(self, task_id: str) -> Path:
        self._validate_id(task_id)
        return self.cache_dir / f"task_{task_id}.v{CACHE_SCHEMA}.jsonl"

    def save_session_meta(self, task_id: str, source_name: str, urls: Sequence[str]) -> None:
        if compute_task_id(urls) != task_id:
            raise ValueError("任务 ID 与链接清单不符")
        with self._lock:
            atomic_write_text(self.urls_file(task_id), "\n".join(urls) + "\n")
            meta = {
                "task_id": task_id, "source_name": source_name, "total": len(urls),
                "schema": CACHE_SCHEMA,
                "updated_at": datetime.datetime.now().isoformat(timespec="seconds"),
            }
            atomic_write_text(self.last_session_file, json.dumps(meta, ensure_ascii=False, indent=2))

    def load_last_session(self) -> Optional[Tuple[str, str, List[str]]]:
        try:
            meta = json.loads(self.last_session_file.read_text(encoding="utf-8"))
            task_id = meta["task_id"]
            urls = self.urls_file(task_id).read_text(encoding="utf-8").splitlines()
            if not urls or len(urls) != meta["total"] or len(set(urls)) != len(urls):
                return None
            if compute_task_id(urls) != task_id:
                return None
            if len(urls) > MAX_URLS:
                return None
            for url in urls:
                sanitize_url_for_request(url)
            # 旧版本仅恢复 URL 列表。结果文件名含版本号。
            return task_id, _compact_text(str(meta.get("source_name", "上次任务")))[:200], urls
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            return None

    def load_cached_results(self, task_id: str, urls: Optional[Sequence[str]] = None) -> Dict[str, CheckResult]:
        cached: Dict[str, CheckResult] = {}
        try:
            with self.results_file(task_id).open("rb") as f:
                while True:
                    line = f.readline(MAX_CACHE_RECORD + 1)
                    if not line:
                        break
                    if len(line) > MAX_CACHE_RECORD:
                        while line and not line.endswith(b"\n"):
                            line = f.readline(MAX_CACHE_RECORD)
                        continue
                    try:
                        record = json.loads(line.decode("utf-8"))
                        if not isinstance(record, dict) or type(record.get("index")) is not int:
                            continue
                        if not all(isinstance(record.get(k), str) for k in
                                   ("original_url", "status", "title", "final_url", "note", "platform",
                                    "checked_at", "http_status", "likes", "comments", "shares")):
                            continue
                        res = CheckResult.from_dict(record)
                        if urls is not None and (not 1 <= res.index <= len(urls) or
                                                 urls[res.index - 1] != res.original_url):
                            continue
                        if res.http_status and not re.fullmatch(r"[1-5][0-9]{2}", res.http_status):
                            continue
                        res.checked_at = _compact_text(res.checked_at)[:48]
                        res.platform = detect_platform(res.original_url, res.final_url)
                        res.title, res.note = _compact_text(res.title)[:120], _compact_text(res.note)[:1000]
                        sanitize_url_for_request(res.original_url)
                        if res.final_url:
                            sanitize_url_for_request(res.final_url)
                        if res.status not in ALL_STATUSES or res.index < 1 or not (0 <= res.elapsed < float("inf")):
                            continue
                        if res.status == STATUS_VALID and res.http_status not in ("", "200"):
                            continue
                        if res.status != STATUS_VALID:
                            res.likes = res.comments = res.shares = ""
                        else:
                            res.likes, res.comments, res.shares = (
                                normalize_count_value(v) for v in (res.likes, res.comments, res.shares)
                            )
                        cached[res.original_url] = res
                        if len(cached) > MAX_URLS:
                            raise OSError("缓存超出任务大小限制")
                    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
                        continue
        except FileNotFoundError:
            pass
        return cached

    def append_result(self, task_id: str, result: CheckResult) -> None:
        if result.status not in ALL_STATUSES:
            return
        line = (json.dumps(result.to_dict(), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
        if len(line) > MAX_CACHE_RECORD:
            raise OSError("缓存记录过大")
        with self._lock, self.results_file(task_id).open("a+b", buffering=0) as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            sep = b""
            if size:
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    sep = b"\n"
            # 即使写入已完成，fsync 失败时也不能在下次启动悄悄拾取失败记录。
            try:
                if f.write(sep + line) != len(sep) + len(line):
                    raise OSError("缓存写入不完整")
                f.flush()
                os.fsync(f.fileno())
            except OSError:
                try:
                    f.truncate(size)
                    f.flush()
                    os.fsync(f.fileno())
                except OSError as rollback_error:
                    raise OSError("缓存保存失败，回滚未确认。请检查磁盘并复核该记录") from rollback_error
                raise

    def replace_results(self, task_id: str, results: Sequence[CheckResult]) -> None:
        lines = [json.dumps(r.to_dict(), ensure_ascii=True, allow_nan=False) for r in results
                 if r.status in ALL_STATUSES]
        with self._lock:
            atomic_write_text(self.results_file(task_id), "".join(line + "\n" for line in lines))

    def clear_task_cache(self, task_id: str) -> None:
        with self._lock:
            self.results_file(task_id).unlink(missing_ok=True)

    def activate_session(self, task_id, source_name, urls, replacements=None):
        """先保存可恢复的 URL 清单；覆盖结果失败时回退上次任务指针。"""
        if replacements is None:
            self.save_session_meta(task_id, source_name, urls)
            return
        previous = None
        try:
            previous = self.last_session_file.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeError):
            pass
        self.save_session_meta(task_id, source_name, urls)
        try:
            self.replace_results(task_id, replacements)
        except Exception:
            if previous is None:
                self.last_session_file.unlink(missing_ok=True)
            else:
                atomic_write_text(self.last_session_file, previous)
            raise


def assemble_results(urls, cached, inherited):
    """追加时，当前任务的未检测行也必须覆盖同名旧记录。"""
    rows = []
    for i, url in enumerate(urls, 1):
        saved = inherited.get(url, cached.get(url))
        if saved is not None and saved.status in ALL_STATUSES and saved.original_url == url:
            rows.append(replace(saved, index=i))
        else:
            rows.append(CheckResult(i, url, platform=detect_platform(url)))
    return rows


# =============================================================================
# HTTP 请求与重定向处理（支持 308 与中文重定向地址）
# =============================================================================


def decompress_response_bytes(raw: bytes, content_encoding: str) -> bytes:
    """限制解压后的大小; 不把损坏或不支持的压缩数据作为 HTML 分析。"""
    enc = (content_encoding or "").strip().lower()
    if enc in ("", "identity"):
        if len(raw) > MAX_BODY_BYTES:
            raise ValueError("响应超过读取上限")
        return raw
    modes = {"gzip": (16 + zlib.MAX_WBITS,), "deflate": (zlib.MAX_WBITS, -zlib.MAX_WBITS)}
    if enc not in modes:
        raise ValueError("不支持的 Content-Encoding: " + enc)
    for mode in modes[enc]:
        try:
            d = zlib.decompressobj(mode)
            data = d.decompress(raw, MAX_BODY_BYTES + 1)
            if len(data) > MAX_BODY_BYTES or d.unconsumed_tail:
                raise ValueError("解压后响应超过读取上限")
            if not d.eof or d.unused_data:
                raise ValueError("压缩响应不完整或包含其他数据")
            return data
        except zlib.error:
            continue
    raise ValueError("压缩响应损坏")


def decode_html_bytes(raw: bytes, content_type: str = "") -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    match = re.search(r"""charset\s*=\s*["']?([\w-]+)""", content_type, re.I)
    if not match:
        match = re.search(r"""<meta[^>]+charset\s*=\s*["']?([\w-]+)""",
                          raw[:4096].decode("ascii", errors="ignore"), re.I)
    candidates = ([match.group(1)] if match else []) + ["utf-8", "gb18030"]
    allowed = {"utf-8", "utf8", "gb2312", "gbk", "gb18030", "big5", "big5hkscs", "ascii",
               "iso-8859-1", "latin-1", "windows-1252", "shift-jis", "euc-jp", "euc-kr"}
    for enc in dict.fromkeys(candidates):
        if enc.lower().replace("_", "-") not in allowed:
            continue
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeError):
            continue
    raise ValueError("无法可靠解码响应")


def _read_limited(resp, deadline: float, stop_event: Optional[threading.Event]) -> bytes:
    chunks = bytearray()
    while len(chunks) <= MAX_BODY_BYTES:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("已停止")
        if time.monotonic() >= deadline:
            raise TimeoutError("读取响应超过时间预算")
        block = resp.read1(min(65536, MAX_BODY_BYTES + 1 - len(chunks)))
        if not block:
            if getattr(resp, "length", None) not in (None, 0):
                raise http.client.IncompleteRead(bytes(chunks))
            break
        chunks.extend(block)
    if len(chunks) > MAX_BODY_BYTES:
        raise ValueError("响应超过读取上限")
    return bytes(chunks)


# 每次直接连接已验证的数值地址，HTTP Host 与 TLS SNI 仍使用原域名。
# 不交给代理二次解析，不让 urllib 自动派发到 file、ftp 或 data 处理器。
# 网络线程只负责单次请求，不能接触 GUI、结果队列或缓存。
_NETWORK_SLOTS = threading.BoundedSemaphore(100)
_IPV6_UNSAFE = tuple(ipaddress.ip_network(cidr) for cidr in
                     ("2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20"))
_IPV6_GLOBAL = ipaddress.ip_network("2000::/3")


def _public_ip(ip) -> bool:
    if not ip.is_global or ip.is_multicast or ip.is_unspecified or ip.is_loopback or ip.is_link_local:
        return False
    if ip.version == 6:
        return ip in _IPV6_GLOBAL and not any(ip in net for net in _IPV6_UNSAFE)
    return (not ip.is_reserved and not ip.is_private and
            not str(ip).startswith(("192.0.0.", "192.88.99.")))


def _public_addresses(host: str, port: int):
    """拒绝非公网及混合解析结果。返回值直接用于 socket.connect，不再按域名解析。"""
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".home.arpa", ".onion")):
        raise ValueError("不访问本机或内部域名")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or re.fullmatch(r"(?i)(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+))*", host):
            raise ValueError("不接受单标签或非标准数字主机名")
        # 绝对 DNS 名避免系统自动补充局域网搜索后缀。
        answers = socket.getaddrinfo(host + ".", port, socket.AF_UNSPEC, socket.SOCK_STREAM,
                                     socket.IPPROTO_TCP)
    else:
        family = socket.AF_INET if literal.version == 4 else socket.AF_INET6
        answers = [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (str(literal), port))]
    vetted = []
    for family, _, _, _, address in answers:
        ip = ipaddress.ip_address(address[0])
        if (not _public_ip(ip) or "%" in address[0] or (len(address) >= 4 and address[3])
                or family != (socket.AF_INET if ip.version == 4 else socket.AF_INET6)):
            raise ValueError("已阻止本机、内网或非公网目标")
        item = family, (str(ip), port)
        if item not in vetted:
            vetted.append(item)
    if not vetted:
        raise OSError("未找到可用的网络地址")
    return vetted


class _NetworkBudget:
    """外层按墙钟时间等待，取消时中断正在进行的 socket 读写。DNS 迟到后不得连接。"""

    def __init__(self, deadline, stop):
        self.deadline = deadline
        self.stop = stop
        self.cancelled = threading.Event()
        self.lock = threading.Lock()
        self.sock = None
        self.current = ""

    def remaining(self):
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("已停止")
        left = self.deadline - time.monotonic()
        if left <= 0 or self.cancelled.is_set():
            raise TimeoutError("超过请求时间预算")
        return left

    def watch(self, sock):
        with self.lock:
            self.sock = sock
            if sock is not None:
                sock.settimeout(self.remaining())

    def abort(self):
        self.cancelled.set()
        with self.lock:
            if self.sock is not None:
                try:
                    self.sock.shutdown(socket.SHUT_RDWR)
                except (OSError, ValueError):
                    pass


def _connect_direct(parts, ctx, budget):
    host = parts.hostname
    tls = parts.scheme == "https"
    port = parts.port or (443 if tls else 80)
    addresses = _public_addresses(host, port)
    last = None
    for i, (family, address) in enumerate(addresses[:8]):
        budget.remaining()
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            budget.watch(sock)
            if i + 1 < len(addresses):
                sock.settimeout(min(3.0, budget.remaining()))
            sock.connect(address)
            if tls:
                sock = ctx.wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
                budget.watch(sock)
                sock.do_handshake()
            sock.settimeout(budget.remaining())
            conn = http.client.HTTPConnection(host, port, timeout=budget.remaining())
            conn.sock = sock
            # 已绑定的连接失败时严禁 HTTPConnection 再按域名重连。
            conn.auto_open = False
            return conn
        except (ssl.SSLError, InterruptedError):
            sock.close()
            raise
        except OSError as exc:
            sock.close()
            last = exc
        except BaseException:
            sock.close()
            raise
    raise last or OSError("无法建立连接")


def _fetch_chain(url, ctx, budget):
    current = sanitize_url_for_request(url)
    cookies = {}
    visited = set()
    chain_id = None
    for hop in range(MAX_REDIRECTS + 1):
        budget.current = current
        budget.remaining()
        if current in visited:
            raise ValueError("重定向循环")
        visited.add(current)
        parts = parsed_http_url(current)
        platform_name = detect_platform(current)
        identity = content_identity(current, platform_name)
        if identity:
            if chain_id and chain_id != (platform_name, identity):
                raise ValueError("重定向链中出现不同的作品 ID")
            chain_id = (platform_name, identity)
        conn = _connect_direct(parts, ctx, budget)
        try:
            headers = dict(DEFAULT_HEADERS)
            headers["Host"] = parts.netloc
            origin = (parts.scheme, parts.netloc)
            # Request 只提供 CookieJar 所需的元数据，网络请求始终使用已校验的直连 socket。
            request_info = urllib.request.Request(current)
            jar = cookies.setdefault(origin, http.cookiejar.CookieJar())
            jar.add_cookie_header(request_info)
            cookie = request_info.get_header("Cookie", "")
            if cookie and len(cookie) <= 8192:
                headers["Cookie"] = cookie
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            budget.remaining()
            conn.request("GET", path, headers=headers)
            with conn.getresponse() as resp:
                budget.remaining()
                status = resp.status
                ctype = resp.headers.get("Content-Type", "")[:512]
                if status in (301, 302, 303, 307, 308):
                    locations = resp.headers.get_all("Location", [])
                    if len(locations) != 1 or not locations[0] or hop == MAX_REDIRECTS:
                        return status, current, ctype, "", "MANUAL: 跳转地址缺失、冲突或次数过多"
                    location = locations[0]
                    try:
                        location = location.encode("latin-1").decode("utf-8")
                    except UnicodeError:
                        pass
                    if (len(location) > MAX_URL_LENGTH or re.search(r"[\x00-\x1f\x7f\\]", location)
                            or location != location.strip() or location.startswith("///")):
                        raise ValueError("无效跳转地址")
                    target = sanitize_url_for_request(urllib.parse.urljoin(current, location))
                    if parts.scheme == "https" and target.startswith("http:"):
                        raise ValueError("HTTPS 降级跳转")
                    if sum(len(c) for c in resp.headers.get_all("Set-Cookie", [])) <= 16384:
                        jar.extract_cookies(resp, request_info)
                    current = target
                    continue
                if status in (401, 403, 429, 451, 408) or status >= 500:
                    return status, current, ctype, "", None
                if status not in (200, 404, 410):
                    return status, current, ctype, "", None
                for key in ("Content-Length", "Content-Encoding", "Transfer-Encoding", "Content-Type"):
                    if len(resp.headers.get_all(key, [])) > 1:
                        raise ValueError("响应包含重复字段：" + key)
                length = resp.headers.get("Content-Length")
                if length is not None and (not re.fullmatch(r"[0-9]{1,12}", length) or
                                           int(length) > MAX_BODY_BYTES):
                    raise ValueError("响应长度无效或超过上限")
                transfer = resp.headers.get("Transfer-Encoding")
                if transfer is not None and (transfer.lower() != "chunked" or length is not None):
                    raise ValueError("响应分帧异常")
                if resp.headers.get("Content-Range"):
                    raise ValueError("非完整响应")
                if not _supported_mime(ctype):
                    return status, current, ctype, "", "MANUAL: 非网页响应，无法确认作品"
                raw = _read_limited(resp, budget.deadline, budget.stop)
                raw = decompress_response_bytes(raw, resp.headers.get("Content-Encoding", ""))
                budget.remaining()
                return status, current, ctype, decode_html_bytes(raw, ctype), None
        finally:
            budget.watch(None)
            conn.close()
    raise ValueError("超过跳转次数")


def _supported_mime(ctype):
    mime = ctype.split(";", 1)[0].strip().lower()
    return mime in ("", "text/html", "application/xhtml+xml", "application/json", "text/json",
                    "text/plain") or (mime.startswith("application/") and mime.endswith("+json"))


def fetch_url_once(url: str, timeout: float, ssl_context: ssl.SSLContext,
                   stop_event: Optional[threading.Event] = None
                   ) -> Tuple[Optional[int], str, str, str, Optional[str]]:
    """每次尝试有一个共同的墙钟截止时间，包括 DNS、连接、TLS、跳转、响应头和正文。"""
    budget = _NetworkBudget(time.monotonic() + timeout, stop_event)
    done = threading.Event()
    reply = []

    def run():
        try:
            reply.append(_fetch_chain(url, ssl_context, budget))
        except InterruptedError:
            reply.append((None, budget.current, "", "", "STOPPED"))
        except ssl.SSLCertVerificationError as exc:
            reply.append((None, budget.current, "", "",
                          "MANUAL: TLS 证书校验失败，请检查证书信任链和系统时间：" + str(exc)[:300]))
        except (OSError, http.client.HTTPException) as exc:
            reply.append((None, budget.current, "", "", "网络异常: " + str(exc)[:500]))
        except Exception as exc:
            reply.append((None, budget.current, "", "", "MANUAL: " + str(exc)[:500]))
        finally:
            _NETWORK_SLOTS.release()
            done.set()

    try:
        while not _NETWORK_SLOTS.acquire(timeout=min(0.05, budget.remaining())):
            pass
        try:
            threading.Thread(target=run, name="PublicHTTP", daemon=True).start()
        except BaseException:
            _NETWORK_SLOTS.release()
            raise
        while not done.wait(min(0.05, budget.remaining())):
            pass
        if reply:
            return reply[0]
        return None, budget.current, "", "", "MANUAL: 网络线程异常终止"
    except (InterruptedError, TimeoutError) as exc:
        budget.abort()
        return None, budget.current, "", "", "STOPPED" if isinstance(exc, InterruptedError) else str(exc)


# =============================================================================
# HTML / 内嵌 JSON 解析与互动数据提取
# =============================================================================


class PageParser(HTMLParser):
    """只解析静态 HTML；不执行 JavaScript，不把脚本错误模板当可见正文。"""
    SKIP = {"style", "noscript", "svg", "template", "head"}
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link",
            "meta", "param", "source", "track", "wbr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title_parts = []
        self.visible = []
        self.meta = {}
        self.scripts = []
        self.current_script = None
        self.stack = []
        self.canonical = ""
        self.identities = set()
        self.has_password = False
        self.ignored_script = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        inactive = any(h or t in ("template", "noscript", "svg", "style", "textarea", "iframe")
                       for t, h in self.stack)
        if tag == "input" and not inactive and (attrs.get("type") or "").lower() == "password":
            self.has_password = True
        if tag == "meta" and not inactive:
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key and attrs.get("content"):
                self.meta.setdefault(key, attrs["content"])
                if key == "og:url":
                    self.identities.add(attrs["content"])
        if tag == "link" and not inactive and "canonical" in (attrs.get("rel") or "").lower().split():
            self.canonical = attrs.get("href") or ""
            if self.canonical:
                self.identities.add(self.canonical)
        if tag == "script":
            self.ignored_script = inactive or "hidden" in attrs or "src" in attrs
            self.current_script = (attrs, [])
        if tag not in self.VOID:
            if len(self.stack) >= 256:
                raise ValueError("HTML 嵌套过深")
            hidden = ("hidden" in attrs or attrs.get("aria-hidden") == "true"
                      or "display:none" in (attrs.get("style") or "").replace(" ", "").lower())
            self.stack.append((tag, hidden))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self.VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if tag == "script" and self.current_script is not None:
            attrs, chunks = self.current_script
            if not self.ignored_script and chunks:
                if len(self.scripts) >= 512:
                    raise ValueError("脚本过多")
                self.scripts.append((attrs, "".join(chunks)))
            self.current_script = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        if self.current_script is not None:
            self.current_script[1].append(data)
        elif any(tag == "title" for tag, _ in self.stack):
            self.title_parts.append(data)
        elif not any(tag in self.SKIP or hidden for tag, hidden in self.stack):
            self.visible.append(data)


def parse_page(html_text: str) -> PageParser:
    if len(html_text) > MAX_BODY_BYTES or html_text.count("<") > 60000:
        raise ValueError("HTML 过大或标签过多")
    parser = PageParser()
    parser.feed(html_text)
    parser.close()
    return parser


def _compact_text(text: str) -> str:
    # Tcl/CSV/JSON 安全：移除 NUL、无效代理码点及其他不可见控制字符。
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", "", text)
    return " ".join(text.split())


def extract_title_and_meta(html_text: str) -> Tuple[str, str, str]:
    p = parse_page(html_text)
    return (_compact_text("".join(p.title_parts)), _compact_text(p.meta.get("og:title", "")),
            _compact_text(p.meta.get("description") or p.meta.get("og:description", "")))


def extract_visible_text(html_text: str) -> str:
    return _compact_text(" ".join(parse_page(html_text).visible))


def extract_balanced_json_slice(text: str, start_idx: int) -> Optional[str]:
    """从指定 '{' 或 '[' 位置安全截取平衡括号的 JSON/JS 对象子串，避免正则回溯卡顿"""
    if start_idx < 0 or start_idx >= len(text):
        return None
    open_ch = text[start_idx]
    if open_ch not in "{[":
        return None
    close_ch = "}" if open_ch == "{" else "]"

    depth = 0
    in_str = False
    str_quote = ""
    escape = False
    limit = min(len(text), start_idx + 1_500_000)

    for i in range(start_idx, limit):
        ch = text[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == str_quote:
                in_str = False
        else:
            if ch in ('"', "'"):
                in_str = True
                str_quote = ch
            elif ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
    return None


class _JSONConflict(ValueError):
    pass


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _JSONConflict("JSON 对象存在重复字段")
        result[key] = value
    return result


def safe_load_embedded_json(raw: str) -> Optional[Any]:
    if not raw:
        return None
    if (len(raw) > MAX_BODY_BYTES or raw.count("{") + raw.count("[") > 30000
            or raw.count(",") > 120000):
        raise ValueError("JSON 数据量过大")
    try:
        return json.loads(raw, object_pairs_hook=_unique_object)
    except _JSONConflict:
        raise
    except (ValueError, RecursionError):
        if "undefined" not in raw:
            return None
    # 单次扫描，跳过字符串和转义符。只替换字符串外的 JS undefined。
    inside = False
    start = 0
    chunks = []
    for token in re.finditer(r'\\.|"|\bundefined\b', raw):
        if token[0] == '"':
            inside = not inside
        elif not inside and token[0] == "undefined":
            chunks.extend((raw[start:token.start()], "null"))
            start = token.end()
    if not chunks or inside:
        return None
    chunks.append(raw[start:])
    try:
        return json.loads("".join(chunks), object_pairs_hook=_unique_object)
    except _JSONConflict:
        raise
    except (ValueError, RecursionError):
        return None


def extract_embedded_json_objects(html_text: str, page: Optional[PageParser] = None) -> List[Any]:
    results: List[Any] = []
    if html_text.lstrip().startswith(("{", "[")):
        obj = safe_load_embedded_json(html_text)
        if obj is not None:
            results.append(obj)
    page = page or parse_page(html_text)
    var_pattern = re.compile(
        r"(?:^|[;\n])[ \t\r]*(?:window\.(?:__INITIAL_STATE__|_ROUTER_DATA|__APOLLO_STATE__|\$render_data)|var\s+\$render_data)\s*=\s*"
    )
    assignments = 0
    for attrs, body in page.scripts:
        body = body.strip()
        sid = (attrs.get("id") or "").lower()
        typ = (attrs.get("type") or "").lower()
        if sid in ("render_data", "__universal_data_for_rehydration__", "js-initialdata",
                   "__next_data__") or typ in ("application/ld+json", "application/json"):
            if len(results) >= 32:
                raise ValueError("JSON 对象过多")
            if body[:3].lower() in ("%7b", "%5b"):
                body = urllib.parse.unquote(body, errors="strict")
            obj = safe_load_embedded_json(body)
            if obj is not None:
                results.append(obj)
                continue
        for m in var_pattern.finditer(body):
            if len(results) >= 32 or assignments >= 24:
                raise ValueError("JSON 赋值过多")
            assignments += 1
            raw_slice = extract_balanced_json_slice(body, m.end())
            if raw_slice:
                obj = safe_load_embedded_json(raw_slice)
                if obj is not None:
                    results.append(obj)
    return results


def normalize_count_value(val: Any) -> str:
    """保留真实零值和合法缩写；拒绝负值、非有限数和畸形单位。"""
    if isinstance(val, bool) or val is None:
        return ""
    if isinstance(val, int):
        return str(val) if 0 <= val < 10**30 else ""
    if isinstance(val, float):
        return str(int(val)) if 0 <= val < 2**53 and val.is_integer() else ""
    if isinstance(val, str):
        val = val.strip()
        if len(val) > 64:
            return ""
        if "," in val:
            if not re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?[万亿wWkKmM]?\+?", val):
                return ""
            val = val.replace(",", "")
        if len(val) <= 40 and VALID_COUNT_RE.fullmatch(val):
            return val
    return ""


def content_identity(url: str, platform_name: str) -> str:
    """只认完整路由，避免从搜索路径、评论子页或嵌入的链接提取 ID。"""
    try:
        p = parsed_http_url(url)
    except ValueError:
        return ""
    if re.search(r"(?i)%2f|%5c", p.path):
        return ""
    path = urllib.parse.unquote(p.path)
    patterns = {
        "抖音": (r"/(?:share/)?(?:video|note)/([0-9]+)",),
        "小红书": (r"/(?:explore|discovery/item|user/profile/[0-9a-fA-F]{24})/([0-9a-fA-F]{24})",),
        "今日头条": (r"/(?:article|item|group)/([0-9]+)", r"/i([0-9]+)", r"/w/a([0-9]+)"),
        "微博": (r"/(?:detail|status)/([A-Za-z0-9]+)", r"/[0-9]+/([A-Za-z0-9]+)"),
        "哔哩哔哩": (r"/video/(BV[A-Za-z0-9]+|av[0-9]+)",),
        "快手": (r"/(?:short-video|photo)/([A-Za-z0-9_-]+)",),
    }
    match_id = ""
    for pattern in patterns.get(platform_name, ()):
        match = re.fullmatch(pattern + r"/?", path)
        if match:
            match_id = match.group(1)
            break
    if platform_name == "抖音":
        if not match_id and path.strip("/") not in ("", "discover", "recommend", "search"):
            return ""
        try:
            query = urllib.parse.parse_qs(p.query, keep_blank_values=True, max_num_fields=256)
        except ValueError:
            return ""
        ids = set(query.get("modal_id", []) + query.get("aweme_id", []))
        if match_id:
            ids.add(match_id)
        if len(ids) != 1:
            return ""
        match_id = ids.pop()
        if not re.fullmatch(r"[0-9]+", match_id):
            return ""
    if not match_id or len(match_id) > 64:
        return ""
    return match_id.lower() if platform_name == "小红书" else match_id


def _short_link(p):
    host = _ascii_host(p.hostname)
    if host in ("v.douyin.com", "xhslink.com", "www.xhslink.com", "t.cn", "b23.tv",
                "v.kuaishou.com", "toutiao.com", "www.toutiao.com", "m.toutiao.com"):
        if host in ("toutiao.com", "www.toutiao.com", "m.toutiao.com"):
            return bool(re.fullmatch(r"/(?:is/|a/)?[A-Za-z0-9_-]{4,64}/?", p.path)) and (
                p.path.startswith(("/is/", "/a/")) or host == "toutiao.com")
        return bool(re.fullmatch(r"/(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/?", p.path))
    return False


_ID_FIELDS = {
    "抖音": ("aweme_id", "awemeId"),
    "小红书": ("noteId", "note_id"),
    "今日头条": ("group_id", "groupId", "item_id", "itemId", "article_id", "articleId"),
    "微博": ("idstr", "mid", "mblogid", "mblog_id", "id"),
    "哔哩哔哩": ("bvid", "aid"),
    "快手": ("photoId", "photo_id"),
}
_GENERIC_PARENTS = {
    "抖音": {"awemedetail", "itemstruct", "awemeinfo"},
    "小红书": {"note", "notedetail"},
    "今日头条": {"articleinfo", "articledetail"},
    "微博": {"status", "mblog"},
    "哔哩哔哩": {"videodata"},
    "快手": {"photo", "photodetail"},
}
_STAT_FIELDS = {
    "抖音": (("digg_count", "diggCount", "like_count", "likeCount"),
           ("comment_count", "commentCount"), ("share_count", "shareCount")),
    "今日头条": (("digg_count", "diggCount", "like_count", "likeCount"),
              ("comment_count", "commentCount", "comments_count"),
              ("share_count", "shareCount", "forward_count", "forwardCount")),
    "小红书": (("likedCount", "liked_count", "likeCount", "like_count"),
            ("commentCount", "comment_count"), ("shareCount", "share_count")),
    "微博": (("attitudes_count",), ("comments_count",), ("reposts_count",)),
    "哔哩哔哩": (("like",), ("reply",), ("share",)),
    "快手": (("likeCount", "realLikeCount"), ("commentCount",), ("shareCount",)),
}
_METRICS = ("likes", "comments", "shares")
_LD_TYPES = ("Article", "NewsArticle", "SocialMediaPosting", "VideoObject", "BlogPosting")
_NOISE_KEYS = ("recommend", "related", "comment", "replies", "replylist", "suggest", "feed",
               "similar", "trending", "hotlist", "searchresult", "retweeted", "playlist",
               "otherpost", "morelike", "sidebar", "userprofile", "historylist", "guessyoulike")
_SKIP_KEYS = {"rec", "recs", "user", "author", "users", "userinfo", "profile", "profiles",
              "itemlist", "awemelist", "notelist", "postlist", "videolist", "articles",
              "statuses", "timeline", "ads", "adlist", "cards", "list", "previews", "preview",
              "statistics", "stats", "stat", "interactinfo", "interactionstatistic"}


def _id_set(node, platform_name, parent, target_id, is_ld=False, stat=False):
    fields = list(_ID_FIELDS.get(platform_name, ()))
    if (stat or parent in _GENERIC_PARENTS.get(platform_name, ())
            or any(field in node for field in fields)):
        # 若已有专用标识，通用 ID 也不能与其冲突。孤立的 id 仍不能证明作品身份。
        fields.append("id")
    ids = set()
    for name in fields:
        value = node.get(name)
        if type(value) not in (str, int) or value == "":
            continue
        identifier = str(value)
        # 微博同时包含数字 mid 与区分大小写的短码，B 站同时包含 aid 及 bvid。
        if platform_name == "微博":
            if name in ("mblogid", "mblog_id"):
                if target_id.isdigit() and not identifier.isdigit():
                    continue
            elif not target_id.isdigit() and identifier.isdigit():
                continue
        if platform_name == "哔哩哔哩":
            if name == "aid":
                if not target_id.startswith("av"):
                    continue
                identifier = "av" + identifier
            if name == "bvid" and target_id.startswith("av"):
                continue
        if platform_name == "小红书":
            identifier = identifier.lower()
        ids.add(identifier)
    if is_ld:
        for key in ("url", "@id", "mainEntityOfPage"):
            val = node.get(key)
            if isinstance(val, dict):
                val = val.get("@id") or val.get("url")
            if isinstance(val, str) and val.startswith(("http://", "https://")):
                platform_key = detect_platform(val)
                identity = content_identity(val, platform_key)
                if identity:
                    ids.add(identity if platform_key == platform_name else "!")
    return ids


def _notice(node):
    state = node.get("status")
    if isinstance(state, str) and state.lower() in (
            "deleted", "removed", "private", "forbidden", "blocked", "unavailable", "not_found"):
        return state
    for error in (node, node.get("filter_detail"), state):
        if not isinstance(error, dict):
            continue
        for key in ("notice", "detail_msg", "errorMsg", "error_msg", "status_msg", "statusMsg"):
            val = error.get(key)
            if isinstance(val, str) and val.strip().lower() not in ("", "ok", "success", "成功"):
                return val.strip()[:150]
        for key in ("is_deleted", "isDeleted", "deleted", "is_delete", "isDelete", "is_private",
                    "isPrivate", "is_blocked", "isBlocked", "is_forbidden", "isForbidden"):
            if error.get(key) in (1, "1", "true", "True"):
                return key
        for key in ("status_code", "statusCode", "error_code", "errorCode", "private_status"):
            if error.get(key) not in (None, False, "0", ""):
                return key
        if error.get("is_available") in (0, "0", "false") or error.get("isAvailable") in (0, "0", "false"):
            return "不可用"
    return ""


def _collect_counts(node, platform_name, target_id, values, is_ld):
    sources = [node] if platform_name != "哔哩哔哩" else []
    for key in ("statistics", "stats", "stat", "interactInfo", "interact_info"):
        child = node.get(key)
        if isinstance(child, dict):
            if platform_name == "微博" and not target_id.isdigit():
                numbers = {str(node[key]) for key in ("id", "idstr", "mid") if key in node}
                if any(str(child.get(key)).isdigit() and str(child[key]) not in numbers
                       for key in ("id", "idstr", "mid")):
                    continue
            owners = _id_set(child, platform_name, "", target_id, stat=True)
            if owners and owners != {target_id}:
                continue
            sources.append(child)
    for source in sources:
        for label, fields in zip(_METRICS, _STAT_FIELDS[platform_name]):
            for field in fields:
                value = normalize_count_value(source.get(field))
                if value:
                    values[label].add(value)
    if not is_ld:
        return
    counters = node.get("interactionStatistic", [])
    if isinstance(counters, dict):
        counters = [counters]
    if isinstance(counters, list):
        for counter in counters:
            if not isinstance(counter, dict):
                continue
            owners = _id_set(counter, platform_name, "", target_id, stat=True)
            if owners and owners != {target_id}:
                continue
            action = counter.get("interactionType", "")
            if isinstance(action, dict):
                action = action.get("@type", "")
            if not isinstance(action, str):
                continue
            action = action.rstrip("/").rsplit("/", 1)[-1].lower()
            category = {"likeaction": "likes", "commentaction": "comments",
                        "shareaction": "shares"}.get(action)
            count = normalize_count_value(counter.get("userInteractionCount"))
            if category and count:
                values[category].add(count)


def walk_json_for_signals(obj: Any, platform_name: str, target_id: str = "",
                          target_url: str = "") -> Dict[str, Any]:
    """限定平台、作品标识与统计字段。不同来源冲突时仅留空对应指标。"""
    found = {"has_content": False, "title": "", "likes": "", "comments": "", "shares": "",
             "deleted_reason": "", "blocked_reason": ""}
    if not target_id or platform_name not in _ID_FIELDS:
        return found
    fingerprints = {
        "抖音": ("desc", "video", "images", "image_list"),
        "小红书": ("title", "desc", "imageList", "video", "interactInfo"),
        "今日头条": ("title", "content", "articleBody", "abstract", "headline"),
        "微博": ("text_raw", "text", "status_title", "pic_ids", "pics"),
        "哔哩哔哩": ("title", "desc", "stat"),
        "快手": ("caption", "video", "title", "coverUrls"),
    }[platform_name]
    values = {k: set() for k in _METRICS}
    stack = [(obj, "", "")]
    visited = 0
    while stack:
        node, parent, inherited_notice = stack.pop()
        visited += 1
        if visited > 20000:
            raise ValueError("JSON 节点过多，无法排除冲突")
        if isinstance(node, list):
            if parent and parent not in _GENERIC_PARENTS[platform_name] and parent not in (
                    "itemlistdetail", "detail", "awemedetail", "mainentity", "@graph"):
                continue
            if len(node) > 20000:
                raise ValueError("JSON 列表过长")
            stack.extend((child, parent, inherited_notice) for child in reversed(node)
                         if isinstance(child, (list, dict)))
            continue
        if not isinstance(node, dict):
            continue
        is_ld = node.get("@type") in _LD_TYPES
        ids = _id_set(node, platform_name, parent, target_id, is_ld)
        notice = inherited_notice or _notice(node)
        detail = parent in _GENERIC_PARENTS[platform_name]
        if ids and target_id not in ids and (detail or is_ld):
            found["blocked_reason"] = "详情对象标识不一致"
        if target_id in ids:
            if platform_name == "微博" and target_url and isinstance(node.get("user"), dict):
                path = parsed_http_url(target_url).path
                account = re.fullmatch(r"/([0-9]+)/[A-Za-z0-9]+/?", path)
                uid = node["user"].get("idstr") or node["user"].get("id")
                if account and uid and str(uid) != account.group(1):
                    found["blocked_reason"] = "微博用户与目标地址不一致"
                    continue
            if len(ids) != 1:
                found["blocked_reason"] = "同一对象包含冲突的作品 ID"
                continue
            if notice:
                found["blocked_reason"] = notice
                continue
            looks_like_post = is_ld or any(k in node for k in fingerprints)
            if platform_name == "微博" and not is_ld:
                looks_like_post = looks_like_post and (
                    "mblogid" in node or "mblog_id" in node or "mid" in node or
                    detail and any(k in node for k in ("attitudes_count", "comments_count", "reposts_count", "pic_ids")))
            title = next((_compact_text(node[k])[:120] for k in
                          ("title", "desc", "headline", "text_raw", "text", "status_title", "caption")
                          if isinstance(node.get(k), str) and node[k].strip()), "")
            has_body = bool(title or any(isinstance(node.get(k), (str, list, dict)) and node.get(k)
                            for k in ("video", "images", "imageList", "image_list", "content",
                                      "articleBody", "pic_ids", "pics", "coverUrls")))
            if title.lower().strip(" 。.!！?？:：") in _ERROR_TEXT:
                found["blocked_reason"] = "作品标题包含错误提示"
            elif looks_like_post and has_body:
                found["has_content"] = True
                found["title"] = found["title"] or title
                _collect_counts(node, platform_name, target_id, values, is_ld)
        for k, child in node.items():
            if not isinstance(child, (dict, list)):
                continue
            key = re.sub(r"[_\s-]", "", k.lower())
            if key in _SKIP_KEYS or any(marker in key for marker in _NOISE_KEYS):
                continue
            stack.append((child, key, notice))
    for k, vals in values.items():
        found[k] = next(iter(vals)) if len(vals) == 1 else ""
    found["_values"] = values
    return found


def is_redirected_to_homepage(original_url: str, final_url: str) -> bool:
    orig, fin = parsed_http_url(original_url), parsed_http_url(final_url)
    home = ("", "home", "discover", "recommend", "explore", "feed", "index")
    return (orig.netloc.lower(), orig.path, orig.query) != (fin.netloc.lower(), fin.path, fin.query) and (
        fin.path.strip("/").lower() in home and not content_identity(final_url, detect_platform(final_url))
    )


def _url_wall(url: str) -> str:
    p = parsed_http_url(url)
    host = (p.hostname or "").lower().rstrip(".")
    path = urllib.parse.unquote(p.path).lower().strip("/")
    # 匹配真实 host/path，不匹配 URL 参数中引用的字符串。
    if host in ("passport.weibo.com", "login.sina.com", "passport.toutiao.com", "wappass.baidu.com"):
        return "登录/验证域名"
    if re.search(r"(?:^|/)(?:login|signin|passport|captcha|verifycenter|visitor)(?:\.(?:html?|php))?(?:/|$)", path):
        return "登录/验证路径"
    return ""


_RESTRICTIONS = ("仅作者自己可见", "已设为私密", "由于作者设置，你暂时没有这条微博的查看权限",
                 "由于博主设置，目前内容暂不可见", "当前笔记暂时无法浏览", "该内容暂时无法查看",
                 "该内容暂无法查看", "此内容因违规无法查看", "此内容已被投诉")
_WALL_TERMS = STRONG_BLOCK_KEYWORDS + SOFT_LOGIN_KEYWORDS + _RESTRICTIONS + (
    "登录", "login", "sign in", "access denied", "just a moment...", "请登录后继续",
    "登录后查看全文", "请登录后查看", "登录后才能查看", "请完成验证", "验证码", "captcha", "请先登录后查看")
_AMBIGUOUS = ("抱歉，页面无法访问", "内容不见了", "作品已不见", "视频去哪了呢", "暂时无法访问")
_STRICT_DELETED = tuple(k for k in DELETED_KEYWORDS if k not in _RESTRICTIONS + _AMBIGUOUS)
_ERROR_TEXT = {s.lower().strip(" 。.!！?？:：") for s in _WALL_TERMS + DELETED_KEYWORDS + _AMBIGUOUS}


def _signals_on_page(page, title, visible):
    cleaned_title = title.lower().strip(" 。.!！?？:：")
    body = visible.lower().strip(" 。.!！?？:：") if len(visible) <= 500 else ""
    # 单独的登录按钮/页脚不构成登录墙。短页上的错误消息即使还有返回按钮也应引起复核。
    prompts = {cleaned_title, body}
    wall = next((k for k in _WALL_TERMS if k.lower().strip(" 。.!！?？:：") in prompts), "")
    deleted = next((k for k in _STRICT_DELETED if body == k.lower().strip(" 。.!！?？:：")), "")
    sample = (title[:250] + " " + visible[:500]).lower()
    uncertain = bool(prompts & _ERROR_TEXT)
    if not wall and len(visible) <= 500:
        wall = next((k for k in STRONG_BLOCK_KEYWORDS + _RESTRICTIONS + (
            "请登录后继续", "请先登录后查看", "请登录后查看", "登录后才能查看", "请完成验证", "access denied")
                     if k.lower() in sample), "")
    if not uncertain and len(visible) <= 500:
        uncertain = any(k.lower() in sample for k in _STRICT_DELETED + _AMBIGUOUS +
                        ("登录后查看全文", "登录后查看该内容", "请先登录", "404 not found", "登录后查看 登录"))
    if page.has_password and len(visible) < 800:
        wall = wall or "登录表单"
    return wall, deleted, uncertain


def _metadata_conflict(page, platform_name, final_id, final_url):
    if not final_id:
        return False
    for hint in page.identities:
        try:
            hint_url = urllib.parse.urljoin(final_url, hint)
            parsed_http_url(hint_url)
            p = detect_platform(hint_url)
            if p != platform_name or content_identity(hint_url, p) != final_id:
                return True
        except ValueError:
            return True
    return False


def classify_and_extract(original_url: str, http_status: Optional[int], final_url: str,
                         content_type: str, html_text: str, error_msg: Optional[str]
                         ) -> Tuple[str, str, str, str, str, str]:
    """仅对身份一致、无矛盾证据的目标作品报告互动数。"""
    def result(status, title="", note="", counts=("", "", "")):
        return status, _compact_text(title)[:120], *counts, _compact_text(note)[:1000]

    if error_msg == "STOPPED":
        return result(STATUS_PENDING, note="停止，尚未完成")
    if error_msg and error_msg.startswith("MANUAL:"):
        return result(STATUS_MANUAL, note=error_msg[7:].strip())
    if error_msg or http_status is None:
        return result(STATUS_TIMEOUT, note=error_msg or "网络请求失败")
    try:
        original = sanitize_url_for_request(original_url)
        final = sanitize_url_for_request(final_url)
        orig, fin = parsed_http_url(original), parsed_http_url(final)
    except ValueError:
        return result(STATUS_MANUAL, note="URL 无效")
    initial_platform, platform_name = detect_platform(original), detect_platform(final)
    wall = _url_wall(final)
    if http_status in (401, 403, 429, 451) or wall:
        return result(STATUS_LOGIN_BLOCKED, note=f"HTTP {http_status} / {wall or '访问受限'}")
    if http_status >= 500 or http_status == 408:
        return result(STATUS_TIMEOUT, note=f"HTTP {http_status} 服务器/请求异常")
    if http_status not in (200, 404, 410):
        return result(STATUS_MANUAL, note=f"HTTP {http_status} 未获得完整网页")
    if not _supported_mime(content_type):
        return result(STATUS_MANUAL, note=f"HTTP {http_status} 非网页资源，不能确认作品")
    initial_id = content_identity(original, initial_platform)
    final_id = content_identity(final, platform_name)
    same_resource = ((orig.netloc, orig.path or "/", orig.query) == (fin.netloc, fin.path or "/", fin.query))
    same_post = bool(initial_id and initial_platform == platform_name and initial_id == final_id)
    if platform_name == initial_platform == "微博" and same_post:
        users = [re.fullmatch(r"/([0-9]+)/[A-Za-z0-9]+/?", x.path) for x in (orig, fin)]
        if all(users) and users[0].group(1) != users[1].group(1):
            return result(STATUS_MANUAL, note="重定向改变了微博的用户标识")
    if (initial_platform != platform_name or (initial_id and not same_post)
            or is_redirected_to_homepage(original, final)
            or (orig.scheme == "https" and fin.scheme == "http")
            or (not initial_id and final_id and not _short_link(orig))
            or (not same_resource and not same_post and not (_short_link(orig) and final_id))):
        return result(STATUS_MANUAL, note="跳转后作品、路径或查询条件改变，无法确认原始目标")
    if fin.path.lower().rstrip("/").endswith(("/404", "/404.html")):
        return result(STATUS_MANUAL, note="疑似错误路由")
    mime = content_type.split(";", 1)[0].strip().lower()
    json_body = html_text.lstrip().startswith(("{", "[")) or "json" in mime
    try:
        if json_body:
            # JSON 文本中的 HTML 字符串不是 HTML 页面，不能把它再解析成脚本或错误提示。
            obj = safe_load_embedded_json(html_text)
            if not isinstance(obj, (dict, list)):
                return result(STATUS_MANUAL, note="无法解析 JSON 响应")
            page, objects = PageParser(), [obj]
        else:
            if mime == "text/plain":
                page = PageParser()
                page.visible.append(html_text)
            else:
                page = parse_page(html_text)
            objects = extract_embedded_json_objects(html_text, page) if final_id else []
        title = _compact_text("".join(page.title_parts))[:500]
        og_title = _compact_text(page.meta.get("og:title", ""))[:500]
        visible = _compact_text(" ".join(page.visible))
        generic = {x.lower() for x in GENERIC_SHELL_TITLES}
        best_title = og_title if title.lower() in generic and og_title else title
        if _metadata_conflict(page, platform_name, final_id, final):
            return result(STATUS_MANUAL, best_title, "canonical 或 og:url 与目标作品冲突")
        wall_prompt, deleted_prompt, uncertain = _signals_on_page(page, title, visible)
        values = {k: set() for k in _METRICS}
        has_content = False
        matched_notice = ""
        for obj in objects:
            sig = walk_json_for_signals(obj, platform_name, final_id, final)
            if sig["has_content"]:
                has_content = True
                if best_title.lower() in generic and sig["title"]:
                    best_title = sig["title"]
            if sig["blocked_reason"]:
                matched_notice = sig["blocked_reason"]
            for k, vals in sig.get("_values", {}).items():
                values[k].update(vals)
    except (ValueError, RecursionError, AssertionError, OverflowError) as exc:
        return result(STATUS_MANUAL, note=f"页面解析异常：{exc}")
    if has_content and (http_status != 200 or wall_prompt or deleted_prompt or uncertain or matched_notice):
        return result(STATUS_MANUAL, best_title, "目标数据与错误、权限或身份提示冲突")
    if wall_prompt and deleted_prompt:
        return result(STATUS_MANUAL, best_title, "受限提示与删除提示冲突")
    if wall_prompt:
        return result(STATUS_LOGIN_BLOCKED, best_title, f"页面提示：{wall_prompt}")
    if matched_notice:
        return result(STATUS_MANUAL, best_title, f"目标数据异常：{matched_notice}")
    if http_status in (404, 410):
        if not (same_resource or same_post) or _short_link(orig):
            return result(STATUS_MANUAL, best_title, "短链或其他地址的 HTTP 错误不能证明原作品已删除")
        if len(visible) > 1200 and not deleted_prompt:
            return result(STATUS_MANUAL, best_title, "错误状态伴随较长正文，需要复核")
        if (platform_name != "其他" and not final_id) or (uncertain and not deleted_prompt):
            return result(STATUS_MANUAL, best_title, "HTTP 错误缺少一致的目标证据")
        return result(STATUS_DELETED, best_title, f"HTTP {http_status} 目标页面不存在，仍可用浏览器确认")
    if deleted_prompt:
        if platform_name != "其他" and not final_id:
            return result(STATUS_MANUAL, best_title, "提示页无法绑定作品")
        return result(STATUS_DELETED, best_title, f"独立删除提示：{deleted_prompt}")
    if uncertain:
        return result(STATUS_MANUAL, best_title, "含有错误或访问提示，无法确认")
    if has_content and final_id:
        counts = tuple(next(iter(values[k])) if len(values[k]) == 1 else "" for k in _METRICS)
        note = "目标作品数据已匹配"
        if not all(counts):
            note += "；部分或全部互动数缺失/冲突，留空"
        return result(STATUS_VALID, best_title, note, counts)
    if platform_name == "其他" and mime in ("text/html", "application/xhtml+xml", ""):
        sample = (title + " " + visible[:500]).lower()
        suspicious = any(k.lower() in sample for k in
                         STRONG_BLOCK_KEYWORDS + SOFT_LOGIN_KEYWORDS + DELETED_KEYWORDS +
                         ("access denied", "sign in", "captcha", "not found"))
        if best_title.lower() not in generic and len(visible) >= 150 and not suspicious and same_resource:
            return result(STATUS_VALID, best_title, "通用网页静态正文可访问；未验证作品身份")
    return result(STATUS_MANUAL, best_title, "缺少目标作品对应的静态数据，可能需要 JS、登录或人工复核")


# 解析时 HTML、JSON 与文本可能同时驻留内存，限制并发解析数。
_PARSE_SLOTS = threading.BoundedSemaphore(4)


def check_single_url(index: int, url: str, timeout: float, retry_once: bool, ignore_ssl: bool,
                     stop_event: Optional[threading.Event] = None,
                     ssl_context: Optional[ssl.SSLContext] = None) -> CheckResult:
    t0 = time.perf_counter()
    if stop_event is not None and stop_event.is_set():
        return CheckResult(index=index, original_url=url)
    ssl_ctx = ssl_context or build_ssl_context(ignore_ssl=ignore_ssl)
    attempts = 2 if retry_once else 1
    for attempt in range(attempts):
        http_status, final_url, ctype, html_text, err_msg = fetch_url_once(url, timeout, ssl_ctx, stop_event)
        retryable = (err_msg and not err_msg.startswith(("MANUAL:", "STOPPED"))) or (
            http_status is not None and (http_status >= 500 or http_status == 408))
        if not retryable or attempt + 1 == attempts:
            break
        if stop_event is not None:
            if stop_event.wait(0.8):
                return CheckResult(index=index, original_url=url)
        else:
            time.sleep(0.8)
    with _PARSE_SLOTS:
        status, title, likes, comments, shares, note = classify_and_extract(
            url, http_status, final_url, ctype, html_text, err_msg)
    if attempt:
        note += "（已重试1次）"
    if ignore_ssl and status not in (STATUS_PENDING, STATUS_TIMEOUT):
        status, likes, comments, shares = STATUS_MANUAL, "", "", ""
        note = "SSL 校验已关闭，响应未验证；" + note
    return CheckResult(
        index=index, original_url=url, platform=detect_platform(url, final_url), status=status,
        http_status=str(http_status) if http_status is not None else "", title=title,
        likes=likes, comments=comments, shares=shares,
        elapsed=round(time.perf_counter() - t0, 2), final_url=final_url, note=note,
        checked_at=datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    )


# =============================================================================
# 粘贴链接弹窗组件
# =============================================================================


class PasteLinksDialog(tk.Toplevel):
    """允许用户直接粘贴链接或混合分享文案，实时预览自动提取去重后的条数"""

    def __init__(self, parent: tk.Misc, on_confirm: Callable[[List[str], bool], None]) -> None:
        super().__init__(parent)
        self.title("粘贴链接 / 分享文案")
        self.geometry("720x480")
        self.minsize(520, 360)
        self.transient(parent)
        self.grab_set()

        self._on_confirm = on_confirm
        self._extracted: List[str] = []

        self._build_ui()
        self._center_over_parent(parent)

    def _center_over_parent(self, parent: tk.Misc) -> None:
        self.update_idletasks()
        px = parent.winfo_rootx() + (parent.winfo_width() - self.winfo_width()) // 2
        py = parent.winfo_rooty() + (parent.winfo_height() - self.winfo_height()) // 2
        self.geometry(f"+{max(20, px)}+{max(20, py)}")

    def _build_ui(self) -> None:
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text="请粘贴包含 http/https 的链接或平台分享文案（程序会自动提取全部链接并保序去重）：",
        ).pack(anchor=tk.W, pady=(0, 6))

        self.text = scrolledtext.ScrolledText(frame, wrap=tk.WORD, font="TkFixedFont")
        self.text.pack(fill=tk.BOTH, expand=True)
        self._preview_job = None
        self.text.bind("<<Modified>>", self._schedule_preview)
        self.text.edit_modified(False)

        bottom = ttk.Frame(frame)
        bottom.pack(fill=tk.X, pady=(10, 0))

        self.count_var = tk.StringVar(value="已识别去重链接：0 条")
        ttk.Label(bottom, textvariable=self.count_var).pack(side=tk.LEFT)

        ttk.Button(bottom, text="取消", command=self.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(bottom, text="追加到当前列表", command=lambda: self._submit(append=True)).pack(
            side=tk.RIGHT, padx=(6, 0)
        )
        ttk.Button(bottom, text="载入并替换列表", command=lambda: self._submit(append=False)).pack(
            side=tk.RIGHT
        )

    def _schedule_preview(self, _event: Any = None) -> None:
        if not self.text.edit_modified():
            return
        self.text.edit_modified(False)
        if self._preview_job is not None:
            self.after_cancel(self._preview_job)
        self._preview_job = self.after(200, self._on_text_change)

    def destroy(self) -> None:
        if getattr(self, "_preview_job", None) is not None:
            self.after_cancel(self._preview_job)
        super().destroy()

    def _on_text_change(self, _event: Any = None) -> None:
        if self._preview_job is not None:
            self.after_cancel(self._preview_job)
            self._preview_job = None
        content = self.text.get("1.0", tk.END)
        try:
            self._extracted = extract_urls_from_text(content)
        except ValueError as exc:
            self._extracted = []
            self.count_var.set(str(exc))
            return
        self.count_var.set(f"已识别去重链接：{len(self._extracted)} 条")

    def _submit(self, append: bool) -> None:
        self._on_text_change()
        if not self._extracted:
            messagebox.showwarning("未识别到链接", "请先粘贴至少一条有效的 http:// 或 https:// 链接。", parent=self)
            return
        self._on_confirm(self._extracted, append)
        self.destroy()


# =============================================================================
# 单条详情弹窗
# =============================================================================


def open_http_in_browser(url: str, notify=None) -> None:
    """仅响应用户的显式点击。预检后由系统浏览器独立解析地址及后续跳转。"""
    def launch():
        try:
            raw = parsed_http_url(url)
            target = sanitize_url_for_request(url)
            p = parsed_http_url(target)
            _public_addresses(p.hostname, p.port or (443 if p.scheme == "https" else 80))
            if raw.fragment:
                target += "#" + urllib.parse.quote(raw.fragment, safe="/?:@!$&'()*+,;=-._~%")
            if sys.platform == "darwin":
                subprocess.Popen(["/usr/bin/open", target])
            elif sys.platform == "win32":
                os.startfile(target)
            elif not webbrowser.open(target):
                raise OSError("系统未配置浏览器")
        except Exception as exc:
            if notify is not None:
                notify.put(("NOTICE", _compact_text(f"无法打开链接：{exc}")[:250]))

    threading.Thread(target=launch, name="OpenBrowser", daemon=True).start()


class ResultDetailDialog(tk.Toplevel):
    """双击表格行查看完整字段详情，方便人工复核与复制"""

    def __init__(self, parent: tk.Misc, res: CheckResult, notify=None) -> None:
        super().__init__(parent)
        self.title(f"链接详情 - 第 {res.index} 条")
        self.geometry("680x440")
        self.minsize(520, 340)
        self.transient(parent)

        frame = ttk.Frame(self, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)

        info_text = scrolledtext.ScrolledText(frame, wrap=tk.WORD)
        info_text.pack(fill=tk.BOTH, expand=True)

        lines = [
            f"序号：{res.index}",
            f"平台：{res.platform}",
            f"检测状态：{res.status}",
            f"HTTP状态码：{res.http_status or '-'}",
            f"耗时：{res.elapsed:.2f} 秒" if res.status != STATUS_PENDING else "耗时：-",
            f"检测时间：{res.checked_at or '-'}",
            f"页面标题：{res.title or '-'}",
            f"点赞数：{res.likes or '（空）'}",
            f"评论数：{res.comments or '（空）'}",
            f"转发数：{res.shares or '（空）'}",
            f"备注：{res.note or '-'}",
            "",
            f"原始链接：\n{res.original_url}",
            "",
            f"最终链接：\n{res.final_url or '-'}",
        ]
        info_text.insert("1.0", "\n".join(lines))
        info_text.configure(state=tk.DISABLED)

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(btns, text="关闭", command=self.destroy).pack(side=tk.RIGHT, padx=(6, 0))
        if res.final_url and res.final_url != res.original_url:
            ttk.Button(
                btns,
                text="浏览器打开最终链接",
                command=lambda: open_http_in_browser(res.final_url, notify),
            ).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(
            btns,
            text="浏览器打开原始链接",
            command=lambda: open_http_in_browser(res.original_url, notify),
        ).pack(side=tk.RIGHT)


# =============================================================================
# 主桌面应用界面（tkinter）
# =============================================================================


@dataclass(frozen=True)
class _BatchWorker:
    """后台线程只持有普通数据、同步对象和缓存，不持有 Tk 应用或控件。"""
    stop_event: threading.Event
    result_queue: queue.Queue
    cache_mgr: CacheManager

    def run(self, jobs: List[Tuple[int, str]], concurrency: int, timeout: float,
            retry_once: bool, ignore_ssl: bool, task_id: str) -> None:
        work_q: "queue.Queue[Tuple[int, str]]" = queue.Queue()
        started = []
        try:
            # 共享只读 SSLContext，避免每个 URL 重复创建/加载证书。
            ssl_context = build_ssl_context(ignore_ssl)
            for job in jobs:
                work_q.put(job)

            def worker() -> None:
                while not self.stop_event.is_set():
                    try:
                        idx, url = work_q.get_nowait()
                    except queue.Empty:
                        return
                    try:
                        try:
                            res = check_single_url(idx + 1, url, timeout, retry_once, ignore_ssl,
                                                   self.stop_event, ssl_context)
                        except Exception as exc:
                            res = CheckResult(index=idx + 1, original_url=url, platform=detect_platform(url),
                                              status=STATUS_MANUAL, note=_compact_text(f"检测异常：{type(exc).__name__}: {exc}")[:1000],
                                              checked_at=datetime.datetime.now().isoformat(timespec="seconds"))
                        if res.status == STATUS_PENDING:
                            continue
                        try:
                            self.cache_mgr.append_result(task_id, res)
                        except Exception as exc:
                            self.stop_event.set()
                            self.result_queue.put(("ERROR", f"缓存写入失败：{exc}；此条未计入完成，请修复后续测。"))
                            return
                        # 已完成且写入成功的在途结果，即使点击停止仍保留。
                        self.result_queue.put(("RESULT", (idx, res)))
                    finally:
                        work_q.task_done()

            for _ in range(min(concurrency, len(jobs))):
                t = threading.Thread(target=worker, daemon=True)
                t.start()
                started.append(t)
        except Exception as exc:
            self.stop_event.set()
            self.result_queue.put(("ERROR", f"检测线程启动/初始化失败：{exc}"))
        finally:
            for t in started:
                t.join()
            self.result_queue.put(("DONE", self.stop_event.is_set()))


class SocialLinkCheckerApp:
    """社媒链接批量有效性检测桌面端主程序"""

    PAGE_SIZE_OPTIONS = ("200", "500", "1000", "2000")

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1320x800")
        self.root.minsize(920, 640)

        self.cache_mgr = CacheManager()

        # 当前任务数据（按 1-based index 顺序保存）
        self.task_id: str = ""
        self.source_name: str = ""
        self.urls: List[str] = []
        self.results: List[CheckResult] = []
        self.url_to_idx: Dict[str, int] = {}

        # 筛选与分页状态（确保 10,000+ 条数据界面依然丝滑流畅）
        self.filtered_indices: List[int] = []
        self.current_page: int = 1
        self.page_size: int = 500
        self._table_dirty: bool = False
        self._last_table_refresh: float = 0.0

        # 并发检测状态
        self.is_running: bool = False
        self.stop_event = threading.Event()
        self._closing = False
        self._io_busy = False
        self._io_finish = None
        self._has_session = False
        self._single_run = False
        self._run_error = ""
        self.result_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.run_start_time: float = 0.0
        self.run_completed_in_session: int = 0
        self.run_pending_total: int = 0

        # 统计计数缓存
        self.counts: Dict[str, int] = {s: 0 for s in ALL_STATUSES}
        self.checked_count: int = 0

        self._setup_style()
        self._build_ui()
        self._bind_events()
        self._check_last_session_hint()

        # 定时消费后台线程检测结果队列
        self._poll_token = self.root.after(100, self._poll_queue)

    def _setup_style(self) -> None:
        style = ttk.Style(self.root)
        system = platform.system()
        if system == "Windows":
            for theme in ("vista", "xpnative", "clam"):
                if theme in style.theme_names():
                    style.theme_use(theme)
                    break
            base_font = ("Microsoft YaHei UI", 9)
        elif system == "Darwin":
            if "aqua" in style.theme_names():
                style.theme_use("aqua")
            base_font = ("PingFang SC", 12)
        else:
            if "clam" in style.theme_names():
                style.theme_use("clam")
            base_font = ("Sans", 9)

        self.root.option_add("*Font", base_font)
        style.configure("Treeview", rowheight=26)
        style.configure("Treeview.Heading", font=(base_font[0], base_font[1], "bold"))

    def _build_ui(self) -> None:
        # 顶层容器
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill=tk.BOTH, expand=True)
        main.columnconfigure(0, weight=1)
        main.rowconfigure(4, weight=1)

        # ---- Row 0: 文件导入与缓存工具栏 ----
        bar_top = ttk.Frame(main)
        bar_top.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        self.btn_import = ttk.Button(bar_top, text="导入文件 (TXT/CSV)", command=self.on_import_file)
        self.btn_import.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_paste = ttk.Button(bar_top, text="粘贴链接", command=self.on_paste_links)
        self.btn_paste.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_resume_last = ttk.Button(bar_top, text="恢复上次任务", command=self.on_resume_last_session)
        self.btn_resume_last.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_clear_cache = ttk.Button(bar_top, text="清除当前缓存重测", command=self.on_clear_current_cache)
        self.btn_clear_cache.pack(side=tk.LEFT, padx=(0, 6))

        ttk.Button(
            bar_top,
            text="打开缓存目录",
            command=lambda: open_path_in_file_manager(self.cache_mgr.cache_dir),
        ).pack(side=tk.RIGHT)

        self.source_label_var = tk.StringVar(value="尚未导入链接（支持 TXT/CSV 或直接粘贴，可处理万级链接）")
        ttk.Label(bar_top, textvariable=self.source_label_var, foreground="#4B5563", width=36).pack(
            side=tk.LEFT, padx=(10, 10), fill=tk.X, expand=True
        )

        # ---- Row 1: 参数配置与启停/导出控制栏 ----
        bar_ctrl = ttk.LabelFrame(main, text="检测参数与操作", padding=(10, 6))
        bar_ctrl.grid(row=1, column=0, sticky="ew", pady=(0, 6))

        params = ttk.Frame(bar_ctrl)
        params.pack(fill=tk.X)
        actions = ttk.Frame(bar_ctrl)
        actions.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(params, text="并发数:").pack(side=tk.LEFT)
        self.concurrency_var = tk.IntVar(value=20)
        self.spin_concurrency = ttk.Spinbox(
            params, from_=1, to=100, width=5, textvariable=self.concurrency_var
        )
        self.spin_concurrency.pack(side=tk.LEFT, padx=(4, 14))

        ttk.Label(params, text="超时(秒):").pack(side=tk.LEFT)
        self.timeout_var = tk.IntVar(value=12)
        self.spin_timeout = ttk.Spinbox(
            params, from_=3, to=60, width=5, textvariable=self.timeout_var
        )
        self.spin_timeout.pack(side=tk.LEFT, padx=(4, 14))

        self.retry_var = tk.BooleanVar(value=True)
        self.chk_retry = ttk.Checkbutton(params, text="失败自动重试1次", variable=self.retry_var)
        self.chk_retry.pack(side=tk.LEFT, padx=(0, 14))

        self.ignore_ssl_var = tk.BooleanVar(value=False)
        self.chk_ssl = ttk.Checkbutton(params, text="忽略SSL证书校验", variable=self.ignore_ssl_var)
        self.chk_ssl.pack(side=tk.LEFT, padx=(0, 14))

        # 右侧核心操作按钮
        self.btn_export_txt = ttk.Button(actions, text="导出有效链接 TXT", command=self.on_export_valid_txt)
        self.btn_export_txt.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_export_csv = ttk.Button(actions, text="导出结果 CSV (UTF-8 BOM)", command=self.on_export_csv)
        self.btn_export_csv.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_stop = ttk.Button(actions, text="停止", command=self.on_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.RIGHT, padx=(6, 0))

        self.btn_start = ttk.Button(actions, text="开始检测", command=self.on_start)
        self.btn_start.pack(side=tk.RIGHT, padx=(6, 0))

        # ---- Row 2: 进度条与实时统计 ----
        bar_stats = ttk.Frame(main)
        bar_stats.grid(row=2, column=0, sticky="ew", pady=(0, 6))
        bar_stats.columnconfigure(0, weight=1)

        prog_row = ttk.Frame(bar_stats)
        prog_row.grid(row=0, column=0, sticky="ew")
        prog_row.columnconfigure(0, weight=1)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_bar = ttk.Progressbar(
            prog_row, orient=tk.HORIZONTAL, mode="determinate", variable=self.progress_var, maximum=100.0
        )
        self.progress_bar.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.progress_text_var = tk.StringVar(value="0 / 0 (0.0%) | 速率: 0.0 条/秒 | 剩余: --")
        ttk.Label(prog_row, textvariable=self.progress_text_var).grid(row=0, column=1, sticky="e")

        counts_row = ttk.Frame(bar_stats)
        counts_row.grid(row=1, column=0, sticky="w", pady=(5, 0))

        self.stat_labels: Dict[str, tk.StringVar] = {}
        badge_specs = [
            ("total", "总链接", "#111827"),
            (STATUS_VALID, "有效", "#059669"),
            (STATUS_DELETED, "已删除/不存在", "#DC2626"),
            (STATUS_LOGIN_BLOCKED, "需登录/受限", "#D97706"),
            (STATUS_TIMEOUT, "超时/无法访问", "#6B7280"),
            (STATUS_MANUAL, "需人工复核", "#4F46E5"),
        ]
        for key, label, color in badge_specs:
            var = tk.StringVar(value=f"{label}: 0")
            self.stat_labels[key] = var
            lbl = ttk.Label(counts_row, textvariable=var, foreground=color)
            lbl.pack(side=tk.LEFT, padx=(0, 16))

        # ---- Row 3: 筛选、搜索与分页栏 ----
        bar_filter = ttk.Frame(main)
        bar_filter.grid(row=3, column=0, sticky="ew", pady=(0, 6))

        ttk.Label(bar_filter, text="状态:").pack(side=tk.LEFT)
        self.filter_status_var = tk.StringVar(value="全部")
        self.cmb_status = ttk.Combobox(
            bar_filter,
            textvariable=self.filter_status_var,
            state="readonly",
            width=14,
            values=("全部", *ALL_STATUSES, STATUS_PENDING),
        )
        self.cmb_status.pack(side=tk.LEFT, padx=(4, 10))
        self.cmb_status.bind("<<ComboboxSelected>>", lambda _e: self.apply_filter(reset_page=True))

        ttk.Label(bar_filter, text="平台:").pack(side=tk.LEFT)
        self.filter_platform_var = tk.StringVar(value="全部平台")
        self.cmb_platform = ttk.Combobox(
            bar_filter,
            textvariable=self.filter_platform_var,
            state="readonly",
            width=11,
            values=("全部平台", *[p[0] for p in PLATFORM_DOMAINS], "其他"),
        )
        self.cmb_platform.pack(side=tk.LEFT, padx=(4, 10))
        self.cmb_platform.bind("<<ComboboxSelected>>", lambda _e: self.apply_filter(reset_page=True))

        ttk.Label(bar_filter, text="关键词:").pack(side=tk.LEFT)
        self.filter_kw_var = tk.StringVar()
        self.ent_kw = ttk.Entry(bar_filter, textvariable=self.filter_kw_var, width=22)
        self.ent_kw.pack(side=tk.LEFT, padx=(4, 6))
        self.ent_kw.bind("<Return>", lambda _e: self.apply_filter(reset_page=True))

        ttk.Button(bar_filter, text="筛选", command=lambda: self.apply_filter(reset_page=True)).pack(
            side=tk.LEFT, padx=(0, 4)
        )
        ttk.Button(bar_filter, text="重置", command=self.reset_filters).pack(side=tk.LEFT, padx=(0, 12))

        # 分页控制
        ttk.Button(bar_filter, text="下一页", command=self.next_page).pack(side=tk.RIGHT)
        self.page_info_var = tk.StringVar(value="第 1 / 1 页 (共 0 条)")
        ttk.Label(bar_filter, textvariable=self.page_info_var).pack(side=tk.RIGHT, padx=8)
        ttk.Button(bar_filter, text="上一页", command=self.prev_page).pack(side=tk.RIGHT)

        self.page_size_var = tk.StringVar(value="500")
        cmb_ps = ttk.Combobox(
            bar_filter,
            textvariable=self.page_size_var,
            state="readonly",
            width=6,
            values=self.PAGE_SIZE_OPTIONS,
        )
        cmb_ps.pack(side=tk.RIGHT, padx=(4, 10))
        cmb_ps.bind("<<ComboboxSelected>>", self._on_page_size_change)
        ttk.Label(bar_filter, text="每页:").pack(side=tk.RIGHT)

        # ---- Row 4: 结果列表 Treeview ----
        table_frame = ttk.Frame(main)
        table_frame.grid(row=4, column=0, sticky="nsew")
        table_frame.columnconfigure(0, weight=1)
        table_frame.rowconfigure(0, weight=1)

        columns = (
            "index",
            "platform",
            "status",
            "http_status",
            "title",
            "likes",
            "comments",
            "shares",
            "elapsed",
            "original_url",
            "final_url",
            "note",
        )
        self.tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse")

        col_specs = [
            ("index", "序号", 56, tk.CENTER),
            ("platform", "平台", 80, tk.CENTER),
            ("status", "检测状态", 110, tk.CENTER),
            ("http_status", "HTTP", 58, tk.CENTER),
            ("title", "页面标题", 210, tk.W),
            ("likes", "点赞数", 74, tk.E),
            ("comments", "评论数", 74, tk.E),
            ("shares", "转发数", 74, tk.E),
            ("elapsed", "耗时(s)", 68, tk.E),
            ("original_url", "原始链接", 240, tk.W),
            ("final_url", "最终链接", 220, tk.W),
            ("note", "备注", 220, tk.W),
        ]
        for cid, heading, width, anchor in col_specs:
            self.tree.heading(cid, text=heading)
            self.tree.column(cid, width=width, minwidth=45, anchor=anchor, stretch=(cid in ("title", "note")))

        # 状态配色标签
        self.tree.tag_configure(STATUS_VALID, background="#ECFDF5", foreground="#111827")
        self.tree.tag_configure(STATUS_DELETED, background="#FEF2F2", foreground="#111827")
        self.tree.tag_configure(STATUS_LOGIN_BLOCKED, background="#FFFBEB", foreground="#111827")
        self.tree.tag_configure(STATUS_TIMEOUT, background="#F3F4F6", foreground="#111827")
        self.tree.tag_configure(STATUS_MANUAL, background="#EEF2FF", foreground="#111827")
        self.tree.tag_configure(STATUS_PENDING, background="#FFFFFF", foreground="#111827")

        yscroll = ttk.Scrollbar(table_frame, orient=tk.VERTICAL, command=self.tree.yview)
        xscroll = ttk.Scrollbar(table_frame, orient=tk.HORIZONTAL, command=self.tree.xview)
        self.tree.configure(yscrollcommand=yscroll.set, xscrollcommand=xscroll.set)

        self.tree.grid(row=0, column=0, sticky="nsew")
        yscroll.grid(row=0, column=1, sticky="ns")
        xscroll.grid(row=1, column=0, sticky="ew")

        # 右键菜单
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="查看完整详情", command=self._ctx_view_detail)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="浏览器打开原始链接", command=lambda: self._ctx_open_url(final=False))
        self.context_menu.add_command(label="浏览器打开最终链接", command=lambda: self._ctx_open_url(final=True))
        self.context_menu.add_separator()
        self.context_menu.add_command(label="复制原始链接", command=lambda: self._ctx_copy_url(final=False))
        self.context_menu.add_command(label="复制最终链接", command=lambda: self._ctx_copy_url(final=True))
        self.context_menu.add_separator()
        self.context_menu.add_command(label="单独重新检测该链接", command=self._ctx_recheck_single)

        # ---- Row 5: 底部状态栏 ----
        self.status_bar_var = tk.StringVar(
            value=f"就绪 | 缓存目录：{self.cache_mgr.cache_dir} | 提示：双击表格行可查看详情，右键可打开或重测单条链接"
        )
        ttk.Label(main, textvariable=self.status_bar_var, relief=tk.SUNKEN, anchor=tk.W, padding=(6, 3)).grid(
            row=5, column=0, sticky="ew", pady=(6, 0)
        )

    def _bind_events(self) -> None:
        self.tree.bind("<Double-1>", lambda _e: self._ctx_view_detail())
        # 兼容 Windows (<Button-3>) 与 macOS (<Button-2> / Control-Click)
        self.tree.bind("<Button-3>", self._show_context_menu)
        self.tree.bind("<Button-2>", self._show_context_menu)
        self.tree.bind("<Control-Button-1>", self._show_context_menu)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if sys.platform == "darwin":
            self.root.createcommand("tk::mac::Quit", self.on_close)

    def _run_io(self, work, finish, message):
        """文件和缓存操作在后台执行。按钮、对话框及任务切换只在主线程更新。"""
        if self._io_busy or self._closing:
            return
        self._io_busy = True
        self._io_finish = finish
        self._set_running_ui_state(self.is_running)
        self.status_bar_var.set(message)
        out = self.result_queue

        def run():
            try:
                value = work()
            except Exception as exc:
                out.put(("IO", (None, _compact_text(f"{type(exc).__name__}：{exc}")[:800])))
            else:
                out.put(("IO", (value, "")))

        try:
            threading.Thread(target=run, name="FileIO", daemon=True).start()
        except Exception as exc:
            out.put(("IO", (None, f"无法启动文件线程：{exc}")))

    def _check_last_session_hint(self):
        manager = self.cache_mgr

        def load():
            session = manager.load_last_session()
            if not session:
                return None
            task_id, name, urls = session
            cached = manager.load_cached_results(task_id, urls)
            return name, len(urls), len(cached)

        def show(data):
            self._has_session = bool(data)
            self.btn_resume_last.configure(state=tk.NORMAL if data else tk.DISABLED)
            if data:
                name, total, checked = data
                self.status_bar_var.set(f"上次任务「{name}」已检测 {checked}/{total} 条，可恢复。旧版结果不复用。")
            else:
                self.status_bar_var.set("就绪 | 公网直连，不使用系统代理 | 双击查看详情，右键可单条重测")

        self._run_io(load, show, "正在读取上次任务…")

    def _load_urls(self, urls: List[str], source_name: str, check_resume: bool = True,
                   ask_cached: bool = False, inherit: Optional[List[CheckResult]] = None,
                   on_loaded=None):
        if self.is_running or self._io_busy or self._closing:
            return
        deduped = list(dict.fromkeys(urls))
        if not deduped or len(deduped) > MAX_URLS:
            messagebox.showwarning("无法载入", "请导入 1 至 50000 个不重复的 HTTP/HTTPS 链接。")
            return
        manager = self.cache_mgr
        inherited = {r.original_url: r for r in inherit or []}
        appending = inherit is not None
        if appending and deduped == self.urls:
            self.status_bar_var.set("没有新增链接。")
            return
        name = _compact_text(source_name)[:200]

        def prepare():
            task_id = compute_task_id(deduped)
            cached = manager.load_cached_results(task_id, deduped) if check_resume else {}
            return task_id, cached

        def choose(data):
            task_id, cached = data
            if cached and (ask_cached or appending):
                question = ("合并后的列表有历史结果。是否为新增链接恢复历史结果？"
                            "当前列表的结果和未检测状态都将保留。" if appending else
                            "此列表有历史检测结果。是否恢复历史结果？")
                choice = messagebox.askyesnocancel(
                    "历史结果可能过期", question + "\n是：恢复历史值。否：清除本次列表的旧结果。取消：保留原任务。")
                if choice is None:
                    self.status_bar_var.set("已取消载入，原任务未更改。")
                    return
                reuse = choice
            else:
                reuse = check_resume

            def save():
                rows = assemble_results(deduped, cached if reuse else {}, inherited)
                rewrite = appending or not reuse
                manager.activate_session(task_id, name, deduped, rows if rewrite else None)
                return task_id, rows

            self._run_io(save, apply, "正在保存任务…")

        def apply(data):
            task_id, rows = data
            self.urls, self.source_name, self.task_id = deduped, name, task_id
            self.url_to_idx = {u: i for i, u in enumerate(deduped)}
            self.results = rows
            self.tree.delete(*self.tree.get_children())
            self._has_session = True
            self.btn_resume_last.configure(state=tk.NORMAL)
            self._recompute_counts()
            self.reset_filters()
            self._table_dirty = False
            self._update_start_button_label()
            count = self.checked_count
            self.source_label_var.set(f"来源：{name} | 共 {len(rows)} 条链接（恢复 {count} 条）")
            self.status_bar_var.set(f"已载入 {len(rows)} 条，历史结果 {count} 条，待检测 {len(rows)-count} 条")
            if on_loaded:
                on_loaded()

        self._run_io(prepare, choose, "正在核对任务与历史记录…")

    def on_import_file(self):
        if self.is_running or self._io_busy:
            return
        file_path = filedialog.askopenfilename(
            title="选择包含链接的 TXT 或 CSV 文件",
            filetypes=[("文本 / CSV 文件", ("*.txt", "*.csv")), ("所有文件", "*")])
        if not file_path:
            return

        def load():
            content = read_text_file_auto_encoding(file_path)
            return extract_urls_from_file_text(content, Path(file_path).suffix.lower() == ".csv")

        self._run_io(load, lambda urls: self._load_urls(urls, Path(file_path).name, ask_cached=True),
                     "正在读取并提取文件中的链接…")

    def on_paste_links(self):
        if self.is_running or self._io_busy:
            return

        def handle(new_urls, append):
            if append and self.urls:
                self._load_urls(self.urls + new_urls, f"{self.source_name or '手工列表'} + 粘贴",
                                inherit=list(self.results))
            else:
                self._load_urls(new_urls, "粘贴导入", ask_cached=True)

        PasteLinksDialog(self.root, on_confirm=handle)

    def on_resume_last_session(self):
        if self.is_running or self._io_busy:
            return

        def resume(session):
            if not session:
                self._has_session = False
                self.btn_resume_last.configure(state=tk.DISABLED)
                self.status_bar_var.set("未找到可用的历史任务。")
                return
            _, name, urls = session
            self._load_urls(urls, name)

        self._run_io(self.cache_mgr.load_last_session, resume, "正在恢复上次任务…")

    def on_clear_current_cache(self) -> None:
        if self.is_running or self._io_busy:
            messagebox.showwarning("检测进行中", "请先停止当前检测任务。")
            return
        if not self.urls or not self.task_id:
            messagebox.showinfo("提示", "当前没有已加载的任务。")
            return
        if not messagebox.askyesno(
            "确认清除缓存",
            f"将清除当前任务（{len(self.urls)} 条链接）的已保存检测记录，所有链接将重置为“未检测”。确定继续？",
        ):
            return
        self._load_urls(self.urls, source_name=self.source_name, check_resume=False)

    # -------------------------------------------------------------------------
    # 并发调度与停止控制
    # -------------------------------------------------------------------------

    def _get_check_parameters(self) -> Tuple[int, float, bool, bool]:
        try:
            concurrency = max(1, min(100, int(self.concurrency_var.get())))
        except (ValueError, OverflowError, tk.TclError):
            concurrency = 20
        try:
            timeout = max(3, min(60, int(self.timeout_var.get())))
        except (ValueError, OverflowError, tk.TclError):
            timeout = 12
        self.concurrency_var.set(concurrency)
        self.timeout_var.set(timeout)
        return concurrency, float(timeout), bool(self.retry_var.get()), bool(self.ignore_ssl_var.get())

    def on_start(self) -> None:
        if self.is_running or self._io_busy or self._closing:
            return
        if not self.urls:
            messagebox.showinfo("提示", "请先导入 TXT/CSV 文件或粘贴链接。")
            return
        pending_indices = [i for i, r in enumerate(self.results) if r.status == STATUS_PENDING]
        if not pending_indices:
            if not messagebox.askyesno("全部已检测", "是否清除历史结果并全部重新检测？"):
                return
            # 清空缓存之前先征得 SSL 选项确认，避免取消后丢掉整批记录。
            params = self._confirmed_params()
            if params is None:
                return
            self._load_urls(self.urls, self.source_name, check_resume=False,
                            on_loaded=lambda: self._start_run(list(range(len(self.urls))), params=params))
            return
        self._start_run(pending_indices)

    def _confirmed_params(self):
        params = self._get_check_parameters()
        if params[3] and not messagebox.askyesno(
                "安全警告", "关闭 SSL 校验可能收到伪造响应，本次非网络失败只列为人工复核。继续？"):
            return None
        return params

    def _start_run(self, indices: List[int], single: bool = False, params=None) -> None:
        if self.is_running or self._io_busy or self._closing or not indices:
            return
        params = params or self._confirmed_params()
        if params is None:
            return
        concurrency, timeout, retry_once, ignore_ssl = params

        self.is_running = True
        self._single_run = single
        self._run_error = ""
        self.stop_event.clear()
        self.run_start_time = time.perf_counter()
        self.run_completed_in_session = 0
        self.run_pending_total = len(indices)
        self._set_running_ui_state(True)
        jobs = [(i, self.urls[i]) for i in indices]
        self.status_bar_var.set(f"正在检测：{len(jobs)} 条；结果实时保存。停止后等待在途请求结束。")
        try:
            threading.Thread(
                target=self._batch_worker().run,
                args=(jobs, 1 if single else concurrency, timeout, retry_once, ignore_ssl, self.task_id),
                daemon=True,
            ).start()
        except Exception as exc:
            self.is_running = False
            self._set_running_ui_state(False)
            messagebox.showerror("启动失败", str(exc))

    def _run_batch_worker(self, jobs: List[Tuple[int, str]], concurrency: int, timeout: float,
                          retry_once: bool, ignore_ssl: bool, task_id: str) -> None:
        self._batch_worker().run(jobs, concurrency, timeout, retry_once, ignore_ssl, task_id)

    def _batch_worker(self):
        return _BatchWorker(self.stop_event, self.result_queue, self.cache_mgr)

    def on_stop(self) -> None:
        if not self.is_running:
            return
        self.stop_event.set()
        self.btn_stop.configure(state=tk.DISABLED)
        self.status_bar_var.set("正在停止，等待当前进行中的请求结束（已完成进度已自动保存，可随时继续）...")

    def _set_running_ui_state(self, running: bool) -> None:
        state_idle = tk.DISABLED if running or self._io_busy else tk.NORMAL
        state_export = tk.DISABLED if self._io_busy else tk.NORMAL
        self.btn_export_txt.configure(state=state_export)
        self.btn_export_csv.configure(state=state_export)
        self.btn_import.configure(state=state_idle)
        self.btn_resume_last.configure(state=state_idle)
        self.btn_paste.configure(state=state_idle)
        self.btn_clear_cache.configure(state=state_idle)
        self.btn_start.configure(state=state_idle)
        self.spin_concurrency.configure(state=state_idle)
        self.spin_timeout.configure(state=state_idle)
        self.chk_retry.configure(state=state_idle)
        self.chk_ssl.configure(state=state_idle)
        self.btn_stop.configure(state=tk.NORMAL if running and not self.stop_event.is_set() else tk.DISABLED)
        if not running:
            self.btn_resume_last.configure(state=state_idle if self._has_session else tk.DISABLED)
            self._update_start_button_label()

    def _update_start_button_label(self) -> None:
        if not self.urls:
            self.btn_start.configure(text="开始检测")
            return
        pending = len(self.urls) - self.checked_count
        if 0 < pending < len(self.urls):
            self.btn_start.configure(text=f"继续检测 ({pending})")
        else:
            self.btn_start.configure(text="开始检测")

    # -------------------------------------------------------------------------
    # 主线程队列消费与高频刷新节流
    # -------------------------------------------------------------------------

    def _poll_queue(self) -> None:
        self._poll_token = None
        try:
            self._drain_queue()
        finally:
            # 单个渲染或文件回调异常不应让后续的 DONE 或关闭信号永久无人消费。
            try:
                if self.root.winfo_exists():
                    delay = 15 if not self.result_queue.empty() else 100
                    self._poll_token = self.root.after(delay, self._poll_queue)
            except tk.TclError:
                pass

    def _drain_queue(self) -> None:
        processed = 0
        finished_signal: Optional[bool] = None

        while processed < 150:
            try:
                kind, payload = self.result_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "IO":
                data, failure = payload
                finish, self._io_finish = self._io_finish, None
                self._io_busy = False
                self._set_running_ui_state(self.is_running)
                if not self._closing:
                    if failure:
                        self.status_bar_var.set(failure)
                        messagebox.showerror("文件或缓存操作失败", failure)
                    else:
                        finish(data)
                processed += 1
            elif kind == "NOTICE":
                self.status_bar_var.set(str(payload))
                processed += 1
            elif kind == "RESULT":
                idx, res = payload
                if 0 <= idx < len(self.results):
                    old = self.results[idx]
                    if self.urls[idx] != res.original_url:
                        processed += 1
                        continue
                    if old.status in self.counts:
                        self.counts[old.status] = max(0, self.counts[old.status] - 1)
                    if old.status == STATUS_PENDING and res.status != STATUS_PENDING:
                        self.checked_count += 1
                    if res.status in self.counts:
                        self.counts[res.status] += 1
                    self.results[idx] = res
                    self.run_completed_in_session += 1
                    self._table_dirty = True
                processed += 1


            elif kind == "ERROR":
                self._run_error = str(payload)
                self.status_bar_var.set(self._run_error)
                processed += 1

            elif kind == "DONE":
                finished_signal = bool(payload)
                self.is_running = False
                self._set_running_ui_state(False)
                break

        if processed > 0:
            self._update_progress_and_badges()

        now = time.perf_counter()
        if self._table_dirty and (now - self._last_table_refresh >= 0.35 or finished_signal is not None):
            self.apply_filter(reset_page=False)
            self._table_dirty = False
            self._last_table_refresh = now

        if finished_signal is not None:
            self._update_progress_and_badges()
            if self._run_error:
                self.status_bar_var.set(f"{self._run_error} 当前完成 {self.checked_count}/{len(self.urls)} 条")
            elif self._single_run:
                self.status_bar_var.set("单条重测结束" if not finished_signal else "单条重测已停止")
            elif finished_signal or self.checked_count != len(self.urls):
                self.status_bar_var.set(
                    f"已手动停止：当前已完成 {self.checked_count}/{len(self.urls)} 条，进度已增量保存，随时可点击继续检测"
                )
            else:
                self.status_bar_var.set(
                    f"全部检测完成！共 {len(self.urls)} 条 | 有效 {self.counts[STATUS_VALID]} | 已删除 {self.counts[STATUS_DELETED]} | 需登录/受限 {self.counts[STATUS_LOGIN_BLOCKED]} | 超时 {self.counts[STATUS_TIMEOUT]} | 需人工复核 {self.counts[STATUS_MANUAL]}"
                )

        if self._closing and not self.is_running and not self._io_busy:
            self.cache_mgr.close()
            self.root.destroy()
            return

    def _recompute_counts(self) -> None:
        self.counts = {s: 0 for s in ALL_STATUSES}
        self.checked_count = 0
        for r in self.results:
            if r.status != STATUS_PENDING:
                self.checked_count += 1
                if r.status in self.counts:
                    self.counts[r.status] += 1
        self._update_progress_and_badges()

    def _update_progress_and_badges(self) -> None:
        total = len(self.urls)
        pct = (self.checked_count / total * 100.0) if total > 0 else 0.0
        self.progress_var.set(pct)

        speed = 0.0
        eta_str = "--"
        if self.is_running and self.run_completed_in_session > 0:
            elapsed = max(0.1, time.perf_counter() - self.run_start_time)
            speed = self.run_completed_in_session / elapsed
            remaining = max(0, self.run_pending_total - self.run_completed_in_session)
            if speed > 0:
                eta_sec = int(remaining / speed)
                mins, secs = divmod(eta_sec, 60)
                hrs, mins = divmod(mins, 60)
                eta_str = f"{hrs:02d}:{mins:02d}:{secs:02d}" if hrs else f"{mins:02d}:{secs:02d}"

        self.progress_text_var.set(
            f"{self.checked_count} / {total} ({pct:.1f}%) | 速率: {speed:.1f} 条/秒 | 预计剩余: {eta_str}"
        )

        self.stat_labels["total"].set(f"总链接: {total}")
        self.stat_labels[STATUS_VALID].set(f"有效: {self.counts[STATUS_VALID]}")
        self.stat_labels[STATUS_DELETED].set(f"已删除/不存在: {self.counts[STATUS_DELETED]}")
        self.stat_labels[STATUS_LOGIN_BLOCKED].set(f"需登录/受限: {self.counts[STATUS_LOGIN_BLOCKED]}")
        self.stat_labels[STATUS_TIMEOUT].set(f"超时/无法访问: {self.counts[STATUS_TIMEOUT]}")
        self.stat_labels[STATUS_MANUAL].set(f"需人工复核: {self.counts[STATUS_MANUAL]}")

    # -------------------------------------------------------------------------
    # 筛选与分页渲染
    # -------------------------------------------------------------------------

    def reset_filters(self) -> None:
        self.filter_status_var.set("全部")
        self.filter_platform_var.set("全部平台")
        self.filter_kw_var.set("")
        self.apply_filter(reset_page=True)

    def _matching_indices(self, rows):
        st_filter = self.filter_status_var.get()
        pf_filter = self.filter_platform_var.get()
        kw = self.filter_kw_var.get().strip().lower()

        matched: List[int] = []
        for i, r in enumerate(rows):
            if st_filter != "全部" and r.status != st_filter:
                continue
            if pf_filter != "全部平台" and r.platform != pf_filter:
                continue
            if kw:
                hay = f"{r.original_url} {r.final_url} {r.title} {r.note}".lower()
                if kw not in hay:
                    continue
            matched.append(i)

        return matched

    def apply_filter(self, reset_page: bool = False) -> None:
        matched = self._matching_indices(self.results)
        self.filtered_indices = matched
        total_pages = max(1, (len(matched) + self.page_size - 1) // self.page_size)
        if reset_page:
            self.current_page = 1
        else:
            self.current_page = min(self.current_page, total_pages)
        self._render_current_page()

    def _render_current_page(self) -> None:
        total_matched = len(self.filtered_indices)
        total_pages = max(1, (total_matched + self.page_size - 1) // self.page_size)
        self.current_page = max(1, min(self.current_page, total_pages))

        start = (self.current_page - 1) * self.page_size
        end = min(total_matched, start + self.page_size)
        page_slice = self.filtered_indices[start:end]

        old_ids = tuple(self.tree.get_children())
        desired = tuple(str(idx) for idx in page_slice)
        selected = self.tree.selection()
        yview = self.tree.yview()
        if old_ids != desired:
            self.tree.delete(*old_ids)
        for idx in page_slice:
            r = self.results[idx]
            elapsed_txt = f"{r.elapsed:.2f}" if r.status != STATUS_PENDING else ""
            values = (
                    r.index,
                    r.platform,
                    r.status,
                    r.http_status,
                    r.title,
                    r.likes,
                    r.comments,
                    r.shares,
                    elapsed_txt,
                    r.original_url,
                    r.final_url,
                    r.note,
                )
            iid = str(idx)
            if old_ids == desired:
                if tuple(map(str, values)) != tuple(map(str, self.tree.item(iid, "values"))):
                    self.tree.item(iid, values=values, tags=(r.status,))
            else:
                self.tree.insert("", tk.END, iid=iid, values=values, tags=(r.status,))
        if old_ids != desired:
            if selected and selected[0] in desired:
                self.tree.selection_set(selected[0])
                self.tree.yview_moveto(yview[0])
        self.page_info_var.set(f"第 {self.current_page} / {total_pages} 页 (匹配 {total_matched} 条)")

    def _on_page_size_change(self, _event: Any = None) -> None:
        try:
            self.page_size = int(self.page_size_var.get())
        except Exception:
            self.page_size = 500
        self.current_page = 1
        self._render_current_page()

    def prev_page(self) -> None:
        if self.current_page > 1:
            self.current_page -= 1
            self._render_current_page()

    def next_page(self) -> None:
        total_pages = max(1, (len(self.filtered_indices) + self.page_size - 1) // self.page_size)
        if self.current_page < total_pages:
            self.current_page += 1
            self._render_current_page()

    # -------------------------------------------------------------------------
    # 右键菜单与单条重测
    # -------------------------------------------------------------------------

    def _get_selected_result(self) -> Optional[Tuple[int, CheckResult]]:
        sel = self.tree.selection()
        if not sel:
            return None
        try:
            idx = int(sel[0])
            return idx, self.results[idx]
        except Exception:
            return None

    def _show_context_menu(self, event: tk.Event) -> None:
        row_id = self.tree.identify_row(event.y)
        if row_id:
            self.tree.selection_set(row_id)
            try:
                self.context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.context_menu.grab_release()

    def _ctx_view_detail(self) -> None:
        item = self._get_selected_result()
        if item:
            ResultDetailDialog(self.root, item[1], self.result_queue)

    def _ctx_open_url(self, final: bool = False) -> None:
        item = self._get_selected_result()
        if not item:
            return
        res = item[1]
        url = (res.final_url if final and res.final_url else res.original_url)
        if url:
            open_http_in_browser(url, self.result_queue)

    def _ctx_copy_url(self, final: bool = False) -> None:
        item = self._get_selected_result()
        if not item:
            return
        res = item[1]
        url = (res.final_url if final and res.final_url else res.original_url)
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.status_bar_var.set(f"已复制到剪贴板：{url}")

    def _ctx_recheck_single(self) -> None:
        if self.is_running or self._io_busy:
            messagebox.showinfo("提示", "检测正在运行，请停止后再单独重测。")
            return
        item = self._get_selected_result()
        if item:
            self._start_run([item[0]], single=True)

    # -------------------------------------------------------------------------
    # 导出功能（UTF-8 BOM CSV 与有效链接 TXT）
    # -------------------------------------------------------------------------

    @staticmethod
    def _csv_safe(value: Any) -> Any:
        """对原值做前缀保护。仅检测时执行 Unicode 兼容归一化。"""
        if not isinstance(value, str):
            return value
        probe = unicodedata.normalize("NFKC", value)
        for c in probe:
            if c in "\t\r\n=+-@":
                return "'" + value
            if not c.isspace() and unicodedata.category(c) not in ("Cf", "Cc", "Mn"):
                break
        if re.fullmatch(r"[0-9]{16,}", value):
            return "'" + value
        return value

    @staticmethod
    def _write_csv(path, rows):
        with io.StringIO(newline="") as stream:
            writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
            writer.writerow(("序号", "原始链接", "平台", "检测状态", "HTTP状态码", "页面标题", "点赞数",
                             "评论数", "转发数", "耗时(秒)", "最终链接", "备注", "检测时间"))
            for r in rows:
                cells = (r.index, r.original_url, r.platform, r.status, r.http_status, r.title,
                         r.likes, r.comments, r.shares,
                         f"{r.elapsed:.2f}" if r.status != STATUS_PENDING else "",
                         r.final_url, r.note, r.checked_at)
                writer.writerow([SocialLinkCheckerApp._csv_safe(v) for v in cells])
            atomic_write_text(Path(path), stream.getvalue(), encoding="utf-8-sig")

    def _export_file(self, path, save, count):
        def finish(_):
            self.status_bar_var.set(f"已导出 {count} 条至 {path}")
            messagebox.showinfo("导出成功", f"已导出 {count} 条至：\n{path}")
        self._run_io(save, finish, "正在写入导出文件…")

    def on_export_csv(self):
        if not self.results or self._io_busy:
            return
        # 结果对象只做整行替换。对同一快照重新匹配，避免节流期索引错位。
        export_list = list(self.results)
        matched = self._matching_indices(export_list)
        if len(matched) != len(export_list):
            choice = messagebox.askyesnocancel(
                "选择导出范围", f"当前匹配 {len(matched)} 条，总计 {len(export_list)} 条。\n"
                "是：仅导出筛选结果。否：导出全部。取消：放弃导出。")
            if choice is None:
                return
            if choice:
                export_list = [export_list[i] for i in matched]
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        save_path = filedialog.asksaveasfilename(
            title="导出检测结果为 CSV（UTF-8 BOM）", defaultextension=".csv",
            initialfile=f"社媒链接检测结果_{ts}.csv",
            filetypes=[("CSV 文件 (UTF-8 BOM)", "*.csv"), ("所有文件", "*.*")])
        if save_path:
            self._export_file(save_path, lambda: SocialLinkCheckerApp._write_csv(save_path, export_list), len(export_list))

    def on_export_valid_txt(self):
        if self._io_busy:
            return
        valid_urls = [r.original_url for r in self.results if r.status == STATUS_VALID]
        if not valid_urls:
            messagebox.showinfo("无有效链接", "当前尚未检测到状态为“有效”的链接。")
            return
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        save_path = filedialog.asksaveasfilename(
            title="导出有效链接 TXT", defaultextension=".txt", initialfile=f"有效链接_{ts}.txt",
            filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if save_path:
            self._export_file(save_path, lambda: atomic_write_text(Path(save_path), "\n".join(valid_urls) + "\n"),
                              len(valid_urls))

    def on_close(self) -> None:
        if self._io_busy and not self._closing:
            self._closing = True
            self.on_stop()
            self.status_bar_var.set("等待文件操作完成后退出…")
            return
        if self._closing:
            if messagebox.askyesno("强制退出", "仍在等待请求或文件操作。强制退出可能丢失未完成的记录，是否退出？"):
                self.root.destroy()
            return
        if self.is_running:
            if not messagebox.askyesno(
                "确认退出", "检测尚未结束。将先停止任务并等待在途请求完成，保留已保存进度，然后退出。"):
                return
            self._closing = True
            self.on_stop()
            return
        if self._poll_token is not None:
            self.root.after_cancel(self._poll_token)
            self._poll_token = None
        self.cache_mgr.close()
        self.root.destroy()

# =============================================================================
# 程序入口
# =============================================================================


def enable_windows_hidpi() -> None:
    """在 Windows 高分屏上启用 DPI 感知，避免 tkinter 界面字体模糊"""
    if platform.system() == "Windows":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # type: ignore[attr-defined]
        except Exception:
            pass


class AppRoot(tk.Tk):
    def readprofile(self, baseName, className):
        # 独立应用无需自动执行用户目录或当前路径中的 Python、Tcl 配置脚本。
        return None

    def destroy(self):
        if sys.platform == "darwin":
            try:
                self.tk.deletecommand("tk::mac::Quit")
            except tk.TclError:
                pass
        super().destroy()

    def report_callback_exception(self, exc, val, tb):
        try:
            messagebox.showerror("界面操作异常", _compact_text(f"{exc.__name__}：{val}")[:600], parent=self)
        except tk.TclError:
            pass


def _run_window() -> None:
    enable_windows_hidpi()
    root = AppRoot()
    try:
        app = SocialLinkCheckerApp(root)
    except (OSError, ValueError, tk.TclError) as exc:
        messagebox.showerror("启动失败", f"无法初始化应用或缓存：{exc}", parent=root)
        root.destroy()
        return
    try:
        root.mainloop()
    finally:
        if not app.is_running and not app._io_busy:
            app.cache_mgr.close()


def main() -> None:
    # Tk 解释器只能在创建线程释放。先退出窗口所在的栈帧，再回收回调闭包。
    try:
        _run_window()
    finally:
        gc.collect()


if __name__ == "__main__":
    main()
