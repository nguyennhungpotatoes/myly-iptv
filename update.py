#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
myly-iptv — Tự động đồng bộ nguồn từ khanh71/All-In-One-IPTV và lọc tối ưu
cho tivi Asanzo 32E800 (Android 4.4.4 / API 19) + app thisisfaizi/tv-channels 1.7.0.

Luồng chạy:
  Tầng 1: git clone --depth 1 upstream -> quét tĩnh (.py/.yml/.json/.txt/.sh/.m3u)
          -> trích URL nguồn (cả nguồn đang bật lẫn bị comment)
          -> curl kiểm tra từng nguồn -> gộp & khử trùng kênh
  Tầng 2: kiểm tra từng kênh có thật sự phát được trên Android 4.4.4
          (HLS, TLS 1.2, không DRM/fMP4/codec lạ, quét sâu 2 lớp) -> chấm điểm
  Xuất:   android44.m3u + http-only.m3u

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

# Repo nguồn: mỗi lần chạy sẽ clone --depth 1 và tự phân tích.
UPSTREAM_REPOS = [
    "https://github.com/khanh71/All-In-One-IPTV.git",
]

# FALLBACK_SOURCES: chỉ dùng khi bước tự khám phá rỗng hoặc clone lỗi.
# Chạy `python update.py` một lần, cuối log in ra khối FALLBACK_SOURCES
# gợi ý (các nguồn thật sự trả #EXTM3U hợp lệ) — dán vào đây là xong.
FALLBACK_SOURCES = [
    # "https://raw.githubusercontent.com/.../nguon-that-su-song.m3u",
]

# EXTRA_SOURCES: nguồn riêng của bạn, luôn được thêm vào (kể cả khi
# tự khám phá thành công). Mặc định để playlist đầu ra của khanh71
# làm lưới an toàn cuối cùng.
EXTRA_SOURCES = [
    "https://raw.githubusercontent.com/khanh71/All-In-One-IPTV/main/http-iptv.m3u",
    "https://raw.githubusercontent.com/hoiquanclick/hoiquan/refs/heads/main/vip.m3u",
    "https://raw.githubusercontent.com/vuminhthanh12/vuminhthanh12/refs/heads/main/vmttv",
    "https://raw.githubusercontent.com/Hannstcott/SunshineTr/refs/heads/main/sunshinetv.m3u",
    "https://gist.githubusercontent.com/vietlubu/692041ad78298d5492e8e8da888135d3/raw/3ecad1956e57080acbc97a0262bb3db9cdfd3c2d/IPTV-FPT.m3u",
]

# BLOCK_SOURCES: URL hoặc tên miền nguồn cần bỏ qua ngay ở tầng nguồn.
BLOCK_SOURCES = [
    # "ten-mien-nguon-xau.example",
]

# PINNED_CHANNELS: ghim thủ công, cộng +30 điểm và được miễn blocklist.
# Các kênh này còn được "bảo vệ": nếu lần kiểm tra từ IP nước ngoài của
# GitHub Actions thất bại (timeout/SSL/HTTP lỗi) thì vẫn được giữ lại,
# vì chúng vẫn phát tốt từ Việt Nam.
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

# BLOCK_DOMAINS: tên miền nguồn kênh bị loại ở tầng kênh.
BLOCK_DOMAINS = [
    "freem3u.xyz",   # thường trả 502 Bad Gateway
    "dethich.pw",    # redirect VieON: .hls.fmp4 tách track + token động
]

# ── Tham số vận hành ──────────────────────────────────────────────────────
MAX_SOURCES_TO_PROBE = 120   # chặn trường hợp repo nguồn có hàng trăm link
CLONE_TIMEOUT = 30           # giây
SOURCE_TIMEOUT = 12          # giây, mỗi nguồn
CHANNEL_TIMEOUT = 8          # giây, mỗi kênh ở tầng 2
VTV_CHANNEL_TIMEOUT = 12     # VTV được thêm thời gian để giữ đủ kênh còn phản hồi
CONNECT_TIMEOUT = 5          # giây
MAX_WORKERS = 12             # luồng kiểm tra kênh
MAX_STREAMS_PER_NAME = 3     # tối đa 3 luồng live/kênh chuẩn hoá (1 chính + 2 dự phòng)
MAX_VARIANTS_PROBE = 2       # số variant master playlist đem đi kiểm tra lớp 2
MAX_BITRATE_OK = 3_500_000   # 3.5 Mbps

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
# Mỗi rule là (regex, nhãn) — khớp là loại URL khỏi danh sách nguồn.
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

# Codec không phát được trên giải mã phần cứng của TV Android 4.4.4
BAD_CODECS = ("hvc1", "hev1", "av01", "vp09", "ac-3", "ec-3", "opus")

# Dấu hiệu DRM / fMP4 (Android 4.4.4 không xử lý được)
DRM_PATTERNS = [
    (r"#EXT-X-KEY:", "DRM #EXT-X-KEY"),
    (r"\.fmp4", "fMP4"),
    (r"\.m4s", "fMP4/.m4s"),
    (r"#EXT-X-MAP:", "#EXT-X-MAP (fMP4)"),
    (r'#EXT-X-MEDIA:[^\n]*TYPE=AUDIO[^\n]*URI="[^"]*\.(?:fmp4|m4s)"', "audio track fMP4"),
]

# Nhóm chuẩn hoá (KHÔNG dùng emoji — KitKat thiếu font emoji sẽ ra ô vuông).
# Tên nhóm là tiếng Việt có dấu, KHÔNG số thứ tự; thứ tự hiển thị do GROUP_RANKS quyết định.
# So khớp trên text đã bỏ dấu (strip_diacritics) + lowercase, nên pattern chỉ cần ASCII.
GROUP_CATEGORIES = [
    ("VTV",                  r"\bvtv\s*(?:[1-9](?:\s*(?:tay nam bo|tay nguyen))?|can\s*tho)\b"),
    ("Kênh Thiết yếu",       r"\b(?:qpvn|antv|quoc hoi|nhan dan|vnews|ttxvn|thiet yeu)\b"),
    ("Địa phương",           r"\b(?:dia phuong|local|thvl\s*\d*|ptth|thp\s*\d*|drt\s*\d*|thtpct\s*\d*|ntv\s*\d*|ttv\s*\d*|btv\s*\d*|dnrtv\s*\d*|qtv\s*\d*|nbtv\s*\d*)\b"),
    ("HTV & VTC",            r"\b(?:htv|vtc)\b"),
    ("Phim & Giải trí",      r"\b(?:phim|giai tri|movie|cinema|entertainment|series|show)\b"),
    ("Thể thao",             r"\b(?:the thao|sport|euro|world cup|bong da|football)\b"),
    ("Thiếu nhi",            r"\b(?:thieu nhi|kid|kids|cartoon|hoat hinh|anime)\b"),
    ("Khám phá & Tài liệu",  r"\b(?:kham pha|tai lieu|discover|discovery|document|geographic|animal|khoa hoc|nature|history)\b"),
    ("Âm nhạc",              r"\b(?:am nhac|nhac|music|mtv)\b"),
    ("Tin tức & Quốc tế",    r"\b(?:tin tuc|news|quoc te|international|cnn|bbc|aljazeera|thoi su|world)\b"),
]
GROUP_FALLBACK = "Kênh khác"
GROUP_BACKUP = "Kênh Dự phòng"
GROUP_RANKS = {name: rank for rank, (name, _pattern) in enumerate(GROUP_CATEGORIES)}
GROUP_RANKS[GROUP_FALLBACK] = len(GROUP_CATEGORIES)
GROUP_RANKS[GROUP_BACKUP] = len(GROUP_CATEGORIES) + 1

# Mã đài địa phương VN cần ranh giới từ (\b) — tránh nhầm chuỗi con như
# "TH", "NA", "LA", "HT", "BT" nằm giữa từ của kênh nước ngoài.
LOCAL_STATION_CODES = (
    "THVL", "THP", "DRT", "THTPCT", "NTV", "TTV", "BTV", "DNRTV", "QTV",
    "NBTV", "HANOITV", "PTTH",
)

# Tỉnh/thành phố cho nhóm Địa phương (so khớp đã bỏ dấu + \b).
LOCAL_PROVINCES = (
    "ha noi", "hai phong", "da nang", "can tho", "nghe an", "thanh hoa",
    "binh duong", "dong nai", "quang ninh", "ninh binh", "vinh long",
    "an giang", "bac lieu", "bac kan", "bac giang", "bac ninh", "ben tre",
    "binh dinh", "binh phuoc", "binh thuan", "ca mau", "can tho", "cao bang",
    "dien bien", "dong thap", "gia lai", "ha giang", "ha tinh", "hai duong",
    "hau giang", "hoa binh", "hung yen", "khanh hoa", "kien giang",
    "kon tum", "lai chau", "lam dong", "lang son", "lao cai", "long an",
    "nam dinh", "nghe an", "ninh thuan", "phu tho", "phu yen", "quang binh",
    "quang nam", "quang ngai", "quang tri", "soc trang", "son la", "tay ninh",
    "thai binh", "thai nguyen", "thua thien hue", "tien giang", "tra vinh",
    "tuyen quang", "vinh long", "yen bai", "ho chi minh", "ha noi",
)
MAJOR_LOCAL_PROVINCES = {
    "ha noi", "hai phong", "da nang", "can tho", "nghe an", "thanh hoa",
    "binh duong", "dong nai", "quang ninh", "ninh binh", "vinh long",
}
LOCAL_PROVINCE_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(p) for p in LOCAL_PROVINCES) + r")\b"
)
LOCAL_STATION_RE = re.compile(
    r"\b(?:" + "|".join(LOCAL_STATION_CODES) + r")\s*\d*\b",
    re.IGNORECASE,
)

# Sắp xếp trong nhóm Kênh Thiết yếu: QPVN/ANTV/Quốc hội -> HN/HTV -> SCTV -> địa phương lớn
ESSENTIAL_ORDER_RE = [
    (re.compile(r"\b(?:qpvn|antv|nhan dan|vnews|ttxvn|quoc hoi)\b"), 0),
    (re.compile(r"\b(?:hanoitv|htv)\s*\d*\b"), 1),
    (re.compile(r"\bsctv\s*\d*\b"), 2),
    (re.compile(LOCAL_STATION_RE.pattern, re.IGNORECASE), 3),
]

VN_NAME_RE = re.compile(
    r"(?:[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]"
    r"|\b(?:vtvgo|vtv|htv|sctv|vtc|thvl|phim truyện|truyen hinh|viet|vn|"
    r"ha noi|hanoi|tp\.?\s*hcm|ho chi minh)\b)",
    re.IGNORECASE,
)

VN_SOFT_PASS_RE = re.compile(
    r"(?<![a-z0-9])(?:vtv|htv|vtc|antv|qpvn|quoc\s*hoi|thvl|sctv)",
    re.IGNORECASE,
)

# Lọc tuyệt đối nội dung người lớn ở ngay bước parse, trước mọi probe/output.
ADULT_CONTENT_RE = re.compile(
    r"(?:xxx|adult|18\s*\+?|porn|porno|sex(?:y|cam)?|erotic|playboy|hustler|"
    r"brazzers|hentai|nsfw|cam4|onlyfans|xhamster|xvideos|redtube|nude|explicit)",
    re.IGNORECASE,
)

# Kênh VN thiết yếu: chỉ coi là chết thật khi 404/410 hoặc lỗi DNS.
# 403/451/timeout/SSL từ IP nước ngoài của GitHub Actions -> soft-pass giữ lại.
# Chỉ chặn biên đầu (khớp cả VTV1, HTV7, VTVCab, SCTV3...).
VN_SOFT_PASS_RE = re.compile(
    r"(?<![a-z0-9])(?:vtv|htv|vtc|antv|qpvn|quoc\s*hoi|thvl|sctv)",
    re.IGNORECASE,
)

# Mã lỗi curl -> nhóm lý do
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
    """Tránh UnicodeEncodeError khi console Windows dùng bảng mã cũ."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def log(msg=""):
    print(msg, flush=True)


def run_cmd(cmd, timeout=30, env=None):
    """Chạy lệnh, trả (stdout, stderr, returncode). Không bao giờ raise."""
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
    except Exception as exc:  # noqa: BLE001 - không để lỗi lặt vặt làm chết job
        return "", str(exc), -3


def read_text(path):
    """Đọc UTF-8 có BOM, thay ký tự lỗi — không vỡ tiếng Việt."""
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


# ══════════════════════════════════════════════════════════════════════════
# CURL
# ══════════════════════════════════════════════════════════════════════════

def curl_fetch(url, timeout=CHANNEL_TIMEOUT, user_agent=None, referer=None):
    """
    Tải URL bằng curl, body ghi ra file tạm (đã giải nén nhờ --compressed).
    user_agent/referer: giữ nguyên UA/Referer từ nguồn kênh nếu có.

    Trả dict: ok_net, code, effective_url, body, curl_code, err_msg.
    """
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
    """Dịch mã lỗi curl sang nhóm lý do đọc được."""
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
    """True nếu URL không thể là playlist nguồn (ảnh, badge, EPG, repo...)."""
    low = url.lower()
    for pattern, _label in NOISE_RULES:
        if re.search(pattern, low):
            return True
    # github.com nhưng không phải raw.githubusercontent.com
    if "github.com" in low and "raw.githubusercontent.com" not in low:
        return True
    # Chỉ có scheme + host (ví dụ biến BASE = "https://raw.githubusercontent.com")
    # -> không phải playlist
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
        if not needle:
            continue
        if needle in host:
            return True
    return False


def matches_any_source(url, blocked_sources):
    low = url.lower()
    for item in blocked_sources:
        needle = (item or "").strip().lower()
        if not needle:
            continue
        if needle in low:
            return True
    return False


# ══════════════════════════════════════════════════════════════════════════
# TẦNG 1A — PHÂN TÍCH TĨNH REPO NGUỒN
# ══════════════════════════════════════════════════════════════════════════

URL_RE = re.compile(r"https?://[^\s\"'<>()\][,;]+", re.IGNORECASE)


def _fold_py_node(node, names, depth=0):
    """
    Cố gắng "gấp" một biểu thức Python thành chuỗi, KHÔNG thực thi code.
    Chỉ xử lý hằng chuỗi, phép cộng chuỗi và tên biến đã biết ở module level.
    """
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


def extract_urls_from_python(code, rel_path):
    """
    Trích URL trong file .py: hằng chuỗi, list/tuple/dict chuỗi và biến nối chuỗi.
    Chỉ đọc tĩnh bằng ast — tuyệt đối không import/exec file của upstream.
    """
    found = []  # (url, is_active, file)
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return found

    # Thu thập biến module-level: NAME = "chuỗi"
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

    def walk_urls(node):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for match in URL_RE.findall(node.value):
                found.append(match)
        elif isinstance(node, (ast.BinOp, ast.JoinedStr)):
            folded = _fold_py_node(node, names)
            if folded is not None:
                for match in URL_RE.findall(folded):
                    found.append(match)

    for node in ast.walk(tree):
        walk_urls(node)

    # Gộp theo thứ tự xuất hiện, đánh dấu active (không nằm trong comment)
    lines = code.splitlines()
    result = []
    seen = set()
    for url in found:
        if url in seen:
            continue
        seen.add(url)
        if is_noise_url(url):
            continue
        hosts = [ln for ln in lines if url in ln]
        commented = bool(hosts) and all(_is_commented_line(ln, url) for ln in hosts)
        result.append((url, not commented, rel_path))
    return result


def _is_commented_line(line, url):
    """
    Dòng chứa URL có bị comment không? Xét cả comment đầu dòng lẫn comment cuối dòng
    (ví dụ `SOURCES = [...]  # "https://..."` ).
    """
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


def extract_urls_from_text_generic(code, rel_path):
    """Trích URL trong file text thường, phân biệt dòng đang bật / bị comment."""
    result = []
    seen = set()
    for line in code.splitlines():
        found = URL_RE.findall(line)
        if not found:
            continue
        for url in found:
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
    """
    Với file .m3u/.m3u8 của upstream: CHỈ đọc dòng header #EXTM3U-SOURCE:,
    tuyệt đối không cào URL kênh lẻ bên trong file đầu ra.
    """
    result = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.upper().startswith("#EXTM3U-SOURCE:"):
            continue
        payload = stripped.split(":", 1)[1] if ":" in stripped else ""
        for url in URL_RE.findall(payload):
            if is_noise_url(url):
                continue
            result.append((url, True, rel_path))
    return result


def discover_from_repo(repo_url, workdir, report):
    """
    Clone --depth 1 và quét tĩnh toàn bộ file để tìm URL nguồn.
    Trả list dict: {url, active(bool), file}.
    """
    if not repo_url.lower().endswith(".git"):
        repo_url = repo_url.rstrip("/") + ".git"
    clone_dir = Path(workdir) / ("upstream_" + re.sub(r"\W+", "_", repo_url)[-40:])

    log(f"  · git clone --depth 1 {repo_url}")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = "echo"
    stdout, stderr, rc = run_cmd(
        [  # noqa: E501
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
            # ast = nguồn chính (chính xác, không dính URL trong comment)
            python_hits = extract_urls_from_python(text, rel)
            found.extend(python_hits)
            # regex bổ sung phần bị comment (ast bỏ qua comment)
            ast_urls = {url for url, _a, _f in python_hits}
            for url, active, rel_path in extract_urls_from_text_generic(text, rel):
                if url in ast_urls or active:
                    continue
                found.append((url, active, rel_path))
        elif suffix in PLAYLIST_EXTS:
            found.extend(extract_sources_from_m3u_header(text, rel))
        else:
            found.extend(extract_urls_from_text_generic(text, rel))

    # Gom theo URL: 1 URL có thể xuất hiện ở nhiều file, active thắng comment
    merged = {}
    for url, active, rel_path in found:
        entry = merged.setdefault(
            url, {"url": url, "active": False, "files": []}
        )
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
# Cặp thuộc tính hoàn chỉnh (nháy đơn hoặc kép) dùng để bóc khỏi tên kênh,
# ví dụ: tvg-id='vtvcab2hd' group-title='VTVCAB' catchup='append'
ATTR_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+\s*=\s*(?:\"[^\"]*\"|'[^']*')")


def clean_channel_name(name):
    """
    Bóc sạch thuộc tính M3U (cả '...' lẫn "...") khỏi tên kênh.
    Xử lý cả dạng lỗi thực tế trên TV: tên kênh bị dính cả chuỗi
    `tvg-id='...' group-title='VTVCAB' catchup='append' ..., Tên thật`.
    """
    text = ATTR_TOKEN_RE.sub(" ", name or "")
    text = re.sub(r"^[\s,]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    # An toàn cuối: nếu vẫn còn dấu hiệu thuộc tính, lấy phần sau dấu phẩy cuối
    low = text.lower()
    if low.startswith("tvg-") or "group-title=" in low:
        if "," in text:
            text = text.rsplit(",", 1)[1].strip()
    return text
# Thuộc tính HLS thật: RESOLUTION/BANDWIDTH không có ngoặc kép,
# còn CODECS="a,b" có dấu phẩy bên trong ngoặc kép.
HLS_ATTR_RE = re.compile(r'([A-Za-z0-9-]+)\s*=\s*(?:"([^"]*)"|([^,]*))')


def is_http_url(url):
    """Chặn file:, javascript:, rtmp:, udp: ... — chỉ nhận http/https."""
    return (url or "").strip().lower().startswith(("http://", "https://"))


def parse_extinf(line):
    """
    Tách #EXTINF: thành các trường. Dấu phẩy bên trong ngoặc kép LẪN nháy đơn
    (ví dụ tvg-name="A, B" hay tvg-name='A, B') không được cắt nhầm.
    """
    body = line.split(":", 1)[1] if ":" in line else line
    # Tìm dấu phẩy đầu tiên nằm NGOÀI cặp nháy ('...' hoặc "...") -> ranh giới tên kênh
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

    # ATTR_RE hỗ trợ cả nháy kép lẫn nháy đơn: key="v" hoặc key='v'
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
    """True nếu group, tên hoặc URL chứa dấu hiệu nội dung người lớn."""
    text = " ".join(str(value or "") for value in values)
    return bool(ADULT_CONTENT_RE.search(text))


def parse_playlist(text):
    """Parse playlist và loại nội dung 18+ ngay khi đọc đầu vào."""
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
        channel = dict(pending)
        channel["url"] = line
        channels.append(channel)
        pending = None
    return channels


def probe_source(entry):
    """
    Tải một nguồn, xác nhận HTTP < 400 và body bắt đầu bằng #EXTM3U.
    Trả dict thống kê kèm danh sách kênh thô.
    """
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
    """
    Gộp nguồn: tự khám phá + EXTRA_SOURCES. FALLBACK chỉ khi khám phá rỗng/lỗi.
    Trả (list entry, ghi chú).
    """
    entries = []
    seen = set()

    def push(url, origin, files):
        clean = url.strip()
        if not clean or clean in seen:
            return
        if matches_any_source(clean, BLOCK_SOURCES):
            return
        seen.add(clean)
        entries.append({"url": clean, "origin": origin, "files": files})

    for item in discovered:
        origin = "active" if item["active"] else "commented"
        push(item["url"], origin, item["files"])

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

    # Ưu tiên probe URL trông giống playlist trước, và giữ nguồn "extra"
    # (lưới an toàn) phía trên nguồn bị comment để không bị cắt khi vượt hạn mức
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
    """
    URL có token/timestamp động (hết hạn theo thời gian) không?
    Nếu có, phải giữ URL gốc thay vì URL sau redirect.
    """
    parsed = urlparse(url)
    # chuỗi timestamp 10–13 chữ số trong đường dẫn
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
        # khoá dạng "token_abc" / "exp-ts" cũng là token động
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
    """Parse chuỗi thuộc tính HLS: có ngoặc kép lẫn không ngoặc kép."""
    attrs = {}
    for match in HLS_ATTR_RE.finditer(text):
        key = match.group(1).upper()
        value = match.group(2) if match.group(2) is not None else (match.group(3) or "")
        attrs[key] = value.strip()
    return attrs


def parse_master_variants(body):
    """Tách các variant trong master playlist."""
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
    """Variant có codec TV cũ không giải được?"""
    codecs = variant["codecs"]
    return any(bad in codecs for bad in BAD_CODECS)


def variant_priority(variant):
    """
    Ưu tiên 480p–720p dưới 3.5 Mbps, rồi 480p–720p bất kỳ bitrate,
    rồi <480p, cuối cùng là >720p / không rõ độ phân giải.
    """
    height = variant["height"]
    bandwidth = variant["bandwidth"]
    if 480 <= height <= 720:
        tier = 0 if (0 < bandwidth <= MAX_BITRATE_OK) else 1
    elif 0 < height < 480:
        tier = 2
    else:
        tier = 3
    cheap_first = bandwidth if bandwidth > 0 else 10**12
    return (tier, cheap_first)


AUDIO_ONLY_EXTS = (".aac", ".mp3", ".m4a", ".ac3")


def media_segments(body):
    """Danh sách dòng phân đoạn (không phải thẻ) trong media playlist."""
    segments = []
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        segments.append(stripped)
    return segments


def segments_are_ts(segments):
    return bool(segments) and all(
        urlparse(seg).path.lower().endswith(".ts") for seg in segments
    )


def segments_are_audio_only(segments):
    """Playlist chỉ có phân đoạn âm thanh — vô dụng trên TV."""
    return bool(segments) and all(
        urlparse(seg).path.lower().endswith(AUDIO_ONLY_EXTS) for seg in segments
    )


def hls_version(body):
    match = re.search(r"#EXT-X-VERSION:\s*(\d+)", body)
    return int(match.group(1)) if match else 0


def inspect_media_playlist(fetch):
    """
    Kiểm tra tầng media playlist.
    Trả (ok, reason, flags) với flags = {"ts": bool, "hls_version": int, "segments": int}
    """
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


def strip_diacritics(text):
    """'VTV & Thiết yếu' -> 'VTV & Thiet yeu' — dùng cho so khớp không dấu."""
    nfkd = unicodedata.normalize("NFD", text or "")
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def is_vn_essential(name, group=""):
    """Kênh VN thiết yếu: VTV/HTV/VTC/ANTV/QPVN/Quốc hội/THVL/SCTV..."""
    text = strip_diacritics(f"{name} {group}").lower()
    return bool(VN_SOFT_PASS_RE.search(text))


def is_fatal_fetch(fetch):
    """
    Chỉ 404/410 hoặc lỗi DNS mới là bằng chứng kênh chết thật.
    403/451/timeout/SSL... từ IP nước ngoài của GitHub Actions có thể chỉ
    là geo-block — không đủ cơ sở để loại kênh.
    """
    if fetch["code"] in (404, 410):
        return True
    if fetch["curl_code"] in CURL_DNS_ERRORS:
        return True
    return False


def split_pipe_options(url):
    """
    Tách đuôi kiểu VLC (|User-Agent=...|Referer=...) khỏi URL kênh.
    Trả (base_url, pipe_suffix, options). Suffix được GIỮ NGUYÊN để ghi lại
    vào M3U đúng như nguồn phát; khi kiểm tra dùng base_url kèm header.
    """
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
    """
    Kiểm tra một kênh có phát được trên Android 4.4.4 không.

    Trả dict: ok, final_url, reason, score, flags, network_failed
    (kèm soft_pass/soft_reason nếu được giữ lại nhờ whitelist VN).
    """
    url = channel["url"]
    result = {
        "ok": False,
        "final_url": url,
        "reason": "",
        "score": 0,
        "flags": {},
        "network_failed": False,
        "soft_pass": False,
        "soft_reason": "",
        "verified_live": False,
        "_response_ms": 0,
    }

    pinned = channel.get("pinned", False)
    base_url, pipe_suffix, pipe_opts = split_pipe_options(url)
    # Kênh ghim hoặc kênh VN thiết yếu: chỉ 404/410/DNS mới giết được
    soft_pass = pinned or is_vn_essential(channel.get("name", ""), channel.get("group", ""))
    is_vtv = bool(VTV_CHANNEL_RE.search(strip_diacritics(channel.get("name", ""))))

    request_headers = {
        "user_agent": pipe_opts.get("user-agent") or None,
        "referer": pipe_opts.get("referer") or None,
    }

    def do_fetch(target):
        started = time.monotonic()
        fetched = curl_fetch(
            target,
            timeout=VTV_CHANNEL_TIMEOUT if is_vtv else CHANNEL_TIMEOUT,
            user_agent=request_headers["user_agent"],
            referer=request_headers["referer"],
        )
        fetched["response_ms"] = int((time.monotonic() - started) * 1000)
        return fetched

    def soft_keep(reason):
        """Giữ kênh VN khi không xác minh được (geo-block/timeout từ IP nước ngoài)."""
        result["ok"] = True
        result["soft_pass"] = True
        result["soft_reason"] = reason
        result["final_url"] = url  # giữ nguyên URL + UA/Referer gốc khi ghi M3U
        result["flags"] = {}
        result["score"] = score_channel(base_url, {}, pinned)
        result["_response_ms"] = 0
        return result

    def die(reason, network=False):
        result["reason"] = reason
        result["network_failed"] = network
        return result

    # 1. Blocklist theo tên miền (dựa trên URL gốc, bỏ đuôi pipe; trừ kênh ghim)
    if not pinned and matches_any_domain(base_url, BLOCK_DOMAINS):
        return die("Blocklist domain")

    # 2. Tải lớp 1 (dùng UA/Referer lấy từ nguồn nếu có)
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
        return die(reason, network=True)

    if not body.lstrip("\ufeff").strip().startswith("#EXTM3U"):
        return die("Không phải playlist #EXTM3U")

    effective = fetch["effective_url"]
    if not pinned and matches_any_domain(effective, BLOCK_DOMAINS):
        return die("Blocklist domain (sau redirect)")

    is_master = "#EXT-X-STREAM-INF:" in body.upper()

    if not is_master:
        ok, reason, flags = inspect_media_playlist(fetch)
        if not ok:
            # VTV được giữ nếu URL trả playlist nhưng không đạt tiêu chí cứng.
            if is_vtv and fetch.get("ok_net") and fetch.get("code") == 200 and fetch.get("body", "").strip():
                result["ok"] = True
                result["verified_live"] = True
                result["relaxed_live"] = True
                result["flags"] = flags or {"height": 0}
                result["_response_ms"] = fetch.get("response_ms", 0)
                result["final_url"] = base_url + pipe_suffix
                result["score"] = score_channel(base_url, result["flags"], pinned)
                return result
            return die(reason)
        result["ok"] = True
        result["flags"] = flags
        result["verified_live"] = True
        result["_response_ms"] = fetch.get("response_ms", 0)
        target_base = base_url if has_dynamic_token(effective) else effective
        result["final_url"] = target_base + pipe_suffix
        result["score"] = score_channel(target_base, flags, pinned)
        return result

    # ── Master playlist: chọn variant rồi quét lớp 2 ──────────────────────
    variants = parse_master_variants(body)
    usable = [v for v in variants if not variant_looks_bad(v)]
    if not usable:
        return die("Codec không hỗ trợ" if variants else "Master playlist rỗng")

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

        target_base = base_url if has_dynamic_token(child_effective) else child_effective
        flags["height"] = variant["height"]
        candidate = {
            "ok": True,
            "final_url": target_base + pipe_suffix,
            "flags": flags,
            "score": score_channel(target_base, flags, pinned),
            "verified_live": True,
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
    return die(last_reason)


def score_channel(url, flags, pinned):
    """Chấm điểm ưu tiên phát lại ổn định trên Android 4.4.4."""
    score = 0
    if pinned:
        score += 30
    if url.lower().startswith("http://"):
        score += 40      # không phải làm TLS handshake -> nhẹ hơn nhiều trên TV cũ
    else:
        score += 15
    if flags.get("ts"):
        score += 20      # MPEG-TS: giải mã cứng ổn định nhất trên API 19
    if flags.get("hls_version") in (3, 4):
        score += 10
    height = flags.get("height", 0)
    if height:
        if 480 <= height <= 720:
            score += 12   # điểm ngọt cho màn 1366x768 của Asanzo 32E800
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
    """
    Loại ký tự điều khiển, bỏ dấu ngoặc kép (làm vỡ cú pháp thuộc tính .m3u)
    và cắt độ dài cho an toàn khi ghi playlist.
    """
    text = (value or "").replace("\r", " ").replace("\n", " ").strip()
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    text = text.replace('"', "'")
    return text[:max_len]


def normalize_name(name):
    """Tên kênh chuẩn hoá: bỏ hậu tố chất lượng và Backup/Server."""
    base = clean_channel_name(clean_field(name))
    base = re.sub(r"\s*\((?:backup\s*\d+|server\s*\d+)\)$", "", base, flags=re.IGNORECASE)
    previous = None
    while previous != base:
        previous = base
        base = NAME_SUFFIX_RE.sub("", base).strip()
    base = re.sub(r"\s+", " ", base)
    return base or "Kênh không tên"


def normalize_channel_key_compatible(name):
    """Khóa so trùng bảo toàn số kênh và biến thể vùng miền."""
    normalized = strip_diacritics(normalize_name(name)).lower()
    normalized = re.sub(r"\b(?:hd|fhd|full hd|sd|\d{3,4}p)\b", " ", normalized)
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def same_channel_identity(left_name, right_name):
    """Không gộp hai kênh khác số hoặc vùng miền."""
    return normalize_channel_key_compatible(left_name) == normalize_channel_key_compatible(right_name)


def is_local_vietnamese_channel(name, group="", tvg_id="", url=""):
    """Nhận diện kênh VN/địa phương theo mã hoặc tên tỉnh có ranh giới từ."""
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
    """Ưu tiên kênh Việt trong cùng nhóm, không dùng substring mã ngắn."""
    text = strip_diacritics(" ".join(str(channel.get(k, "")) for k in ("name", "group", "tvg_id"))).lower()
    if VN_NAME_RE.search(channel.get("name", "")):
        return True
    if re.search(r"[àáạảãâầấậẩẫăằắặẳẵèéẹẻẽêềếệểễìíịỉĩòóọỏõôồốộổỗơờớợởỡùúụủũưừứựửữỳýỵỷỹđ]", channel.get("name", ""), re.IGNORECASE):
        return True
    return is_local_vietnamese_channel(channel.get("name", ""), channel.get("group", ""), channel.get("tvg_id", ""))


def essential_subrank(channel):
    """Thứ tự bắt buộc trong Kênh Thiết yếu: quốc gia, HN/HTV, SCTV, tỉnh lớn."""
    text = strip_diacritics(" ".join(str(channel.get(k, "")) for k in ("name", "group", "tvg_id"))).lower()
    for pattern, rank in ESSENTIAL_ORDER_RE:
        if pattern.search(text):
            return rank
    return 4


def classify_group(name, group="", tvg_id="", url=""):
    """Phân nhóm bằng mã/tên có ranh giới rõ; Kênh Thiết yếu chỉ chứa kênh VN."""
    text = strip_diacritics(f"{group} {name} {tvg_id} {url}").lower()

    # VTV chỉ là VTV1–VTV9, VTV Cần Thơ hoặc hai phiên bản VTV5 vùng miền.
    if re.search(r"\bvtv\s*(?:[1-9](?:\s*(?:tay nam bo|tay nguyen))?|can tho)\b", text):
        return "VTV"

    national = re.search(r"\b(?:qpvn|antv|nhan dan|vnews|ttxvn|quoc hoi)\b", text)
    hanoi_htv = re.search(r"\b(?:hanoitv|hanoi\s*[12]|htv\s*\d*)\b", text) or (
        re.search(r"\bh[12]\b", text) and re.search(r"\bha\s*noi\b", text)
    )
    sctv = re.search(r"\bsctv\s*\d*\b", text)
    local_station = bool(LOCAL_STATION_RE.search(text))
    province = bool(LOCAL_PROVINCE_RE.search(text))
    local_broadcast_context = bool(re.search(
        r"\b(?:dai|truyen hinh|phat thanh|ptth|television|tv|radio|h[12]|\d+)\b", text
    ))
    # Tên tỉnh kèm số là đài địa phương; các tỉnh lớn được đưa Thiết yếu.
    province_with_channel_number = bool(re.search(
        r"\b(?:" + "|".join(re.escape(p) for p in LOCAL_PROVINCES) + r")\s*\d+\b", text
    ))
    major_local = local_station or (province and local_broadcast_context)
    thvl_station = re.search(r"\bthvl\s*[1-4]\b", text)
    if national or hanoi_htv or sctv or major_local or thvl_station:
        # Chỉ cho vào Kênh Thiết yếu nếu có tín hiệu VN đủ cụ thể.
        return "Kênh Thiết yếu"

    if re.search(r"\b(?:vtc\s*\d*|vtc)\b", text):
        return "HTV & VTC"

    # Local còn lại: tên tỉnh/đài đầy đủ, không nhận mã ngắn như TH/NA/LA/BT.
    if re.search(r"\b(?:dia phuong|dia dai|dai dia phuong)\b", text) or local_station or province:
        return "Địa phương"

    for canonical, pattern in GROUP_CATEGORIES[4:]:
        if re.search(pattern, text):
            return canonical
    return GROUP_FALLBACK


def channel_resolution(channel):
    """Độ phân giải dùng để xếp hạng: FHD/1080 > HD/720 > SD."""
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
    """Xếp hạng: live thật, độ phân giải, HTTP, tốc độ, ít header, bitrate."""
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
    """Chia tối đa 3 URL sống theo identity an toàn; không nhập nhầm số/vùng."""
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
        # URL chỉ dedup theo URL nguyên văn; chỉ URL đã xác minh live được đưa vào danh sách.
        unique_live = []
        seen_urls = set()
        for item in items:
            if not item.get("verified_live") or item.get("_soft_pass"):
                continue
            url = item.get("url", "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            unique_live.append(item)
        if not unique_live:
            # all.m3u còn có thể chứa soft-pass, nhưng không gọi soft-pass là backup live.
            soft_items = [i for i in items if i.get("_soft_pass")]
            if soft_items:
                primary.append(soft_items[0])
            continue

        primary.append(unique_live[0])
        for backup_index, original in enumerate(unique_live[1:MAX_STREAMS_PER_NAME], start=1):
            item = dict(original)
            item["group"] = GROUP_BACKUP
            item["_sort_group"] = original.get("group", GROUP_FALLBACK)
            item["_identity_name"] = bucket["identity_name"]
            item["name"] = f"{clean_field(item['name'])} ({backup_index})"
            backups.append(item)
    return primary, backups


BACKUP_NAME_RE = re.compile(r"\s*\((?:backup\s*\d+|server\s*\d+)\)$", re.IGNORECASE)


def natural_key(text):
    """
    Natural sort: 'VTV1' < 'VTV2' < 'VTV9' < 'VTV10'.
    Tách chạy chữ số thành số nguyên để so sánh, chữ thường.
    """
    parts = re.split(r"(\d+)", (text or "").lower())
    return tuple(
        (1, int(part), "") if part.isdigit() else (0, 0, part)
        for part in parts
        if part != ""
    )


def sort_channels(channels):
    """Sắp xếp 12 nhóm cố định; nhóm dự phòng luôn ở cuối."""
    def sort_key(channel):
        norm = normalize_name(channel["name"])
        channel_name = channel.get("name", "")
        vietnamese_rank = 0 if is_vietnamese_channel(channel) else 1
        group = channel.get("_sort_group", channel.get("group", ""))
        essential_rank = essential_subrank(channel) if group == "Kênh Thiết yếu" else 0
        return (
            GROUP_RANKS.get(group, GROUP_RANKS[GROUP_FALLBACK]),
            essential_rank,
            vietnamese_rank,
            natural_key(norm),
            natural_key(channel_name),
            -channel.get("score", 0),
        )

    return sorted(channels, key=sort_key)


def dedupe_by_url(channels):
    """Giữ kênh điểm cao nhất cho mỗi URL phát cuối cùng (khử trùng theo URL cuối)."""
    best = {}
    for channel in channels:
        key = channel["url"].strip()
        current = best.get(key)
        if current is None or channel["score"] > current["score"]:
            best[key] = channel
    return list(best.values())


def limit_per_name(channels):
    """Tương thích API cũ: giữ tối đa 2 luồng, luồng thứ hai là dự phòng."""
    primary, backups = split_primary_and_backups(channels)
    return primary + backups[: max(0, len(primary) * (MAX_STREAMS_PER_NAME - 1))]


# ══════════════════════════════════════════════════════════════════════════
# GHI FILE
# ══════════════════════════════════════════════════════════════════════════

def render_m3u(channels):
    """Sinh nội dung .m3u: đúng 1 dòng #EXTM3U, LF, UTF-8 không BOM."""
    lines = ["#EXTM3U"]
    for channel in channels:
        name = clean_field(clean_channel_name(channel["name"]))
        if name.lower().startswith("tvg-") or "group-title=" in name.lower():
            name = clean_channel_name(name)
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
    """Ghi UTF-8 không BOM, xuống dòng LF."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


# ══════════════════════════════════════════════════════════════════════════
# BÁO CÁO
# ══════════════════════════════════════════════════════════════════════════

def short_url(url, limit=52):
    """
    Rút gọn URL giữ phần ĐẦU và phần ĐUÔI — đuôi mới là chỗ phân biệt
    các nguồn cùng nằm trên một host raw.githubusercontent.com.
    """
    if len(url) <= limit:
        return url
    head_len = max(limit // 3, 12)
    tail_len = limit - head_len - 1
    return url[:head_len] + "…" + url[-tail_len:]


def render_table1(source_rows):
    """Bảng 1 — phân tích từng nguồn đầu vào."""
    headers = ["URL nguồn", "Phát hiện", "File nguồn", "HTTP", "Thô", "H/T", "Đạt", "Loại"]
    widths = [52, 10, 22, 5, 6, 8, 5, 5]
    sep = "-+-".join("-" * w for w in widths)
    out = [sep]
    out.append(" | ".join(h.ljust(w) for h, w in zip(headers, widths)))
    out.append(sep)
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
    """Bảng 2 — lý do loại kênh."""
    out = ["-" * 58, f"{'Lý do'.ljust(40)} {'Số kênh'.rjust(10)}", "-" * 58]
    for reason, count in reasons.most_common():
        out.append(f"{reason.ljust(40)} {str(count).rjust(10)}")
    out.append("-" * 58)
    return "\n".join(out)


def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |"]
    out.append("|" + "|".join(["---"] * len(headers)) + "|")
    for row in rows:
        out.append("| " + " | ".join(str(cell) for cell in row) + " |")
    return "\n".join(out)


def write_step_summary(tables):
    """Ghi báo cáo vào $GITHUB_STEP_SUMMARY (nếu có)."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(tables)
    except OSError as exc:
        log(f"  ! Không ghi được GITHUB_STEP_SUMMARY: {exc}")


# ══════════════════════════════════════════════════════════════════════════
# CHƯƠNG TRÌNH CHÍNH
# ══════════════════════════════════════════════════════════════════════════

def main():
    setup_stdout()
    log("=" * 72)
    log(" myly-iptv — đồng bộ nguồn & lọc kênh cho Android 4.4.4")
    log(f" curl: {CURL} | luồng kiểm tra kênh: {MAX_WORKERS}")
    log("=" * 72)

    # ── TẦNG 1: khám phá nguồn ────────────────────────────────────────────
    log("\n[TẦNG 1] Khám phá nguồn đầu vào từ upstream")
    clone_report = []
    discovered = []
    with tempfile.TemporaryDirectory(prefix="myly_upstream_") as workdir:
        for repo in UPSTREAM_REPOS:
            discovered.extend(discover_from_repo(repo, workdir, clone_report))
    # TemporaryDirectory đã xoá sạch bản clone khi ra khỏi khối with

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

    # ── Gộp & khử trùng kênh thô ──────────────────────────────────────────
    log("\n[TẦNG 1] Gộp kênh từ các nguồn sống, khử trùng theo URL kênh ...")
    channel_sources = defaultdict(set)   # url kênh thô -> tập nguồn chứa nó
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

    # Kênh ghim: luôn tham gia, kể cả khi không nguồn nào chứa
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

    # ── TẦNG 2: kiểm tra tương thích ──────────────────────────────────────
    log(f"\n[TẦNG 2] Kiểm tra tương thích Android 4.4.4 ({MAX_WORKERS} luồng) ...")
    passed = []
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
                channel["_response_ms"] = outcome.get("_response_ms", 0)
                if outcome.get("soft_pass"):
                    channel["_soft_pass"] = outcome.get("soft_reason", "")
                    soft_passed.append((channel["name"], outcome.get("soft_reason", "")))
                passed.append(channel)
                record(channel, True, "")
                continue

            record(channel, False, outcome["reason"])

    if soft_passed:
        log(f"  ! {len(soft_passed)} kênh VN thiết yếu được giữ lại nhờ soft-pass "
            f"(không xác minh được từ IP hiện tại — có thể do geo-block):")
        for name, reason in soft_passed:
            log(f"      - {name}: {reason}")

    log(f"  · {len(passed)} kênh đạt chuẩn Android 4.4.4 / {len(candidates)} kênh thử")

    for channel in passed:
        if is_adult_content(channel.get("group"), channel.get("name"), channel.get("url")):
            channel["_adult_filtered"] = True
            continue
        channel["group"] = classify_group(
            channel["name"], channel.get("group", ""), channel.get("tvg_id", ""), channel.get("url", "")
        )

    passed = [c for c in passed if not c.get("_adult_filtered")]
    deduped = dedupe_by_url(passed)
    primary, backups = split_primary_and_backups(deduped)
    # Ưu tiên kênh Việt trước kênh nước ngoài trong mỗi nhóm; Thiết yếu theo nhóm ưu tiên riêng.
    aggregate_channels = sort_channels(primary + backups)

    all_channels = [c for c in aggregate_channels if c.get("verified_live") or c.get("_soft_pass")]
    android_candidates = [
        c for c in primary + backups
        if c.get("verified_live") and not c.get("_soft_pass")
    ]
    android_candidates.sort(key=channel_quality_key, reverse=True)
    android_channels = sort_channels(android_candidates)
    http_only = [
        c for c in android_channels
        if c["url"].lower().startswith("http://") and c.get("verified_live")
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
                "rejected": per_source_rejected(
                    stats, per_source_pass.get(stats["url"], 0)
                ),
            }
        )

    http_main = sum(1 for c in android_channels if c["url"].lower().startswith("http://"))
    https_main = len(android_channels) - http_main

    log("\nBẢNG 1 — PHÂN TÍCH TỪNG NGUỒN ĐẦU VÀO")
    log(render_table1(source_rows))
    log(
        "Ghi chú: 'Thô' = số kênh thô trong nguồn; 'H/T' = HTTP/HTTPS thô; "
        "'Đạt' = kênh sống cho Android 4.4.4 (một kênh có thể đến từ nhiều nguồn)."
    )

    log("\nBẢNG 2 — LÝ DO BỊ LOẠI Ở TẦNG KÊNH")
    log(render_table2(reasons))

    log("\nKẾT QUẢ")
    log(f"  {OUTPUT_ALL}       : {len(all_channels)} kênh (live + soft-pass, khử trùng)")
    log(f"  {OUTPUT_MAIN} : {len(android_channels)} kênh (HTTP {http_main} / HTTPS {https_main})")
    log(f"  {OUTPUT_HTTP} : {len(http_only)} kênh")

    # ── Ghi file, có cơ chế an toàn ───────────────────────────────────────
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

        log(f"\n20 dòng đầu của {OUTPUT_MAIN}:")
        with open(OUTPUT_MAIN, "r", encoding="utf-8") as handle:
            for idx, line in enumerate(handle):
                if idx >= 20:
                    break
                log("    " + line.rstrip("\n"))

    # ── Gợi ý FALLBACK_SOURCES ────────────────────────────────────────────
    live_sources = [s["url"] for s in source_stats if s["ok"]]
    if live_sources:
        log("\nGỢI Ý FALLBACK_SOURCES (dán vào đầu update.py nếu muốn có lưới an toàn):")
        log("FALLBACK_SOURCES = [")
        for url in live_sources[:20]:
            log(f'    "{url}",')
        log("]")

    # ── GITHUB_STEP_SUMMARY ───────────────────────────────────────────────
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
    summary_parts.append("\n## Bảng 2 — Lý do bị loại\n")
    summary_parts.append(
        md_table(["Lý do", "Số kênh"], [[r, c] for r, c in reasons.most_common()])
        or "| Lý do | Số kênh |\n|---|---|"
    )
    summary_parts.append("\n## Kết quả\n")
    summary_parts.append(f"- `{OUTPUT_ALL}`: **{len(all_channels)}** kênh (live + soft-pass, khử trùng)")
    summary_parts.append(f"- `{OUTPUT_MAIN}`: **{len(android_channels)}** kênh (HTTP {http_main} / HTTPS {https_main})")
    summary_parts.append(f"- `{OUTPUT_HTTP}`: **{len(http_only)}** kênh")
    if soft_passed:
        summary_parts.append(
            f"- Kênh VN thiết yếu giữ lại nhờ soft-pass (không xác minh được từ IP hiện tại): "
            + ", ".join(f"{n} ({r})" for n, r in soft_passed)
        )
    write_step_summary("\n".join(summary_parts) + "\n")

    log("\n✅ Hoàn tất.")
    return 0


def per_source_rejected(stats, passed_count):
    """
    Số kênh của nguồn bị loại ở tầng kênh = số kênh thô trừ số kênh đạt.
    Nếu nguồn không sống, toàn bộ kênh thô (nếu đếm được) coi như bị loại.
    """
    total = stats["total_raw"]
    if total == 0:
        return 0
    return max(total - passed_count, 0)


if __name__ == "__main__":
    sys.exit(main())
