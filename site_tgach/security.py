import hashlib
import secrets
import time
import logging
import random
import os
import hmac
import ipaddress
import socket
import re
from urllib.parse import parse_qsl, urlparse

logger = logging.getLogger("security")

# --- Service & RFC Path Whitelists (RFC 5785, RFC 8615, robots.txt, sitemaps) ---
# MUST NEVER trigger bot traps or IP penalties under any circumstances!
WHITELISTED_WELL_KNOWN = {
    r"^/\.well-known/(apple-app-site-association|assetlinks\.json|security\.txt)",
    r"^/robots\.txt$",
    r"^/sitemap\.xml$",
}

LEGITIMATE_CRAWLER_USER_AGENTS = (
    "googlebot",
    "google-inspectiontool",
    "yandexbot",
    "yandexmobilebot",
    "yandexaccessibilitybot",
    "yandeximages",
    "yandexmetrika",
    "applebot",
    "bingbot",
    "bingpreview",
    "duckduckbot",
    "baiduspider",
    "slurp",
    "coccocbot",
    "mail.ru_bot",
    "facebookexternalhit",
    "telegrambot",
    "twitterbot",
    "discordbot",
)

_COMPILED_WELL_KNOWN = [
    re.compile(p, re.IGNORECASE) for p in WHITELISTED_WELL_KNOWN
]

def is_whitelisted_well_known(path: str) -> bool:
    """Checks if the given path is an RFC-standard or legitimate service path.

    Paths matching WHITELISTED_WELL_KNOWN must NEVER trigger bot-traps or IP penalties
    under any circumstances.
    """
    if not path or not isinstance(path, str):
        return False
    clean_path = path.split("?")[0].strip()
    return any(p.search(clean_path) for p in _COMPILED_WELL_KNOWN)

def is_legitimate_crawler(user_agent: str | None) -> bool:
    """Checks if the User-Agent belongs to a legitimate search crawler or bot."""
    if not user_agent or not isinstance(user_agent, str):
        return False
    ua_lower = user_agent.lower()
    return any(crawler in ua_lower for crawler in LEGITIMATE_CRAWLER_USER_AGENTS)

MALICIOUS_SCANNER_PATTERNS = [
    # System & Configs
    "/.env",
    "/.git",
    "/.ssh",
    "/.bash",
    "/.profile",
    "/.history",
    "/.aws",
    "/.rhosts",
    "/.sh_history",
    "/.wget",
    "/.htpasswd",
    "/.htaccess",
    "/.ds_store",
    "/.bak",
    "/.old",
    "/.save",
    "/.log",
    "/.conf",
    "/.sql",
    "/goform",
    "/hello.world",
    "/mcp",
    "/sse",
    # CMS & Frameworks
    "/wp-",
    "/wp/",
    "/xmlrpc",
    "/wlwmanifest",
    "/bitrix",
    "/joomla",
    "/drupal",
    "/laravel",
    "/symfony",
    "/storage/logs",
    "/vendor",
    "/composer",
    "/ajax",
    # Admin Panels & DBs
    "/admin",
    "/phpmyadmin",
    "/setup",
    "/config",
    "/backup",
    "/dump",
    "/db.sql",
    "/console",
    "/shell",
    "/root",
    "/eval",
    "/invoker",
    "/actuator",
    "/api/v1",
    "/dashboard",
    "/cpanel",
    "/whm",
    "/sql",
    "/install",
    "/+CSCOL+/",
    "/+CSCOL+",
    "/+CSCOE+/",
    "/+CSCOE+",
    # Scanners
    "/autodiscover",
    "/owa",
    "/exchange",
    "/ecp",
    "/_catalogs",
    "/_vti",
    "/hnap1",
    "/nmap",
    "/evox",
    "/sdk",
    "/phpunit",
    "/cgi-bin",
    "/~",
    "/_",
    "/1.bak",
    "/0.bak",
    "/a.bak",
    "/12.bak",
    "/config.json",
    "/config.php",
    "/onfig.js",
]

MALICIOUS_SCANNER_EXTENSIONS = (
    ".php",
    ".asp",
    ".aspx",
    ".jsp",
    ".cgi",
    ".sh",
    ".sql",
    ".bak",
    ".old",
    ".save",
    ".log",
    ".rar",
    ".zip",
    ".7z",
    ".env",
    ".ini",
)

_MALICIOUS_DOTFILE_PREFIXES = (
    ".env",
    ".git",
    ".ssh",
    ".bash",
    ".profile",
    ".history",
    ".aws",
    ".rhosts",
    ".sh_history",
    ".wget",
    ".htpasswd",
    ".htaccess",
    ".ds_store",
    ".bak",
    ".old",
    ".save",
    ".log",
    ".conf",
    ".sql",
)

_MALICIOUS_MULTI_PREFIXES = (
    "/storage/logs",
    "/api/v1",
    "/+cscol+",
    "/+cscoe+",
)

_MALICIOUS_ROOT_SEGMENTS = {
    "goform",
    "hello.world",
    "mcp",
    "sse",
    "wp",
    "xmlrpc",
    "wlwmanifest",
    "bitrix",
    "joomla",
    "drupal",
    "laravel",
    "symfony",
    "vendor",
    "composer",
    "ajax",
    "admin",
    "phpmyadmin",
    "setup",
    "config",
    "backup",
    "dump",
    "db.sql",
    "console",
    "shell",
    "root",
    "eval",
    "invoker",
    "actuator",
    "dashboard",
    "cpanel",
    "whm",
    "sql",
    "install",
    "+cscol+",
    "+cscoe+",
    "autodiscover",
    "owa",
    "exchange",
    "ecp",
    "_catalogs",
    "hnap1",
    "nmap",
    "evox",
    "sdk",
    "phpunit",
    "cgi-bin",
    "1.bak",
    "0.bak",
    "a.bak",
    "12.bak",
    "config.json",
    "config.php",
    "onfig.js",
}

_MALICIOUS_ANY_SEGMENTS = {
    "phpmyadmin",
    "xmlrpc",
    "wlwmanifest",
    "autodiscover",
    "phpunit",
    "cgi-bin",
    "hnap1",
    "goform",
    "invoker",
    "actuator",
    "cpanel",
    "whm",
    "+cscol+",
    "+cscoe+",
    "_catalogs",
    "db.sql",
}

_MALICIOUS_WP_SEGMENTS = {
    "wp-admin",
    "wp-login",
    "wp-content",
    "wp-includes",
    "wp-config",
    "wp-json",
}

def should_trap_bot(path: str, user_agent: str | None = None) -> bool:
    """Determines whether a 404 path constitutes a malicious scanner that should trigger an auto-trap.

    CRITICAL INVARIANTS:
    1. RFC service paths (WHITELISTED_WELL_KNOWN) must NEVER trigger a bot-trap.
    2. Legitimate crawlers (Googlebot, Applebot, YandexBot) browsing ordinary 404s must NEVER trigger a bot-trap.
    3. Explicit malicious paths (/.git, /.env, /admin, /phpmyadmin) DO trigger traps even if claiming a crawler UA.
    """
    if not path or not isinstance(path, str):
        return False

    clean_path = path.split("?")[0].split("#")[0].strip().lower()
    if not clean_path:
        return False
    if not clean_path.startswith("/"):
        clean_path = "/" + clean_path.lstrip("/")
    clean_path = re.sub(r"/{2,}", "/", clean_path)

    # Rule 1: RFC-standard / well-known paths are NEVER trapped under any circumstances
    if is_whitelisted_well_known(clean_path):
        return False

    # Rule 2: Static assets or media files never trap
    is_safe_asset = (
        clean_path.endswith((
            ".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".webm", ".mov",
            ".mkv", ".css", ".js", ".map", ".ico", ".svg", ".woff", ".woff2",
            ".ttf", ".json", ".html",
        ))
        or "/res/" in clean_path
        or "/img/" in clean_path
        or "/files/" in clean_path
        or "/static/" in clean_path
    )
    if is_safe_asset:
        return False

    # Rule 3: Malicious scanner detection using exact, prefix, and segment matching
    segments = [seg for seg in clean_path.split("/") if seg]
    first_seg = segments[0] if segments else ""

    is_malicious = False
    if clean_path.endswith(MALICIOUS_SCANNER_EXTENSIONS):
        is_malicious = True
    elif any(
        clean_path == prefix or clean_path.startswith(prefix + "/")
        for prefix in _MALICIOUS_MULTI_PREFIXES
    ):
        is_malicious = True
    elif clean_path.startswith(("/_", "/~", "/api/v", "/wp-")):
        is_malicious = True
    elif first_seg.startswith(".") and first_seg != ".well-known":
        is_malicious = True
    elif first_seg in _MALICIOUS_ROOT_SEGMENTS:
        is_malicious = True
    elif any(
        seg.startswith(_MALICIOUS_DOTFILE_PREFIXES)
        for seg in segments
    ):
        is_malicious = True
    elif first_seg != "tag" and any(
        seg in _MALICIOUS_ANY_SEGMENTS
        or seg in _MALICIOUS_WP_SEGMENTS
        or seg.startswith("_vti")
        for seg in segments
    ):
        is_malicious = True

    # If it's a legitimate crawler requesting a non-malicious URL that 404s, do NOT trap
    if not is_malicious and is_legitimate_crawler(user_agent):
        return False

    return is_malicious

ALLOWED_IMPORT_DOMAINS = {
    "2ch.hk",
    "2ch.life",
    "4chan.org",
    "4channel.org",
    "4cdn.org",
    "dobrochan.net",
    "dobrochan.ru",
    "2chan.net",
    "arhivach.ng",
    "arhivach.top",
}

DISALLOWED_HOSTNAMES = {
    "localhost",
    "metadata.google.internal",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "169.254.170.2",
    "127.0.0.1",
    "::1",
    "[::1]",
}

def _is_ip_safe(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
    ):
        return False
    if hasattr(ip_obj, "ipv4_mapped") and ip_obj.ipv4_mapped:
        mapped = ip_obj.ipv4_mapped
        if (
            mapped.is_loopback
            or mapped.is_private
            or mapped.is_link_local
            or mapped.is_multicast
            or mapped.is_unspecified
            or mapped.is_reserved
        ):
            return False
    return True

def is_safe_url(url: str, allowed_domains: set[str] | None = None) -> bool:
    """Validates that a URL is safe to fetch (protects against SSRF attacks).

    Checks:
    - Scheme must be http or https
    - Hostname must be present and not in known metadata/internal hostnames
    - Ports must be standard web ports (80, 443, 8080, 8443) or omitted
    - Resolved IP addresses must not be private, loopback, link-local (e.g. 169.254.169.254),
      multicast, unspecified, or reserved. Handles IPv4-mapped IPv6 addresses.
    - If allowed_domains is provided, hostname must match or be a subdomain of one of them.
    """
    if not url or not isinstance(url, str):
        return False
    url_clean = url.strip()
    try:
        parsed = urlparse(url_clean)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https"):
            return False
        hostname = (parsed.hostname or "").lower()
        if not hostname:
            return False
        if hostname in DISALLOWED_HOSTNAMES:
            return False
        if parsed.port is not None and parsed.port not in (80, 443, 8080, 8443):
            return False
        if allowed_domains:
            if not any(hostname == d or hostname.endswith("." + d) for d in allowed_domains):
                return False

        # Numeric / Hex representation check (e.g. http://2130706433/ or http://0x7f000001/)
        if hostname.isascii() and hostname.isdecimal():
            try:
                ip_int = int(hostname)
                if 0 <= ip_int <= 0xFFFFFFFF:
                    ip_obj = ipaddress.ip_address(ip_int)
                    if not _is_ip_safe(ip_obj):
                        return False
            except ValueError:
                return False
        elif hostname.startswith("0x"):
            try:
                ip_hex = int(hostname, 16)
                if 0 <= ip_hex <= 0xFFFFFFFF:
                    ip_obj = ipaddress.ip_address(ip_hex)
                    if not _is_ip_safe(ip_obj):
                        return False
            except ValueError:
                return False

        try:
            ip_obj = ipaddress.ip_address(hostname)
            if not _is_ip_safe(ip_obj):
                return False
        except ValueError:
            try:
                addr_info = socket.getaddrinfo(hostname, None)
                for item in addr_info:
                    sockaddr = item[4]
                    ip_str = sockaddr[0]
                    ip_obj = ipaddress.ip_address(ip_str)
                    if not _is_ip_safe(ip_obj):
                        return False
            except (socket.gaierror, socket.herror, ValueError):
                return False
        return True
    except Exception:
        return False

# --- PoW (Защита от спама) ---
POW_CACHE: dict[str, float] = {}
MAX_POW_CACHE_SIZE = 5000 # Лимит для предотвращения утечки памяти
DEFAULT_POW_DIFFICULTY = 4

def generate_challenge_str() -> str:
    """Генерирует строку и чистит кэш."""
    now = time.time()

    # 1. Агрессивная очистка при превышении лимита или по истечении времени
    if len(POW_CACHE) > MAX_POW_CACHE_SIZE or random.random() < 0.1:
        to_del = [k for k, v in list(POW_CACHE.items()) if v < now]
        # Если кэш всё еще переполнен (атака), удаляем самые старые записи (FIFO)
        if len(POW_CACHE) > MAX_POW_CACHE_SIZE:
            keys = list(POW_CACHE.keys())
            to_del.extend(keys[:len(keys) // 5])

        for k in to_del:
            POW_CACHE.pop(k, None)

    challenge = secrets.token_hex(16)
    POW_CACHE[challenge] = now + 600
    return challenge

def get_pow_challenge_data(difficulty: int = DEFAULT_POW_DIFFICULTY) -> dict:
    """
    Возвращает данные для отправки на фронтенд.
    Используется в API /api/pow/challenge.
    """
    challenge = generate_challenge_str()
    return {
        "challenge": challenge,
        "difficulty": difficulty
    }

def cleanup_ddos_history():
    """
    Периодическая полная очистка просроченных IP из истории запросов, банов и PoW кэша.
    Предотвращает утечки памяти при распределенных атаках.
    """
    now = time.time()
    # 1. Prune REQUEST_HISTORY
    expired_history = [ip for ip, data in list(REQUEST_HISTORY.items()) if not data or now - data[1] > RATE_LIMIT_WINDOW * 2]
    for ip in expired_history:
        REQUEST_HISTORY.pop(ip, None)

    # 2. Prune IP_BAN_LIST
    expired_bans = [ip for ip, expiry in list(IP_BAN_LIST.items()) if now >= expiry]
    for ip in expired_bans:
        IP_BAN_LIST.pop(ip, None)

    # 3. Prune POW_CACHE
    expired_pow = [ch for ch, exp in list(POW_CACHE.items()) if now >= exp]
    for ch in expired_pow:
        POW_CACHE.pop(ch, None)

def verify_pow(challenge: str, nonce: str, difficulty: int = DEFAULT_POW_DIFFICULTY) -> bool:
    """Проверяет решение с валидацией срока жизни и защиты от replay-атак."""
    if not isinstance(difficulty, int) or difficulty < 0:
        return False
    if difficulty == 0:
        return True

    # Проверяем типы и наличие челленджа в кэше
    if not challenge or not nonce or not isinstance(challenge, str) or not isinstance(nonce, str):
        return False
    if len(challenge) > 64 or len(nonce) > 64:
        return False

    now = time.time()
    expiry = POW_CACHE.get(challenge)
    if expiry is None:
        return False
    if expiry < now:
        POW_CACHE.pop(challenge, None)
        return False

    target = "0" * difficulty
    text = f"{challenge}{nonce}"
    # Считаем хеш
    res = hashlib.sha256(text.encode("utf-8")).hexdigest()

    if res.startswith(target):
        POW_CACHE.pop(challenge, None)
        return True
    return False

IP_BAN_LIST: dict[str, float] = {}
# REQUEST_HISTORY теперь хранит { ip: [count, window_start_ts] }
REQUEST_HISTORY: dict[str, list] = {}
MAX_HISTORY_SIZE = 10000 # Максимальное кол-во IP в памяти
MAX_BAN_LIST_SIZE = 10000

RATE_LIMIT_WINDOW = 5
MAX_REQUESTS_PER_WINDOW = 200
BAN_TIME = 600

def check_ddos(ip: str) -> bool:
    if not ip or not isinstance(ip, str):
        return False
    ip = ip.strip()
    if not ip:
        return False

    # Канонизируем IP-адрес для предотвращения обхода через разные форматы записи (IPv4/IPv6)
    try:
        ip = str(ipaddress.ip_address(ip))
    except ValueError:
        pass

    now = time.time()

    # 1. Вероятностная очистка старых записей (раз в ~100 вызовов) или при превышении лимита
    if random.random() < 0.01 or len(REQUEST_HISTORY) > MAX_HISTORY_SIZE or len(IP_BAN_LIST) > MAX_BAN_LIST_SIZE:
        # Удаляем все записи истории, где окно времени (5 сек) уже давно истекло
        expired_ips = [k for k, v in list(REQUEST_HISTORY.items()) if now - v[1] > RATE_LIMIT_WINDOW * 2]
        for k in expired_ips:
            REQUEST_HISTORY.pop(k, None)

        # Удаляем все истекшие баны из IP_BAN_LIST
        expired_bans = [k for k, exp in list(IP_BAN_LIST.items()) if now >= exp]
        for k in expired_bans:
            IP_BAN_LIST.pop(k, None)

        # Если всё еще перебор (агрессивный флуд новыми IP), чистим 20% самых старых
        if len(REQUEST_HISTORY) > MAX_HISTORY_SIZE:
            keys = list(REQUEST_HISTORY.keys())
            for k in keys[:len(keys)//5]:
                REQUEST_HISTORY.pop(k, None)

        if len(IP_BAN_LIST) > MAX_BAN_LIST_SIZE:
            b_keys = sorted(IP_BAN_LIST.keys(), key=lambda k: IP_BAN_LIST[k])
            for k in b_keys[:len(b_keys)//5]:
                IP_BAN_LIST.pop(k, None)

    if ip in IP_BAN_LIST:
        if now < IP_BAN_LIST[ip]:
            return True
        IP_BAN_LIST.pop(ip, None)

    record = REQUEST_HISTORY.get(ip)

    if not record or (now - record[1] > RATE_LIMIT_WINDOW):
        REQUEST_HISTORY[ip] = [1, now]
        return False

    record[0] += 1

    if record[0] > MAX_REQUESTS_PER_WINDOW:
        logger.warning(f"🛡️ DDoS DETECTED: Ban IP {ip} for {BAN_TIME}s")
        IP_BAN_LIST[ip] = now + BAN_TIME
        REQUEST_HISTORY.pop(ip, None)
        return True

    return False

def verify_telegram_webapp_data(init_data: str) -> dict | None:
    """Verifies Telegram WebApp initData and returns parsed dict if valid.

    Tries every *_BOT_TOKEN variable found in the environment so that
    multiple bots pointing at the same site all work without extra config.
    """
    # Collect all non-empty *_BOT_TOKEN values (deduplicated, order stable).
    seen: set[str] = set()
    tokens: list[str] = []
    for key, val in os.environ.items():
        if (key == "BOT_TOKEN" or key.endswith("_BOT_TOKEN")) and val and val not in seen:
            seen.add(val)
            tokens.append(val)

    if not tokens:
        logger.error("No BOT_TOKEN or *_BOT_TOKEN variables found in env")
        return None

    try:
        parsed_data = dict(parse_qsl(init_data, keep_blank_values=True))
        if "hash" not in parsed_data:
            return None

        received_hash = parsed_data.pop("hash")

        data_check_string = "\n".join(
            f"{k}={v}" for k, v in sorted(parsed_data.items())
        )

        for bot_token in tokens:
            secret_key = hmac.new(
                b"WebAppData",
                bot_token.encode("utf-8"),
                hashlib.sha256,
            ).digest()

            calculated_hash = hmac.new(
                secret_key,
                data_check_string.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()

            if hmac.compare_digest(calculated_hash, received_hash):
                # Validate freshness to prevent replay attacks (mandatory auth_date, max 24h = 86400s)
                auth_date_str = parsed_data.get("auth_date")
                if not auth_date_str:
                    logger.warning("TMA initData missing auth_date parameter")
                    return None

                try:
                    auth_date = int(auth_date_str)
                    now = int(time.time())
                    # Disallow timestamps older than 86400 seconds or drifting more than 60s into future
                    if (now - auth_date > 86400) or (auth_date > now + 60):
                        logger.warning("TMA initData expired or invalid time: auth_date=%d, now=%d", auth_date, now)
                        return None
                except (ValueError, TypeError):
                    logger.warning("TMA initData invalid auth_date format: %s", auth_date_str)
                    return None
                return parsed_data  # valid — return without "hash" key

        logger.warning("TMA initData hash mismatch against all %d known bot tokens", len(tokens))
        return None

    except Exception as e:
        logger.error("Error verifying TMA auth: %s", e)
        return None
