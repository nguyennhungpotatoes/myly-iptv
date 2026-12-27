#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
myly-iptv — Tự động đồng bộ nguồn từ khanh71/All-In-One-IPTV và lọc tối ưu
cho tivi Asanzo 32E800 (Android 4.4.4 / API 19) + app thisisfaizi/tv-channels 1.7.0.

Luồng chạy:
  Tầng 1: git clone --depth 1 upstream -> quét tĩnh (.py/.yml/.json/.txt/.sh/.m3u)
          -> trích URL nguồn (cả nguồn đang bật lẫn bị comment)
          -> curl kiểm tra từng nguồn -> lọc blacklist kênh ngừng hoạt động
          -> gộp & khử trùng kênh
  Tầng 2: kiểm tra từng kênh có thật sự phát được trên Android 4.4.4
          (HLS, TLS 1.2, không DRM/fMP4/codec lạ, quét sâu 2 lớp) -> chấm điểm
  Xuất:   android44.m3u (lọc chuẩn Android 4.4.4)
          http-only.m3u (chỉ link HTTP trong android44.m3u)
          all.m3u       (bản đầy đủ cho thiết bị đời mới: gồm cả kênh TLS 1.3, fMP4, HEVC/codec mới...)

Chỉ dùng thư viện chuẩn + git + curl. KHÔNG exec/eval code tải từ upstream.
"""

import ast
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

# ══════════════════════════════════════════════════════════════════════════
# KHỐI CẤU HÌNH — chỉnh trực tiếp trên web GitHub, không cần sửa phần dưới
# ══════════════════════════════════════════════════════════════════════════

UPSTREAM_REPOS = [
    "https://github.com/khanh71/All-In-One-IPTV.git",
]

FALLBACK_SOURCES = [
    # "https://raw.githubusercontent.com/.../nguon-that-su-song.m3u",
]

EXTRA_SOURCES = [
    "https://raw.githubusercontent.com/khanh71/All-In-One-IPTV/main/http-iptv.m3u",
    "https://raw.githubusercontent.com/hoiquanclick/hoiquan/refs/heads/main/vip.m3u",
    "https://raw.githubusercontent.com/vuminhthanh12/vuminhthanh12/refs/heads/main/vmttv",
    "https://raw.githubusercontent.com/Hannstcott/SunshineTr/refs/heads/main/sunshinetv.m3u",
    "https://gist.githubusercontent.com/vietlubu/692041ad78298d5492e8e8da888135d3/raw/3ecad1956e57080acbc97a0262bb3db9cdfd3c2d/IPTV-FPT.m3u",
]

BLOCK_SOURCES = [
    # "ten-mien-nguon-xau.example",
]

PINNED_CHANNELS = [
    {
        "name": "VTV2",
        "group": "VTV",
        "tvg_id": "vtv2hd",
        "tvg_logo": "",
        "url": "http://125hvt.ddns.net:21585/vtv2/playlist.m3u8",
    },
    {
        "name": "VTV1",
        "group": "VTV",
        "tvg_id": "vtv1hd",
        "tvg_logo": "",
        "url": "https://luuchieu.truyenhinhso.vn/media/live/C90B082632CD4A75F4B3EDB3/index.m3u8",
    },
]

BLOCK_DOMAINS = [
    "freem3u.xyz",   # thường trả 502 Bad Gateway
    "dethich.pw",    # redirect VieON: .hls.fmp4 tách track + token động
]

# Các lý do bị loại CHỈ vì không tương thích Android 4.4.4,
# nhưng vẫn giữ lại trong all.m3u cho điện thoại / TV đời mới.
ANDROID44_ONLY_REJECT_REASONS = {
    "SSL/TLS không hỗ trợ TLS 1.2",
    "Codec không hỗ trợ",
    "DRM #EXT-X-KEY",
    "fMP4",
    "fMP4/.m4s",
    "#EXT-X-MAP (fMP4)",
    "audio track fMP4",
}

# ── Tham số vận hành ──────────────────────────────────────────────────────
MAX_SOURCES_TO_PROBE = 120
CLONE_TIMEOUT = 30
SOURCE_TIMEOUT = 12
CHANNEL_TIMEOUT = 8
VTV_CHANNEL_TIMEOUT = 12
CONNECT_TIMEOUT = 5
MAX_WORKERS = 12
MAX_STREAMS_PER_NAME = 5
MAX_VARIANTS_PROBE = 2
MAX_BITRATE_OK = 3_500_000

OUTPUT_MAIN = "android44.m3u"
OUTPUT_HTTP = "http-only.m3u"
OUTPUT_ALL = "all.m3u"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/119.0.0.0 Safari/537.36"
)

IS_WINDOWS = os.name == "nt"
CURL = "curl.exe" if IS_WINDOWS else "curl"

SCAN_EXTS = (".py", ".yml", ".yaml", ".json", ".txt", ".sh")
PLAYLIST_EXTS = (".m3u", ".m3u8")

# ── Bộ lọc nhiễu ở tầng nguồn ─────────────────────────────────────────────
NOISE_RULES = [
    (r"api\.github\.com", "github_api"),
    (r"shields\.io", "shield_badge"),
    (r"imgur\.com", "imgur"),
    (r"postimg\.", "postimg"),
    (r"(?:^|[/.@])t\.me/", "telegram"),
    (r"facebook\.com", "facebook"),
    (r"youtu\.?be(?:\.com)?", "youtube"),
    (r"pypi\.org", "pypi"),
    (r"(?:^|[/.])python\.org", "python_org"),
    (r"myly-iptv", "self_repo"),
    (r"(?:^|[./_-])epg(?:[./_-]|$)", "epg"),
    (r"xmltv", "xmltv"),
    (r"\.(?:xml|gz|png|jpe?g|webp|svg|md)(?:[?#]|$)", "not_playlist_ext"),
]

BAD_CODECS = ("hvc1", "hev1", "av01", "vp09", "ac-3", "ec-3", "opus")

DRM_PATTERNS = [
    (r"#EXT-X-KEY:", "DRM #EXT-X-KEY"),
    (r"\.fmp4", "fMP4"),
    (r"\.m4s", "fMP4/.m4s"),
    (r"#EXT-X-MAP:", "#EXT-X-MAP (fMP4)"),
    (r'#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*URI="[^"]*\.(?:fmp4|m4s)"', "audio track fMP4"),
]

# ── Bộ lọc cứng kênh đã ngừng phát sóng / giải thể ────────────────────────
# Áp dụng ngay khi đọc playlist, TRƯỚC cả phân nhóm và kiểm tra URL.
# (KHÔNG đưa Vietoday vào đây vì Vietoday vẫn hoạt động — định tuyến sang Quốc tế.)
DEAD_CHANNEL_PATTERNS = [
    # Đài VTC (VTC1..VTC16, VTC HD, VTC Now, VTC TV)
    r"\bvtc\s*(?:[1-9]|1[0-6]|hd|now|tv)?\b",
    # VOVTV / Truyền hình VOV
    r"\bvov\s*tv\b",
    r"truyen\s*hinh\s*vov",
    # Truyền hình Thông tấn (VNEWS / TTXVN)
    r"\bvnews\b",
    r"\bttxvn\b",
    r"thong\s*tan",
    # Truyền hình Quốc hội Việt Nam
    r"quoc\s*hoi",
    r"\bqhtv\b",
    r"\bqh\s*tv\b",
    # Truyền hình Nhân Dân
    r"nhan\s*dan",
    # An Viên / BTV9 / AVG / MobiTV
    r"an\s*vien",
    r"\bbtv9\b",
    r"\bavg\b",
    r"\bmobitv\b",
]
DEAD_CHANNEL_RE = re.compile("|".join(DEAD_CHANNEL_PATTERNS), re.IGNORECASE)

# Nhóm chuẩn hoá (KHÔNG dùng emoji, KHÔNG số thứ tự).
# Đã bỏ nhóm "HTV & VTC" vì VTC đã ngừng phát sóng.
GROUP_CATEGORIES = [
    ("VTV",                  r"\bvtv\s*(?:[1-9](?:\s*(?:tay nam bo|tay nguyen))?|can\s*tho)\b"),
    ("Kênh Thiết yếu",       r"\b(?:qpvn|antv|vietnam\s*today|vn\s*today|vntoday|thiet yeu)\b"),
    ("Địa phương",           r"\b(?:dia phuong|local|thvl\s*\d*|ptth|thp\s*\d*|drt\s*\d*|thtpct\s*\d*|ntv\s*\d*|ttv\s*\d*|btv\s*\d*|dnrtv\s*\d*|qtv\s*\d*|nbtv\s*\d*)\b"),
    ("Giải trí",             r"\b(?:htvc|phim|giai tri|movie|cinema|entertainment|series|show|vtvgo|suc khoe|vui ve|sci-?fi|shopping|vietshopping)\b"),
    ("Thể thao",             r"\b(?:the thao|sport|euro|world cup|bong da|football|blv|uefa)\b"),
    ("Thiếu nhi",            r"\b(?:thieu nhi|kid|kids|cartoon|hoat hinh|anime)\b"),
    ("Khám phá",             r"\b(?:kham pha|tai lieu|discover|discovery|document|documentary|explore|geographic|animal|khoa hoc|nature|history)\b"),
    ("Âm nhạc",              r"\b(?:am nhac|nhac|music|mtv)\b"),
    ("Quốc tế",              r"\b(?:tin tuc|news|quoc te|international|cnn|bbc|aljazeera|thoi su|world|vietoday|vna\s*tv|vov\s*english|zdf)\b"),
]
GROUP_FALLBACK = "Kênh khác"
GROUP_BACKUP = "Kênh Dự phòng"
GROUP_RANKS = {name: rank for rank, (name, _pattern) in enumerate(GROUP_CATEGORIES)}
GROUP_RANKS[GROUP_FALLBACK] = len(GROUP_CATEGORIES)
GROUP_RANKS[GROUP_BACKUP] = len(GROUP_CATEGORIES) + 1

LOCAL_STATION_CODES = (
    "THVL", "THP", "DRT", "THTPCT", "NTV", "TTV", "BTV", "DNRTV", "QTV",
    "NBTV", "HANOITV", "PTTH",
)

# Thứ tự ưu tiên vùng miền trong nhóm "Địa phương":
# 0: Ninh Bình & lân cận -> 1: Miền Bắc -> 2: Miền Trung & Tây Nguyên -> 3: Miền Nam & ĐBSCL
LOCAL_PRIORITY_PROVINCES = (
    "ninh binh", "nam dinh", "ha nam", "thanh hoa", "hai phong", "quang ninh",
)
NORTH_PROVINCES = (
    "ha noi", "bac giang", "bac kan", "bac ninh", "cao bang", "dien bien",
    "ha giang", "hai duong", "hoa binh", "hung yen", "lai chau", "lang son",
    "lao cai", "phu tho", "son la", "thai binh", "thai nguyen", "tuyen quang",
    "yen bai",
)
CENTRAL_PROVINCES = (
    "da nang", "nghe an", "ha tinh", "quang binh", "quang tri", "thua thien hue",
    "quang nam", "quang ngai", "binh dinh", "phu yen", "khanh hoa", "ninh thuan",
    "binh thuan", "kon tum", "gia lai", "dak lak", "dak nong", "lam dong",
)
SOUTH_PROVINCES = (
    "ho chi minh", "binh duong", "dong nai", "binh phuoc", "tay ninh",
    "ba ria vung tau", "can tho", "vinh long", "an giang", "bac lieu",
    "ben tre", "ca mau", "dong thap", "hau giang", "kien giang", "long an",
    "soc trang", "tien giang", "tra vinh",
)

LOCAL_PROVINCES = LOCAL_PRIORITY_PROVINCES + NORTH_PROVINCES + CENTRAL_PROVINCES + SOUTH_PROVINCES
LOCAL_PROVINCE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(p) for p in LOCAL_PROVINCES) + r")\b"
)
LOCAL_STATION_RE = re.compile(
    r"\b(?:" + "|".join(LOCAL_STATION_CODES) + r")\s*\d*\b",
    re.IGNORECASE,
)

# Thứ tự cứng trong nhóm "Kênh Thiết yếu":
# CHỈ ghim cứng 3 kênh: QPVN (0) -> ANTV (1) -> Vietnam Today (2)
# Các kênh khác nếu lọt vào nhóm này xếp phía sau theo nhóm A–Z.
ESSENTIAL_ORDER_RE = [
    (re.compile(r"\b(?:qpvn|quoc\s*phong|qp-?vn)\b"), 0),
    (re.compile(r"\b(?:antv|an\s*ninh|cong\s*an)\b"), 1),
    (re.compile(r"\b(?:vietnam\s*today|vn\s*today|vntoday|vietnamtoday)\b"), 2),
    (re.compile(r"\b(?:hanoitv|hanoi\s*[12]|htv\s*\d*)\b"), 3),
    (re.compile(r"\bsctv\s*\d*\b"), 4),
    (re.compile(LOCAL_STATION_RE.pattern, re.IGNORECASE), 5),
]

VN_NAME_RE = re.compile(
    r"(?:[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]"
    r"|\b(?:vtvgo|vtv|htv|htvc|sctv|thvl|phim truyện|truyen hinh|viet|vn|"
    r"ha noi|hanoi|tp\.?\s*hcm|ho chi minh|vietnam\s*today)\b)",
    re.IGNORECASE,
)

# Chỉ giữ soft-pass cho các kênh VN thiết yếu còn đang hoạt động
VN_SOFT_PASS_RE = re.compile(
    r"(?<![a-z0-9])(?:vtv|htv|antv|qpvn|vietnam\s*today|vn\s*today|vntoday|thvl|sctv)",
    re.IGNORECASE,
)

ADULT_CONTENT_RE = re.compile(
    r"(?:xxx|adult|18\s*\+?|porn|porno|sex(?:y|cam)?|erotic|playboy|hustler|"
    r"brazzers|hentai|nsfw|cam4|onlyfans|xhamster|xvideos|redtube|nude|explicit)",
    re.IGNORECASE,
)

RADIO_ONLY_RE = re.compile(
    r"\b(?:fm\s*\d|\d+(?:\.\d+)?\s*mhz|radio|vov\s*[1-6]|phat thanh\s*fm)\b",
    re.IGNORECASE,
)

CURL_SSL_ERRORS = {35, 51, 53, 54, 58, 59, 60, 64, 66, 77, 80, 83, 90, 91}
CURL_TIMEOUT_ERRORS = {28}
CURL_DNS_ERRORS = {6}

VTV_CHANNEL_RE = re.compile(
    r"\bvtv\s*(?:[1-9](?:\s*(?:tay nam bo|tay nguyen))?|can tho)\b",
    re.IGNORECASE,
)


# ══════════════════════════════════════════════════════════════════════════
# TIỆN ÍCH CHUNG
# ══════════════════════════════════════════════════════════════════════════

def setup_stdout():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def log(msg=""):
    print(msg, flush=True)


def run_cmd(cmd, timeout=30, env=None):
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        return proc.stdout or "", proc.stderr or "", proc.returncode
    except subprocess.TimeoutExpired:
        return "", "TIMEOUT", -1
    except FileNotFoundError as exc:
        return "", f"NOT_FOUND: {exc}", -2
    except Exception as exc:
        return "", str(exc), -3


def read_text(path):
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


def strip_diacritics(text):
    text = (text or "").replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def is_dead_channel(name, group=""):
    """Loại bỏ kênh đã ngừng phát sóng / giải thể ngay trước khi phân loại & check URL."""
    text = strip_diacritics(f"{name or ''} {group or ''}").lower()
    return bool(DEAD_CHANNEL_RE.search(text))


# ══════════════════════════════════════════════════════════════════════════
# CURL
# ══════════════════════════════════════════════════════════════════════════

def curl_fetch(url, timeout=CHANNEL_TIMEOUT, user_agent=None, referer=None):
    fd, tmp_path = tempfile.mkstemp(suffix=".tmp")
    os.close(fd)
    try:
        cmd = [
            CURL, "-sS", "-L",
            "--http1.1",
            "--compressed",
            "--tlsv1.2", "--tls-max", "1.2",
            "--connect-timeout", str(CONNECT_TIMEOUT),
            "-m", str(timeout),
            "-A", user_agent or USER_AGENT,
        ]
        if referer:
            cmd += ["-e", referer]
        cmd += [
            "-w", "%{http_code}\t%{url_effective}",
            "-o", tmp_path,
            url,
        ]
        stdout, stderr, rc = run_cmd(cmd, timeout=timeout + 6)
        body = ""
        try:
            with open(tmp_path, "r", encoding="utf-8", errors="replace") as handle:
                body = handle.read()
        except OSError:
            body = ""

        parts = (stdout.strip().splitlines() or ["0"])[-1].split("\t")
        code = 0
        try:
            code = int(parts[0])
        except (ValueError, IndexError):
            code = 0
        effective = parts[1] if len(parts) > 1 and parts[1] else url

        return {
            "ok_net": rc == 0,
            "code": code,
            "effective_url": effective,
            "body": body,
            "curl_code": rc,
            "err_msg": (stderr or "").strip(),
        }
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def curl_error_reason(fetch):
    rc = fetch["curl_code"]
    if rc in CURL_SSL_ERRORS:
        return "SSL/TLS không hỗ trợ TLS 1.2"
    if rc in CURL_TIMEOUT_ERRORS:
        return "Timeout"
    if rc in CURL_DNS_ERRORS:
        return "Không phân giải được DNS"
    if rc != 0:
        return "Lỗi mạng/không kết nối được"
    return ""


# ══════════════════════════════════════════════════════════════════════════
# BỘ LỌC URL NGUỒN
# ══════════════════════════════════════════════════════════════════════════

def is_noise_url(url):
    low = url.lower()
    for pattern, _label in NOISE_RULES:
        if re.search(pattern, low):
            return True
    if "github.com" in low and "raw.githubusercontent.com" not in low:
        return True
    parsed = urlparse(url)
    if not parsed.path.strip("/") and not parsed.query:
        return True
    return False


def domain_of(url):
    try:
        return (urlparse(url).netloc or "").lower()
    except ValueError:
        return ""


def matches_any_domain(url, domains):
    host = domain_of(url)
    if not host:
        return False
    for item in domains:
        needle = (item or "").strip().lower()
        if needle and needle in host:
            return True
    return False


def matches_any_source(url, blocked_sources):
    low = url.lower()
    for item in blocked_sources:
        needle = (item or "").strip().lower()
        if needle and needle in low:
            return True
    return False


# ══════════════════════════════════════════════════════════════════════════
# TẦNG 1A — PHÂN TÍCH TĨNH REPO NGUỒN
# ══════════════════════════════════════════════════════════════════════════

URL_RE = re.compile(r"https?://[^\s\"'<>()\][,;]+", re.IGNORECASE)


def _fold_py_node(node, names, depth=0):
    if depth > 8:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_py_node(node.left, names, depth + 1)
        right = _fold_py_node(node.right, names, depth + 1)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        chunks = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                chunks.append(value.value)
            elif isinstance(value, ast.FormattedValue):
                inner = value.value
                if isinstance(inner, ast.Name) and inner.id in names:
                    chunks.append(names[inner.id])
                elif isinstance(inner, ast.Constant) and isinstance(inner.value, str):
                    chunks.append(inner.value)
                else:
                    return None
            else:
                return None
        return "".join(chunks)
    return None


def _is_commented_line(line, url):
    stripped = line.strip()
    if stripped.startswith("#") or stripped.startswith("//"):
        return True
    position = line.find(url)
    if position < 0:
        return False
    prefix = line[:position]
    in_quotes = False
    for char in prefix:
        if char in "\"'":
            in_quotes = not in_quotes
        elif char == "#" and not in_quotes:
            return True
    return False


def extract_urls_from_python(code, rel_path):
    found = []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return found

    names = {}
    for node in tree.body:
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        if not targets or value is None:
            continue
        folded = _fold_py_node(value, names)
        if folded is not None:
            for name in targets:
                names[name] = folded

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.extend(URL_RE.findall(node.value))
        elif isinstance(node, (ast.BinOp, ast.JoinedStr)):
            folded = _fold_py_node(node, names)
            if folded is not None:
                found.extend(URL_RE.findall(folded))

    lines = code.splitlines()
    result = []
    seen = set()
    for url in found:
        if url in seen or is_noise_url(url):
            continue
        seen.add(url)
        hosts = [ln for ln in lines if url in ln]
        commented = bool(hosts) and all(_is_commented_line(ln, url) for ln in hosts)
        result.append((url, not commented, rel_path))
    return result


def extract_urls_from_text_generic(code, rel_path):
    result = []
    seen = set()
    for line in code.splitlines():
        for url in URL_RE.findall(line):
            if is_noise_url(url):
                continue
            is_comment = _is_commented_line(line, url)
            key = (url, is_comment)
            if key in seen:
                continue
            seen.add(key)
            result.append((url, not is_comment, rel_path))
    return result


def extract_sources_from_m3u_header(text, rel_path):
    result = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("#EXTM3U-SOURCE:"):
            continue
        payload = stripped.split(":", 1)[1] if ":" in stripped else ""
        for url in URL_RE.findall(payload):
            if not is_noise_url(url):
                result.append((url, True, rel_path))
    return result


def discover_from_repo(repo_url, workdir, report):
    if not repo_url.lower().endswith(".git"):
        repo_url = repo_url.rstrip("/") + ".git"
    clone_dir = Path(workdir) / ("upstream_" + re.sub(r"\W+", "_", repo_url)[-40:])

    log(f"  · git clone --depth 1 {repo_url}")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    stdout, stderr, rc = run_cmd(
        [
            "git", "-c", "credential.helper=", "clone", "--depth", "1",
            "--single-branch", repo_url, str(clone_dir),
        ],
        timeout=CLONE_TIMEOUT,
        env=env,
    )
    if rc != 0 or not clone_dir.exists():
        reason = "timeout" if rc == -1 else (stderr.strip().splitlines() or ["lỗi"])[-1]
        log(f"  ! Clone thất bại ({reason}) -> dùng FALLBACK_SOURCES")
        report.append({"action": "clone", "repo": repo_url, "ok": False, "reason": str(reason)})
        return []

    found = []
    files_scanned = 0
    for path in sorted(clone_dir.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        suffix = path.suffix.lower()
        if suffix not in SCAN_EXTS and suffix not in PLAYLIST_EXTS:
            continue
        text = read_text(path)
        if not text:
            continue
        files_scanned += 1
        rel = str(path.relative_to(clone_dir)).replace("\\", "/")

        if suffix == ".py":
            python_hits = extract_urls_from_python(text, rel)
            found.extend(python_hits)
            ast_urls = {url for url, _a, _f in python_hits}
            for url, active, rel_path in extract_urls_from_text_generic(text, rel):
                if url in ast_urls or active:
                    continue
                found.append((url, active, rel_path))
        elif suffix in PLAYLIST_EXTS:
            found.extend(extract_sources_from_m3u_header(text, rel))
        else:
            found.extend(extract_urls_from_text_generic(text, rel))

    merged = {}
    for url, active, rel_path in found:
        entry = merged.setdefault(url, {"url": url, "active": False, "files": []})
        entry["active"] = entry["active"] or active
        if rel_path not in entry["files"]:
            entry["files"].append(rel_path)

    sources = list(merged.values())
    report.append(
        {
            "action": "clone",
            "repo": repo_url,
            "ok": True,
            "files_scanned": files_scanned,
            "sources_found": len(sources),
        }
    )
    log(f"  · Quét {files_scanned} file -> {len(sources)} URL nguồn duy nhất")
    return sources


# ══════════════════════════════════════════════════════════════════════════
# TẦNG 1B — KIỂM TRA & GỘP KÊNH TỪ NGUỒN
# ══════════════════════════════════════════════════════════════════════════

ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')
ATTR_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+\s*=\s*(?:\"[^\"]*\"|'[^']*')")
HLS_ATTR_RE = re.compile(r'([A-Za-z0-9-]+)\s*=\s*(?:"([^"]*)"|([^,]*))')
TAG_NOISE_RE = re.compile(
    r"\s*[\[\(]\s*(?:geo-?blocked|not\s*24/7|offline|backup\s*\d*|server\s*\d*|"
    r"sd|hd|fhd|full\s*hd|uhd|4k|2k|1080p?|720p?|480p?|360p?|"
    r"h\.?265|hevc|h\.?264|multi-?audio)\s*[\]\)]",
    re.IGNORECASE,
)


def clean_channel_name(name):
    text = ATTR_TOKEN_RE.sub(" ", name or "")
    text = TAG_NOISE_RE.sub(" ", text)
    text = re.sub(r"\(\s*\)|\[\s*\]", " ", text)
    text = re.sub(r"^[\s,.\-–—]+", "", text)
    text = re.sub(r"[\s,.\-–—]+$", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    low = text.lower()
    if low.startswith("tvg-") or "group-title=" in low:
        if "," in text:
            text = text.rsplit(",", 1)[1].strip()
    return text


def is_http_url(url):
    return (url or "").strip().lower().startswith(("http://", "https://"))


def parse_extinf(line):
    body = line.split(":", 1)[1] if ":" in line else line
    quote_char = ""
    split_at = -1
    for idx, char in enumerate(body):
        if quote_char:
            if char == quote_char:
                quote_char = ""
        elif char in "\"'":
            quote_char = char
        elif char == ",":
            split_at = idx
            break
    if split_at >= 0:
        head, name = body[:split_at], body[split_at + 1:].strip()
    else:
        head, name = body, ""

    attrs = {}
    for match in ATTR_RE.finditer(head):
        key = match.group(1).lower()
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[key] = value.strip()
    return {
        "name": clean_channel_name(name),
        "group": attrs.get("group-title", ""),
        "tvg_id": attrs.get("tvg-id", ""),
        "tvg_logo": attrs.get("tvg-logo", ""),
    }


def is_adult_content(*values):
    text = " ".join(str(value or "") for value in values)
    return bool(ADULT_CONTENT_RE.search(text))


def parse_playlist(text):
    channels = []
    pending = None
    for raw_line in text.splitlines():
        line = raw_line.strip().lstrip("\ufeff")
        if not line:
            continue
        if line.upper().startswith("#EXTINF:"):
            pending = parse_extinf(line)
            continue
        if line.startswith("#"):
            continue
        if pending is None:
            pending = {"name": "", "group": "", "tvg_id": "", "tvg_logo": ""}
        if not is_http_url(line.split("|", 1)[0]):
            continue
        if is_adult_content(pending.get("group"), pending.get("name"), line):
            pending = None
            continue
        if RADIO_ONLY_RE.search(f"{pending.get('group', '')} {pending.get('name', '')}"):
            pending = None
            continue
        # Loại bỏ ngay kênh đã ngừng phát sóng / giải thể (không cho vào bất kỳ nhóm hay Dự phòng nào)
        if is_dead_channel(pending.get("name", ""), pending.get("group", "")):
            pending = None
            continue
        channel = dict(pending)
        channel["url"] = line
        channels.append(channel)
        pending = None
    return channels


def probe_source(entry):
    url = entry["url"]
    stats = {
        "url": url,
        "origin": entry["origin"],
        "files": entry["files"],
        "http_code": 0,
        "ok": False,
        "total_raw": 0,
        "http_raw": 0,
        "https_raw": 0,
        "channels": [],
        "note": "",
    }
    fetch = curl_fetch(url, timeout=SOURCE_TIMEOUT)
    stats["http_code"] = fetch["code"]

    if not fetch["ok_net"]:
        stats["note"] = curl_error_reason(fetch) or "lỗi mạng"
        return stats
    if fetch["code"] >= 400 or fetch["code"] == 0:
        stats["note"] = f"HTTP {fetch['code']}"
        return stats
    if not fetch["body"].strip():
        stats["note"] = "body rỗng"
        return stats
    if not fetch["body"].lstrip("\ufeff").strip().startswith("#EXTM3U"):
        stats["note"] = "không phải #EXTM3U"
        return stats

    channels = parse_playlist(fetch["body"])
    stats["channels"] = channels
    stats["total_raw"] = len(channels)
    stats["http_raw"] = sum(1 for c in channels if c["url"].lower().startswith("http://"))
    stats["https_raw"] = sum(1 for c in channels if c["url"].lower().startswith("https://"))
    stats["ok"] = True
    return stats


def build_source_list(discovered, clone_ok):
    entries = []
    seen = set()

    def push(url, origin, files):
        clean = url.strip()
        if not clean or clean in seen or matches_any_source(clean, BLOCK_SOURCES):
            return
        seen.add(clean)
        entries.append({"url": clean, "origin": origin, "files": files})

    for item in discovered:
        push(item["url"], "active" if item["active"] else "commented", item["files"])

    discovered_count = len(entries)
    for url in EXTRA_SOURCES:
        push(url, "extra", ["EXTRA_SOURCES"])

    notes = []
    if discovered_count == 0 or not clone_ok:
        notes.append("Tự khám phá rỗng hoặc clone lỗi -> nạp FALLBACK_SOURCES")
        for url in FALLBACK_SOURCES:
            push(url, "fallback", ["FALLBACK_SOURCES"])
    else:
        notes.append(f"Tự khám phá {discovered_count} nguồn -> không cần FALLBACK_SOURCES")

    def sort_key(item):
        low = item["url"].lower()
        playlist_like = 0 if (low.endswith(".m3u") or low.endswith(".m3u8")) else 1
        origin_rank = {"active": 0, "extra": 1, "fallback": 2, "commented": 3}.get(
            item["origin"], 4
        )
        return (playlist_like, origin_rank, item["url"])

    entries.sort(key=sort_key)

    if len(entries) > MAX_SOURCES_TO_PROBE:
        notes.append(
            f"Có {len(entries)} nguồn, chỉ probe {MAX_SOURCES_TO_PROBE} nguồn ưu tiên nhất"
        )
        entries = entries[:MAX_SOURCES_TO_PROBE]

    return entries, notes


# ══════════════════════════════════════════════════════════════════════════
# TẦNG 2 — KIỂM TRA TƯƠNG THÍCH ANDROID 4.4.4
# ══════════════════════════════════════════════════════════════════════════

def has_dynamic_token(url):
    parsed = urlparse(url)
    if re.search(r"\d{10,13}", parsed.path):
        return True
    token_keys = {
        "token", "access_token", "exp", "expires", "expire", "validfrom", "validto",
        "sig", "signature", "auth", "authorization", "hms", "wstime", "key",
        "apikey", "api_key", "hmac", "md5", "st", "e",
    }
    for pair in parsed.query.split("&"):
        key = pair.split("=")[0].strip().lower()
        if key and key in token_keys:
            return True
        for separator in ("_", "-", "."):
            head = key.split(separator)[0]
            if head in token_keys and head != key:
                return True
    low = url.lower()
    for marker in ("token=", "wstime=", "hms=", "/token/", "expires=", "&sig=", "?sig="):
        if marker in low:
            return True
    return False


def parse_hls_attrs(text):
    attrs = {}
    for match in HLS_ATTR_RE.finditer(text):
        key = match.group(1).upper()
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[key] = value.strip()
    return attrs


def parse_master_variants(body):
    variants = []
    lines = body.splitlines()
    for idx, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF:"):
            continue
        attrs = parse_hls_attrs(line.split(":", 1)[1])
        uri = ""
        for next_line in lines[idx + 1:]:
            candidate = next_line.strip()
            if not candidate:
                continue
            if candidate.startswith("#"):
                break
            uri = candidate
            break
        if not uri:
            continue

        bandwidth = 0
        try:
            bandwidth = int(attrs.get("BANDWIDTH", "0") or 0)
        except ValueError:
            bandwidth = 0

        height = 0
        resolution = attrs.get("RESOLUTION", "")
        match = re.match(r"(\d+)x(\d+)", resolution)
        if match:
            height = int(match.group(2))

        variants.append(
            {
                "uri": uri,
                "bandwidth": bandwidth,
                "resolution": resolution,
                "height": height,
                "codecs": attrs.get("CODECS", "").lower(),
            }
        )
    return variants


def variant_looks_bad(variant):
    return any(bad in variant["codecs"] for bad in BAD_CODECS)


def variant_priority(variant):
    height = variant["height"]
    bandwidth = variant["bandwidth"]
    if height >= 1080:
        tier = 0 if (0 < bandwidth <= 6_000_000) else 1
    elif 720 <= height < 1080:
        tier = 2
    elif 480 <= height < 720:
        tier = 3
    else:
        tier = 4
    # Cùng tier thì ưu tiên bitrate cao hơn để nét hơn
    return (tier, -(bandwidth if bandwidth > 0 else 0))


AUDIO_ONLY_EXTS = (".aac", ".mp3", ".m4a", ".ac3")


def media_segments(body):
    return [
        line.strip()
        for line in body.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def segments_are_ts(segments):
    return bool(segments) and all(
        urlparse(seg).path.lower().endswith(".ts") for seg in segments
    )


def segments_are_audio_only(segments):
    return bool(segments) and all(
        urlparse(seg).path.lower().endswith(AUDIO_ONLY_EXTS) for seg in segments
    )


def hls_version(body):
    match = re.search(r"#EXT-X-VERSION:\s*(\d+)", body)
    return int(match.group(1)) if match else 0


def inspect_media_playlist(fetch):
    body = fetch["body"]
    for pattern, label in DRM_PATTERNS:
        if re.search(pattern, body, re.IGNORECASE):
            return False, label, {}

    segments = media_segments(body)
    if not segments:
        return False, "Không có phân đoạn thật", {}
    if segments_are_audio_only(segments):
        return False, "Chỉ có phân đoạn âm thanh", {}

    flags = {
        "ts": segments_are_ts(segments),
        "hls_version": hls_version(body),
        "segments": len(segments),
        "height": 0,
    }
    return True, "", flags


def is_vn_essential(name, group=""):
    text = strip_diacritics(f"{name} {group}").lower()
    return bool(VN_SOFT_PASS_RE.search(text))


def is_fatal_fetch(fetch):
    if fetch["code"] in (404, 410):
        return True
    if fetch["curl_code"] in CURL_DNS_ERRORS:
        return True
    return False


def split_pipe_options(url):
    if "|" not in url:
        return url, "", {}
    idx = url.find("|")
    base, suffix = url[:idx].strip(), url[idx:]
    opts = {}
    for chunk in suffix.split("|")[1:]:
        key, _sep, value = chunk.strip().partition("=")
        if key.strip():
            opts[key.strip().lower()] = value.strip()
    return base, suffix, opts


def check_channel(channel):
    url = channel["url"]
    result = {
        "ok": False,
        "all_ok": False,
        "final_url": url,
        "reason": "",
        "score": 0,
        "flags": {},
        "network_failed": False,
        "soft_pass": False,
        "soft_reason": "",
        "verified_live": False,
        "relaxed_live": False,
        "_response_ms": 0,
    }

    pinned = channel.get("pinned", False)
    base_url, pipe_suffix, pipe_opts = split_pipe_options(url)
    soft_pass = pinned or is_vn_essential(channel.get("name", ""), channel.get("group", ""))
    is_vtv = bool(VTV_CHANNEL_RE.search(strip_diacritics(channel.get("name", ""))))
    is_essential_top = bool(re.search(
        r"\b(?:qpvn|quoc\s*phong|qp-?vn|antv|an\s*ninh|cong\s*an|vietnam\s*today|vn\s*today|vntoday|vietnamtoday)\b",
        strip_diacritics(channel.get("name", "")).lower(),
    ))
    is_relaxed_target = is_vtv or is_essential_top

    request_headers = {
        "user_agent": pipe_opts.get("user-agent") or None,
        "referer": pipe_opts.get("referer") or None,
    }

    def do_fetch(target):
        started = time.monotonic()
        fetched = curl_fetch(
            target,
            timeout=VTV_CHANNEL_TIMEOUT if is_relaxed_target else CHANNEL_TIMEOUT,
            user_agent=request_headers["user_agent"],
            referer=request_headers["referer"],
        )
        fetched["response_ms"] = int((time.monotonic() - started) * 1000)
        return fetched

    def soft_keep(reason):
        result["ok"] = True
        result["all_ok"] = True
        result["soft_pass"] = True
        result["soft_reason"] = reason
        result["final_url"] = url
        result["flags"] = {}
        result["score"] = score_channel(base_url, {}, pinned)
        result["_response_ms"] = 0
        return result

    def die(reason, network=False, allow_in_all=False):
        result["reason"] = reason
        result["network_failed"] = network
        if allow_in_all or reason in ANDROID44_ONLY_REJECT_REASONS:
            result["all_ok"] = True
            result["final_url"] = url
            result["score"] = score_channel(base_url, {}, pinned)
        return result

    if not pinned and matches_any_domain(base_url, BLOCK_DOMAINS):
        return die("Blocklist domain")

    fetch = do_fetch(base_url)
    ok_net = fetch["ok_net"]
    code = fetch["code"]
    body = fetch["body"]
    body_empty = not body.strip()
    http_error = ok_net and code >= 400

    if not ok_net or http_error or code == 0 or body_empty:
        if is_fatal_fetch(fetch):
            if code in (404, 410):
                return die(f"HTTP {code}", network=True)
            return die(curl_error_reason(fetch) or "Lỗi DNS", network=True)
        reason = (
            f"HTTP {code}" if http_error
            else "Body rỗng sau giải nén" if (body_empty and ok_net and code not in (0,))
            else curl_error_reason(fetch) or "Lỗi mạng"
        )
        if soft_pass:
            return soft_keep(reason)
        return die(reason, network=True, allow_in_all=(reason in ANDROID44_ONLY_REJECT_REASONS))

    if not body.lstrip("\ufeff").strip().startswith("#EXTM3U"):
        return die("Không phải playlist #EXTM3U")

    effective = fetch["effective_url"]
    if not pinned and matches_any_domain(effective, BLOCK_DOMAINS):
        return die("Blocklist domain (sau redirect)")

    is_master = "#EXT-X-STREAM-INF:" in body.upper()

    if not is_master:
        ok, reason, flags = inspect_media_playlist(fetch)
        if not ok:
            if is_relaxed_target and fetch.get("ok_net") and fetch.get("code") == 200 and fetch.get("body", "").strip():
                result["ok"] = True
                result["all_ok"] = True
                result["verified_live"] = True
                result["relaxed_live"] = True
                result["flags"] = flags or {"height": 0}
                result["_response_ms"] = fetch.get("response_ms", 0)
                result["final_url"] = base_url + pipe_suffix
                result["score"] = score_channel(base_url, result["flags"], pinned)
                return result
            return die(reason, allow_in_all=(reason in ANDROID44_ONLY_REJECT_REASONS))
        result["ok"] = True
        result["all_ok"] = True
        result["flags"] = flags
        result["verified_live"] = True
        result["_response_ms"] = fetch.get("response_ms", 0)
        target_base = base_url if has_dynamic_token(effective) else effective
        result["final_url"] = target_base + pipe_suffix
        result["score"] = score_channel(target_base, flags, pinned)
        return result

    variants = parse_master_variants(body)
    usable = [v for v in variants if not variant_looks_bad(v)]
    if not usable:
        reason = "Codec không hỗ trợ" if variants else "Master playlist rỗng"
        return die(reason, allow_in_all=(reason == "Codec không hỗ trợ"))

    usable.sort(key=variant_priority)
    candidates = usable[:MAX_VARIANTS_PROBE]

    fallback_non_ts = None
    soft_reason = ""
    last_reason = "Variant không phát được"
    for variant in candidates:
        variant_url = urljoin(effective, variant["uri"])
        child = do_fetch(variant_url)
        c_ok = child["ok_net"]
        c_code = child["code"]
        c_empty = not child["body"].strip()

        if not c_ok or c_code >= 400 or c_code == 0 or c_empty:
            if is_fatal_fetch(child):
                last_reason = (
                    f"HTTP {c_code} (variant)" if c_code
                    else curl_error_reason(child) or "Lỗi DNS variant"
                )
                continue
            if soft_pass:
                soft_reason = (
                    f"HTTP {c_code} (variant)" if (c_ok and c_code >= 400)
                    else curl_error_reason(child) or "Lỗi mạng variant"
                )
                continue
            result["network_failed"] = True
            last_reason = (
                f"HTTP {c_code} (variant)" if (c_ok and c_code >= 400)
                else curl_error_reason(child) or "Lỗi mạng variant"
            )
            continue

        if not child["body"].lstrip("\ufeff").strip().startswith("#EXTM3U"):
            last_reason = "Variant không phải #EXTM3U"
            continue

        ok, reason, flags = inspect_media_playlist(child)
        if not ok:
            last_reason = reason
            continue

        child_effective = child["effective_url"]
        if not pinned and matches_any_domain(child_effective, BLOCK_DOMAINS):
            last_reason = "Blocklist domain (variant)"
            continue

        target_base = base_url
        flags["height"] = variant["height"]
        candidate = {
            "ok": True,
            "all_ok": True,
            "final_url": target_base + pipe_suffix,
            "flags": flags,
            "score": score_channel(target_base, flags, pinned),
            "verified_live": True,
            "relaxed_live": False,
            "_response_ms": child.get("response_ms", fetch.get("response_ms", 0)),
        }

        if flags.get("ts"):
            result.update(candidate)
            return result
        if fallback_non_ts is None:
            fallback_non_ts = candidate

    if fallback_non_ts is not None:
        result.update(fallback_non_ts)
        return result
    if soft_reason and soft_pass:
        return soft_keep(soft_reason)
    return die(last_reason, allow_in_all=(last_reason in ANDROID44_ONLY_REJECT_REASONS))


def score_channel(url, flags, pinned):
    score = 0
    if pinned:
        score += 30
    if url.lower().startswith("http://"):
        score += 40
    else:
        score += 15
    if flags.get("ts"):
        score += 20
    if flags.get("hls_version") in (3, 4):
        score += 10
    height = flags.get("height", 0)
    if height:
        if 480 <= height <= 720:
            score += 12
        elif height < 480:
            score += 10
    return score


# ══════════════════════════════════════════════════════════════════════════
# LÀM SẠCH, KHỬ TRÙNG, SẮP XẾP
# ══════════════════════════════════════════════════════════════════════════

NAME_SUFFIX_RE = re.compile(
    r"\s*[\[\(\-–—|]?\s*(?:fhd|fullhd|full\s*hd|uhd|4k|2k|1080p?|720p?|hd|sd|h265|hevc)\s*[\]\)]?\s*$",
    re.IGNORECASE,
)


def clean_field(value, max_len=160):
    text = (value or "").replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.replace('"', "'")
    return text[:max_len]


def normalize_name(name):
    base = clean_channel_name(clean_field(name))
    base = re.sub(r"\s*\((?:backup\s*\d+|server\s*\d+|\d+)\)$", "", base, flags=re.IGNORECASE)
    previous = None
    while previous != base:
        previous = base
        base = NAME_SUFFIX_RE.sub("", base).strip()
    base = re.sub(r"\s+", " ", base)
    return base or "Kênh không tên"


def normalize_channel_key_compatible(name):
    cleaned = TAG_NOISE_RE.sub(" ", normalize_name(name))
    normalized = strip_diacritics(cleaned).lower()
    normalized = re.sub(r"\b(?:hd|fhd|full hd|sd|\d{3,4}p|geo blocked|not 24 7|offline)\b", " ", normalized)
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def same_channel_identity(left_name, right_name):
    return normalize_channel_key_compatible(left_name) == normalize_channel_key_compatible(right_name)


def is_local_vietnamese_channel(name, group="", tvg_id="", url=""):
    text = strip_diacritics(f"{name} {group} {tvg_id} {url}").lower()
    if LOCAL_STATION_RE.search(text):
        return True
    if LOCAL_PROVINCE_RE.search(text) and re.search(
        r"\b(?:dai|truyen hinh|phat thanh|ptth|television|tv|radio|h[12])\b", text
    ):
        return True
    if re.search(r"\b(?:h1|h2)\b", text) and re.search(r"\b(?:ha noi|hanoi|hanoitv)\b", text):
        return True
    return False


def is_vietnamese_channel(channel):
    if VN_NAME_RE.search(channel.get("name", "")):
        return True
    if re.search(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", channel.get("name", ""), re.IGNORECASE):
        return True
    return is_local_vietnamese_channel(channel.get("name", ""), channel.get("group", ""), channel.get("tvg_id", ""))


def vtv_subrank(name):
    """Ép thứ tự VTV chuẩn: VTV1 -> VTV9 -> VTV Cần Thơ."""
    low = strip_diacritics(name or "").lower()
    m = re.search(r"\bvtv\s*([1-9])\b", low)
    if m:
        num = int(m.group(1))
        if num == 5:
            if "tay nam bo" in low:
                return (5, 1)
            if "tay nguyen" in low:
                return (5, 2)
            return (5, 0)
        return (num, 0)
    if "vtv" in low and "can tho" in low:
        return (10, 0)
    return (99, 0)


def essential_subrank(channel):
    text = strip_diacritics(" ".join(str(channel.get(k, "")) for k in ("name", "group", "tvg_id"))).lower()
    for pattern, rank in ESSENTIAL_ORDER_RE:
        if pattern.search(text):
            return rank
    return 6


def local_region_subrank(channel):
    """Sắp xếp nhóm Địa phương: Ninh Bình & lân cận -> Miền Bắc -> Miền Trung/Tây Nguyên -> Miền Nam."""
    text = strip_diacritics(" ".join(str(channel.get(k, "")) for k in ("name", "group", "tvg_id"))).lower()
    for idx, prov in enumerate(LOCAL_PRIORITY_PROVINCES):
        if re.search(rf"\b{re.escape(prov)}\b", text):
            return (0, idx)
    if re.search(r"\bnbtv\b", text):
        return (0, 0)
    for prov in NORTH_PROVINCES:
        if re.search(rf"\b{re.escape(prov)}\b", text):
            return (1, 0)
    for prov in CENTRAL_PROVINCES:
        if re.search(rf"\b{re.escape(prov)}\b", text):
            return (2, 0)
    for prov in SOUTH_PROVINCES:
        if re.search(rf"\b{re.escape(prov)}\b", text):
            return (3, 0)
    return (4, 0)


def classify_group(name, group="", tvg_id="", url=""):
    text = strip_diacritics(f"{group} {name} {tvg_id} {url}").lower()

    # 1. Nhóm VTV
    if re.search(r"\bvtv\s*(?:[1-9](?:\s*(?:tay nam bo|tay nguyen))?|can tho)\b", text):
        return "VTV"

    # 2. Nhóm Kênh Thiết yếu (ưu tiên trước Địa phương / Kênh khác / Kênh Dự phòng)
    #    Ghim cứng: QPVN -> ANTV -> Vietnam Today
    pinned_essential = re.search(
        r"\b(?:qpvn|quoc\s*phong|qp-?vn|antv|an\s*ninh|cong\s*an|vietnam\s*today|vn\s*today|vntoday|vietnamtoday)\b",
        text,
    )
    if pinned_essential:
        return "Kênh Thiết yếu"

    # 3. Tách riêng Vietoday -> Quốc tế (tránh nhầm với Vietnam Today)
    if re.search(r"\bvietoday\b", text):
        return "Quốc tế"

    # 4. Tách riêng HTVC -> Giải trí
    if re.search(r"\bhtvc\b", text):
        return "Giải trí"

    # 5. Hà Nội, HTV, SCTV, THVL -> Kênh Thiết yếu (vẫn qua bộ lọc & check link sống)
    hanoi_htv = re.search(r"\b(?:hanoitv|hanoi\s*[12]|htv\s*\d*)\b", text) or (
        re.search(r"\bh[12]\b", text) and re.search(r"\bha\s*noi\b", text)
    )
    sctv = re.search(r"\bsctv\s*\d*\b", text)
    thvl_station = re.search(r"\bthvl\s*[1-4]\b", text)
    if hanoi_htv or sctv or thvl_station:
        return "Kênh Thiết yếu"

    # 6. Địa phương
    local_station = bool(LOCAL_STATION_RE.search(text))
    province = bool(LOCAL_PROVINCE_RE.search(text))
    if re.search(r"\b(?:dia phuong|dia dai|dai dia phuong)\b", text) or local_station or province:
        return "Địa phương"

    # 7. Các nhóm chuyên đề còn lại (Giải trí, Thể thao, Thiếu nhi, Khám phá, Âm nhạc, Quốc tế)
    for canonical, pattern in GROUP_CATEGORIES[3:]:
        if re.search(pattern, text):
            return canonical
    return GROUP_FALLBACK


def channel_resolution(channel):
    flags = channel.get("_flags") or {}
    height = int(flags.get("height") or 0)
    text = strip_diacritics(f"{channel.get('name', '')} {channel.get('url', '')}").lower()
    if height >= 1080 or re.search(r"\b(?:fhd|full\s*hd|1080p)\b", text):
        return 3
    if height >= 720 or re.search(r"\b(?:hd|720p)\b", text):
        return 2
    if height > 0 or re.search(r"\b(?:sd|480p|360p)\b", text):
        return 1
    return 0


def channel_quality_key(channel):
    resolution = channel_resolution(channel)
    response_ms = channel.get("_response_ms")
    speed = -(response_ms if isinstance(response_ms, (int, float)) else 10**9)
    bitrate = int((channel.get("_flags") or {}).get("bandwidth") or 0)
    _base, _suffix, options = split_pipe_options(channel.get("url", ""))
    return (
        0 if channel.get("_soft_pass") else 1,
        1 if channel.get("url", "").lower().startswith("http://") else 0,
        resolution,
        speed,
        -len(options),
        bitrate,
        channel.get("score", 0),
    )


def split_primary_and_backups(channels):
    """Chia luồng chính và giữ toàn bộ luồng dự phòng còn sống khác URL."""
    groups = []
    for channel in channels:
        name = channel.get("name", "")
        matched = None
        for bucket in groups:
            if same_channel_identity(name, bucket["identity_name"]):
                matched = bucket
                break
        if matched is None:
            matched = {"identity_name": name, "items": []}
            groups.append(matched)
        matched["items"].append(channel)

    primary = []
    backups = []
    for bucket in groups:
        items = sorted(bucket["items"], key=channel_quality_key, reverse=True)
        unique_alive = []
        seen_urls = set()
        for item in items:
            if not (item.get("verified_live") or item.get("_soft_pass") or item.get("relaxed_live") or item.get("_modern_only")):
                continue
            url = item.get("url", "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            unique_alive.append(item)
        if not unique_alive:
            continue

        primary.append(unique_alive[0])
        for backup_index, original in enumerate(unique_alive[1:], start=1):
            item = dict(original)
            item["group"] = GROUP_BACKUP
            item["_sort_group"] = original.get("group", GROUP_FALLBACK)
            item["_identity_name"] = bucket["identity_name"]
            item["name"] = f"{clean_field(original['name'])} ({backup_index})"
            backups.append(item)
    return primary, backups


def natural_key(text):
    parts = re.split(r"(\d+)", (text or "").lower())
    return tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in parts
        if part != ""
    )


def sort_channels(channels):
    """Sắp xếp nhóm theo GROUP_RANKS; Kênh Dự phòng luôn đứng cuối cùng."""
    def sort_key(channel):
        norm = normalize_name(channel["name"])
        channel_name = channel.get("name", "")
        actual_group = channel.get("group", "")
        origin_group = channel.get("_sort_group", actual_group)
        is_backup = (actual_group == GROUP_BACKUP)
        vietnamese_rank = 0 if is_vietnamese_channel(channel) else 1
        group_rank = GROUP_RANKS[GROUP_BACKUP] if is_backup else GROUP_RANKS.get(actual_group, GROUP_RANKS[GROUP_FALLBACK])
        origin_group_rank = GROUP_RANKS.get(origin_group, GROUP_RANKS[GROUP_FALLBACK])
        vtv_rank = vtv_subrank(channel_name) if origin_group == "VTV" else (0, 0)
        essential_rank = essential_subrank(channel) if origin_group == "Kênh Thiết yếu" else 0
        local_rank = local_region_subrank(channel) if origin_group == "Địa phương" else (0, 0)
        return (
            group_rank,
            origin_group_rank,
            vtv_rank,
            essential_rank,
            local_rank,
            vietnamese_rank,
            natural_key(norm),
            natural_key(channel_name),
            -channel.get("score", 0),
        )

    return sorted(channels, key=sort_key)


def dedupe_by_url(channels):
    best = {}
    for channel in channels:
        key = channel["url"].strip()
        current = best.get(key)
        if current is None or channel["score"] > current["score"]:
            best[key] = channel
    return list(best.values())


# ══════════════════════════════════════════════════════════════════════════
# GHI FILE
# ══════════════════════════════════════════════════════════════════════════

def render_m3u(channels):
    lines = ["#EXTM3U"]
    for channel in channels:
        name = clean_field(clean_channel_name(channel["name"]))
        if name.lower().startswith("tvg-") or "group-title=" in name.lower():
            name = clean_channel_name(name)
        name = re.sub(r"\s*(?:\(\s*\)|\[\s*\])\s*", " ", name).strip()
        group = clean_field(channel.get("group", ""))
        tvg_id = clean_field(channel.get("tvg_id", ""), 80)
        tvg_logo = clean_field(channel.get("tvg_logo", ""), 300).replace('"', "").replace("'", "")

        attrs = []
        if tvg_id:
            attrs.append(f'tvg-id="{tvg_id}"')
        if tvg_logo:
            attrs.append(f'tvg-logo="{tvg_logo}"')
        if group:
            attrs.append(f'group-title="{group}"')

        head = "#EXTINF:-1" + (" " + " ".join(attrs) if attrs else "")
        lines.append(f"{head},{name}")
        lines.append(channel["url"].strip())
    return "\n".join(lines) + "\n"


def write_playlist(path, content):
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


# ══════════════════════════════════════════════════════════════════════════
# BÁO CÁO
# ══════════════════════════════════════════════════════════════════════════

def short_url(url, limit=52):
    if len(url) <= limit:
        return url
    head_len = max(limit // 3, 12)
    tail_len = limit - head_len - 1
    return url[:head_len] + "…" + url[-tail_len:]


def render_table1(source_rows):
    headers = ["URL nguồn", "Phát hiện", "File nguồn", "HTTP", "Thô", "H/T", "Đạt", "Loại"]
    widths = [52, 10, 22, 5, 6, 8, 5, 5]
    sep = "-+-".join("-" * w for w in widths)
    out = [sep, " | ".join(h.ljust(w) for h, w in zip(headers, widths)), sep]
    for row in source_rows:
        values = [
            short_url(row["url"]),
            row["origin"],
            (row["files"][0] if row["files"] else "")[:22],
            str(row["http_code"]),
            str(row["total_raw"]),
            f"{row['http_raw']}/{row['https_raw']}",
            str(row["passed"]),
            str(row["rejected"]),
        ]
        out.append(" | ".join(v.ljust(w) for v, w in zip(values, widths)))
    out.append(sep)
    return "\n".join(out)


def render_table2(reasons):
    out = ["-" * 58, f"{'Lý do'.ljust(40)} {'Số kênh'.rjust(10)}", "-" * 58]
    for reason, count in reasons.most_common():
        out.append(f"{reason.ljust(40)} {str(count).rjust(10)}")
    out.append("-" * 58)
    return "\n".join(out)


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for row in rows:
        out.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(out)


def write_step_summary(tables):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(tables)
    except OSError as exc:
        log(f"  ! Không ghi được GITHUB_STEP_SUMMARY: {exc}")


def per_source_rejected(stats, passed_count):
    total = stats["total_raw"]
    return 0 if total == 0 else max(total - passed_count, 0)


# ══════════════════════════════════════════════════════════════════════════
# CHƯƠNG TRÌNH CHÍNH
# ══════════════════════════════════════════════════════════════════════════

def main():
    setup_stdout()
    log("=" * 72)
    log(" myly-iptv — đồng bộ nguồn & lọc kênh cho Android 4.4.4 / thiết bị mới")
    log(f" curl: {CURL} | luồng kiểm tra kênh: {MAX_WORKERS}")
    log("=" * 72)

    log("\n[TẦNG 1] Khám phá nguồn đầu vào từ upstream")
    clone_report = []
    discovered = []
    with tempfile.TemporaryDirectory(prefix="myly_upstream_") as workdir:
        for repo in UPSTREAM_REPOS:
            discovered.extend(discover_from_repo(repo, workdir, clone_report))

    clone_ok = any(item.get("ok") for item in clone_report)
    entries, notes = build_source_list(discovered, clone_ok)
    for note in notes:
        log(f"  · {note}")
    log(f"  · Sẽ kiểm tra {len(entries)} nguồn đầu vào")

    log(f"\n[TẦNG 1] Tải và kiểm tra {len(entries)} nguồn ...")
    source_stats = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(probe_source, entry): entry for entry in entries}
        for future in as_completed(futures):
            stats = future.result()
            source_stats.append(stats)
            flag = "OK " if stats["ok"] else "-- "
            log(
                f"  {flag}HTTP {str(stats['http_code']).ljust(3)} "
                f"{str(stats['total_raw']).rjust(4)} kênh | {short_url(stats['url'], 60)}"
                + (f"  [{stats['note']}]" if stats["note"] else "")
            )

    log("\n[TẦNG 1] Gộp kênh từ các nguồn sống, khử trùng theo URL kênh ...")
    channel_sources = defaultdict(set)
    unique_channels = {}
    for stats in source_stats:
        if not stats["ok"]:
            continue
        for channel in stats["channels"]:
            url = channel["url"]
            channel_sources[url].add(stats["url"])
            if url not in unique_channels:
                item = dict(channel)
                item["_sources"] = channel_sources[url]
                item["_pinned"] = False
                unique_channels[url] = item
            else:
                unique_channels[url]["_sources"] = channel_sources[url]

    for pinned in PINNED_CHANNELS:
        url = pinned["url"]
        channel_sources.setdefault(url, set()).add("PINNED_CHANNELS")
        if url not in unique_channels:
            unique_channels[url] = {
                "name": pinned["name"],
                "group": pinned["group"],
                "tvg_id": pinned["tvg_id"],
                "tvg_logo": pinned["tvg_logo"],
                "url": url,
                "_sources": channel_sources[url],
                "_pinned": True,
            }
        else:
            unique_channels[url]["_pinned"] = True
            unique_channels[url]["group"] = unique_channels[url]["group"] or pinned["group"]

    candidates = list(unique_channels.values())
    log(f"  · {len(candidates)} kênh duy nhất cần kiểm tra (đã gộp {len(PINNED_CHANNELS)} kênh ghim)")

    log(f"\n[TẦNG 2] Kiểm tra tương thích Android 4.4.4 ({MAX_WORKERS} luồng) ...")
    passed = []
    modern_only = []
    reasons = Counter()
    per_source_pass = Counter()
    per_source_fail = Counter()
    soft_passed = []

    def record(channel, ok, reason):
        sources = channel.get("_sources") or set()
        if ok:
            for src in sources:
                per_source_pass[src] += 1
        else:
            reasons[reason] += 1
            for src in sources:
                per_source_fail[src] += 1

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {pool.submit(check_channel, {
            "url": ch["url"],
            "name": ch["name"],
            "group": ch.get("group", ""),
            "pinned": ch["_pinned"],
        }): ch for ch in candidates}

        done = 0
        total = len(futures)
        for future in as_completed(futures):
            channel = futures[future]
            outcome = future.result()
            done += 1
            if done % 100 == 0:
                log(f"  · {done}/{total} kênh đã kiểm tra ...")

            if outcome["ok"]:
                channel["url"] = outcome["final_url"]
                channel["score"] = outcome["score"]
                channel["_flags"] = outcome["flags"]
                channel["verified_live"] = outcome.get("verified_live", False)
                channel["relaxed_live"] = outcome.get("relaxed_live", False)
                channel["_response_ms"] = outcome.get("_response_ms", 0)
                if outcome.get("soft_pass"):
                    channel["_soft_pass"] = outcome.get("soft_reason", "")
                    soft_passed.append((channel["name"], outcome.get("soft_reason", "")))
                passed.append(channel)
                record(channel, True, "")
                continue

            if outcome.get("all_ok"):
                channel["url"] = outcome["final_url"]
                channel["score"] = outcome["score"]
                channel["_flags"] = outcome["flags"]
                channel["_modern_only"] = True
                channel["_modern_reason"] = outcome["reason"]
                modern_only.append(channel)

            record(channel, False, outcome["reason"])

    if soft_passed:
        log(f"  ! {len(soft_passed)} kênh VN thiết yếu được giữ lại nhờ soft-pass:")
        for name, reason in soft_passed:
            log(f"      - {name}: {reason}")

    log(f"  · {len(passed)} kênh đạt chuẩn Android 4.4.4 / {len(candidates)} kênh thử")
    log(f"  · {len(modern_only)} kênh chỉ giữ trong {OUTPUT_ALL} (TLS 1.3 / fMP4 / codec mới)")

    for channel in passed + modern_only:
        if is_adult_content(channel.get("group"), channel.get("name"), channel.get("url")):
            channel["_adult_filtered"] = True
            continue
        channel["group"] = classify_group(
            channel["name"], channel.get("group", ""), channel.get("tvg_id", ""), channel.get("url", "")
        )

    passed = [c for c in passed if not c.get("_adult_filtered")]
    modern_only = [c for c in modern_only if not c.get("_adult_filtered")]

    deduped = dedupe_by_url(passed)
    deduped_all = dedupe_by_url(passed + modern_only)
    primary_all, backups_all = split_primary_and_backups(deduped_all)
    all_channels = sort_channels(primary_all + backups_all)

    android_primary_keys = set()
    android_candidates = []
    seen_android_urls = set()

    # Sắp xếp theo chất lượng trước khi chọn luồng chính / dự phòng cho Android 4.4.4
    for c in sorted(deduped, key=channel_quality_key, reverse=True):
        url = c.get("url", "").strip()
        if not url or url in seen_android_urls:
            continue

        is_live = c.get("verified_live") or c.get("relaxed_live")
        is_vtv_soft = c.get("_soft_pass") and (
            c.get("group") == "VTV"
            or (c.get("group") == "Kênh Thiết yếu" and essential_subrank(c) <= 2)
        )

        if is_live or is_vtv_soft:
            seen_android_urls.add(url)
            base_name = clean_field(re.sub(r"\s*\(\d+\)$", "", c.get("name", "")))
            key = normalize_channel_key_compatible(base_name)
            if key not in android_primary_keys:
                android_primary_keys.add(key)
                item = dict(c)
                item["name"] = base_name
                android_candidates.append(item)
            else:
                # Khác URL nhưng cùng tên -> đưa vào Kênh Dự phòng (giữ lại 100%)
                item = dict(c)
                item["_sort_group"] = c.get("group", GROUP_FALLBACK)
                item["group"] = GROUP_BACKUP
                item["name"] = base_name
                android_candidates.append(item)
        elif c.get("_soft_pass"):
            # Chỉ giữ thêm soft-pass của các kênh VN thiết yếu chưa có ở nhóm chính
            seen_android_urls.add(url)
            item = dict(c)
            item["_sort_group"] = c.get("group", GROUP_FALLBACK)
            item["group"] = GROUP_BACKUP
            item["name"] = clean_field(re.sub(r"\s*\(\d+\)$", "", c.get("name", "")))
            android_candidates.append(item)

    # Đánh số (1), (2)... CHỈ cho những kênh trong Kênh Dự phòng đã có mặt ở nhóm chính
    backup_counters = Counter()
    for c in android_candidates:
        if c.get("group") != GROUP_BACKUP:
            continue
        base_name = clean_field(re.sub(r"\s*\(\d+\)$", "", c.get("name", "")))
        key = normalize_channel_key_compatible(base_name)
        if key in android_primary_keys:
            backup_counters[key] += 1
            c["name"] = f"{base_name} ({backup_counters[key]})"
        else:
            c["name"] = base_name

    android_channels = sort_channels(android_candidates)
    http_only = [
        c for c in android_channels
        if c["url"].lower().startswith("http://")
    ]

    source_rows = []
    for stats in sorted(source_stats, key=lambda s: -per_source_pass.get(s["url"], 0)):
        source_rows.append(
            {
                "url": stats["url"],
                "origin": stats["origin"],
                "files": stats["files"],
                "http_code": stats["http_code"],
                "total_raw": stats["total_raw"],
                "http_raw": stats["http_raw"],
                "https_raw": stats["https_raw"],
                "passed": per_source_pass.get(stats["url"], 0),
                "rejected": per_source_rejected(stats, per_source_pass.get(stats["url"], 0)),
            }
        )

    http_main = sum(1 for c in android_channels if c["url"].lower().startswith("http://"))
    https_main = len(android_channels) - http_main

    log("\nBẢNG 1 — PHÂN TÍCH TỪNG NGUỒN ĐẦU VÀO")
    log(render_table1(source_rows))

    log("\nBẢNG 2 — LÝ DO BỊ LOẠI Ở TẦNG KÊNH (Android 4.4.4)")
    log(render_table2(reasons))

    log("\nKẾT QUẢ")
    log(f"  {OUTPUT_ALL}       : {len(all_channels)} kênh (gồm cả +{len(modern_only)} kênh TLS 1.3 / fMP4 / codec mới)")
    log(f"  {OUTPUT_MAIN} : {len(android_channels)} kênh (HTTP {http_main} / HTTPS {https_main})")
    log(f"  {OUTPUT_HTTP} : {len(http_only)} kênh")

    log("\n[GHI FILE]")
    if not android_channels:
        log("  ! Không có kênh HTTP 200 hợp lệ -> KHÔNG ghi đè playlist .m3u cũ.")
    else:
        write_playlist(OUTPUT_ALL, render_m3u(all_channels))
        write_playlist(OUTPUT_MAIN, render_m3u(android_channels))
        write_playlist(OUTPUT_HTTP, render_m3u(http_only))
        log(f"  ✓ {OUTPUT_ALL} ({len(all_channels)} kênh)")
        log(f"  ✓ {OUTPUT_MAIN} ({len(android_channels)} kênh)")
        log(f"  ✓ {OUTPUT_HTTP} ({len(http_only)} kênh)")

    live_sources = [s["url"] for s in source_stats if s["ok"]]
    if live_sources:
        log("\nGỢI Ý FALLBACK_SOURCES:")
        log("FALLBACK_SOURCES = [")
        for url in live_sources[:20]:
            log(f'    "{url}",')
        log("]")

    summary_parts = ["\n## Bảng 1 — Phân tích nguồn đầu vào\n"]
    summary_parts.append(
        md_table(
            ["URL nguồn", "Phát hiện", "File nguồn", "HTTP", "Kênh thô", "HTTP/HTTPS", "Đạt", "Loại"],
            [
                [
                    f"`{short_url(row['url'], 60)}`",
                    row["origin"],
                    (row["files"][0] if row["files"] else "")[:40],
                    row["http_code"],
                    row["total_raw"],
                    f"{row['http_raw']}/{row['https_raw']}",
                    row["passed"],
                    row["rejected"],
                ]
                for row in source_rows
            ],
        )
    )
    summary_parts.append("\n## Bảng 2 — Lý do bị loại (Android 4.4.4)\n")
    summary_parts.append(
        md_table(["Lý do", "Số kênh"], [[r, c] for r, c in reasons.most_common()])
        or "| Lý do | Số kênh |\n|---|---|"
    )
    summary_parts.append("\n## Kết quả\n")
    summary_parts.append(
        f"- `{OUTPUT_ALL}`: **{len(all_channels)}** kênh "
        f"(gồm cả +{len(modern_only)} kênh TLS 1.3 / fMP4 / codec mới)"
    )
    summary_parts.append(f"- `{OUTPUT_MAIN}`: **{len(android_channels)}** kênh (HTTP {http_main} / HTTPS {https_main})")
    summary_parts.append(f"- `{OUTPUT_HTTP}`: **{len(http_only)}** kênh")
    write_step_summary("\n".join(summary_parts) + "\n")

    log("\n✅ Hoàn tất.")
    return 0


if __name__ == "__main__":
    sys.exit(main())