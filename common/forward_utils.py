import re
from typing import Any

# Regex matching board post headers across all board modes and styles:
# e.g.:
# - 🟣 Пост №504200
# - Пост №504198
# - Пост #504198
# - Post No.504198
# - 🔴 <b>/b/</b> | Пост №501389
# - <i>🟣 Анонимный пользователь - 🔴 Пост №502710</i>
# - 🪗 БАЯН ×2\n🟣 Пост №504200
# - 💙💛 Пост №12/500 (OP)
# - ++ СИГНАЛ #504200 ++
# - ⚡ Донесение №504200
# - 🌸 投稿 504200 番
# - レス番 504200
RE_BOARD_POST_HEADER = re.compile(
    r'^[ \t]*'
    r'(?:[🪗 \t]*БАЯН(?:[ \t]*[×x*][ \t]*\d+)?[ \t]*\n[ \t]*)?'
    r'(?:'
    r'</?(?:i|b|code|u|s)>[ \t]*|'
    r'[🟣🔴🟢🔵🟡🟠⚪🏴🌈💩🤮🇺🇦🇷🇺💙💛🌸💥🇵🇱⚡📜🟩🦅🎅🖥️🌑🌒🌓🌔🌝🌙⭐💢☢️\ufe0f][ \t]*|'
    r'Анонимный пользователь[ \t]*[-—–][ \t]*|'
    r'/[a-z0-9_-]+/[ \t]*(?:</?(?:i|b|code|u|s)>[ \t]*)*\|?[ \t]*'
    r')*'
    r'(?:'
    r'Пост[ \t]*[№#N]|'
    r'Post[ \t]*(?:No\.?|[№#N])|'
    r'レス番[ \t]*|'
    r'投稿[ \t]*|'
    r'\+\+[ \t]*СИГНАЛ[ \t]*#|'
    r'Донесение[ \t]*[№#]|'
    r'Депеша[ \t]*[№#]|'
    r'Пакет[ \t]*[№#]|'
    r'Freedom[ \t]+Post[ \t]*[№#]|'
    r'Подарок[ \t]*[№#]|'
    r'Сообщение[ \t]*#|'
    r'Казус[ \t]*[№#]'
    r')[ \t]*'
    r'(\d+(?:/\d+)?(?:[ \t]*\([A-Za-z0-9_]+\))?(?:[ \t]*番)?)'
    r'(?:[ \t]*\+\+)?'
    r'(?:[ \t]*</?(?:i|b|code|u|s)>)*',
    re.IGNORECASE | re.MULTILINE
)

# Regex to detect if text contains a standalone board post header line
RE_BOARD_POST_LINE = re.compile(
    r'(?:^[ \t]*|[ \t]*\n[ \t]*)'
    r'(?:[🪗\s]*БАЯН(?:\s*[×x*]\s*\d+)?[\s\n]*)?'
    r'(?:(?:<i>|<b>|<code>|<u>|<s>)\s*)*'
    r'(?:[🟣🔴🟢🔵🟡🟠⚪🏴🌈💩🤮🇺🇦🇷🇺💙💛🌸💥🇵🇱⚡📜🟩🦅🎅🖥️🌑🌒🌓🌔🌝🌙⭐💢☢️\s]|(?:Анонимный пользователь\s*[-—–]\s*)|(?:/[a-z0-9_-]+/\s*\|?\s*))*'
    r'(?:'
    r'Пост\s*[№#N]|'
    r'Post\s*(?:No\.?|[№#N])|'
    r'レス番\s*|'
    r'投稿\s*|'
    r'\+\+\s*СИГНАЛ\s*#|'
    r'Донесение\s*[№#]|'
    r'Депеша\s*[№#]|'
    r'Пакет\s*[№#]|'
    r'Freedom\s+Post\s*[№#]|'
    r'Подарок\s*[№#]|'
    r'Сообщение\s*#|'
    r'Казус\s*[№#]'
    r')\s*'
    r'(\d+(?:/\d+)?(?:\s*\([A-Za-z0-9_]+\))?(?:\s*番)?)',
    re.IGNORECASE | re.MULTILINE
)


def is_forward_message(message: Any) -> bool:
    """
    Determines if an incoming Telegram message is a forward.
    Supports Telegram Bot API 7.0+ (forward_origin) and legacy fields.
    """
    if message is None:
        return False
    if getattr(message, 'forward_origin', None) is not None:
        return True
    if getattr(message, 'forward_from', None) is not None:
        return True
    if getattr(message, 'forward_from_chat', None) is not None:
        return True
    if getattr(message, 'forward_sender_name', None) is not None:
        return True
    if getattr(message, 'forward_date', None) is not None:
        return True
    return False


def is_forwarded_from_bot(message: Any, bot_instance: Any = None) -> bool:
    """
    Determines if an incoming Telegram message was forwarded from a bot (the board bot,
    an archive channel, or another bot).
    """
    if not is_forward_message(message):
        return False

    bot_id = None
    if bot_instance:
        bot_id = getattr(bot_instance, 'id', None)
    elif getattr(message, 'bot', None):
        bot_id = getattr(message.bot, 'id', None)

    # 1. forward_origin (aiogram 3 / Bot API 7.0+)
    origin = getattr(message, 'forward_origin', None)
    if origin:
        origin_type = getattr(origin, 'type', None)
        if origin_type != 'channel':
            sender_user = getattr(origin, 'sender_user', None)
            if sender_user and not callable(sender_user):
                if getattr(sender_user, 'is_bot', None) is True:
                    return True
                if bot_id and getattr(sender_user, 'id', None) == bot_id:
                    return True
                try:
                    import shared_state
                    s_id = getattr(sender_user, 'id', None)
                    if s_id and s_id in getattr(shared_state, 'GLOBAL_BOTS', {}):
                        return True
                    if hasattr(shared_state, 'BOT_ID') and s_id == shared_state.BOT_ID:
                        return True
                except Exception:
                    pass
                username = getattr(sender_user, 'username', '')
                if isinstance(username, str) and username.lower().endswith('bot'):
                    return True

        sender_chat = getattr(origin, 'sender_chat', None) or getattr(origin, 'chat', None)
        if sender_chat and not callable(sender_chat):
            try:
                import shared_state
                sc_id = getattr(sender_chat, 'id', None)
                if hasattr(shared_state, 'ARCHIVE_CHANNEL_ID') and sc_id == shared_state.ARCHIVE_CHANNEL_ID:
                    return True
            except Exception:
                pass

    # 2. legacy forward_from
    ff = getattr(message, 'forward_from', None)
    if ff and not callable(ff):
        if getattr(ff, 'is_bot', None) is True:
            return True
        if bot_id and getattr(ff, 'id', None) == bot_id:
            return True
        try:
            import shared_state
            ff_id = getattr(ff, 'id', None)
            if ff_id and ff_id in getattr(shared_state, 'GLOBAL_BOTS', {}):
                return True
            if hasattr(shared_state, 'BOT_ID') and ff_id == shared_state.BOT_ID:
                return True
        except Exception:
            pass
        username = getattr(ff, 'username', '')
        if isinstance(username, str) and username.lower().endswith('bot'):
            return True

    # 3. legacy forward_from_chat
    fc = getattr(message, 'forward_from_chat', None)
    if fc and not callable(fc):
        try:
            import shared_state
            fc_id = getattr(fc, 'id', None)
            if hasattr(shared_state, 'ARCHIVE_CHANNEL_ID') and fc_id == shared_state.ARCHIVE_CHANNEL_ID:
                return True
        except Exception:
            pass

    return False


def _mask_code_blocks(text: str) -> str:
    """Replaces content inside <code>...</code> and <pre>...</pre> with whitespace to preserve character indices."""
    def repl(m):
        return ' ' * len(m.group(0))
    return re.sub(r'<(code|pre)\b[^>]*>.*?</\1>', repl, text, flags=re.DOTALL | re.IGNORECASE)


def _has_unclosed_tags(html_str: str) -> bool:
    """Checks whether html_str contains any unclosed HTML tags."""
    tag_pattern = re.compile(r'</?([a-z0-9_-]+)\b[^>]*>', re.IGNORECASE)
    stack = []
    for m in tag_pattern.finditer(html_str):
        full_tag = m.group(0)
        tag_name = m.group(1).lower()
        if full_tag.startswith('</'):
            if stack and stack[-1] == tag_name:
                stack.pop()
        else:
            if not full_tag.endswith('/>'):
                stack.append(tag_name)
    return len(stack) > 0


def contains_board_post_header(text: str) -> bool:
    """
    Checks whether text contains a board post header (e.g. '🟣 Пост №504200' or 'Post No.12345').
    Code blocks (<code> and <pre>) are masked to avoid false positives on system footers or inline code.
    """
    if not text or not isinstance(text, str):
        return False
    masked = _mask_code_blocks(text)
    return bool(RE_BOARD_POST_HEADER.search(masked))


def extract_board_post_number(text: str) -> int | None:
    """
    Extracts the integer post number from the first board post header found in text.
    """
    if not text or not isinstance(text, str):
        return None
    masked = _mask_code_blocks(text)
    match = RE_BOARD_POST_HEADER.search(masked)
    if not match:
        return None
    raw_num = match.group(1)
    if not raw_num:
        return None
    # If thread format "12/500", take first number
    digits = re.match(r'^(\d+)', raw_num.strip())
    if digits:
        try:
            return int(digits.group(1))
        except ValueError:
            return None
    return None


def _clean_nested_blockquotes(text: str) -> str:
    """
    Replaces existing blockquotes inside text to prevent invalid nested blockquotes in Telegram HTML.
    Converts <blockquote>inner</blockquote> to <i>«inner»</i>.
    """
    if not text:
        return ""
    # Replace open tags
    text = re.sub(r'<blockquote\b[^>]*>', '<i>«', text, flags=re.IGNORECASE)
    # Replace close tags
    text = re.sub(r'</blockquote>', '»</i>', text, flags=re.IGNORECASE)
    return text


def _is_single_outer_blockquote(stripped: str) -> bool:
    """Returns True only if stripped starts with <blockquote> whose matching </blockquote> is at the very end."""
    if not re.match(r'^<blockquote\b[^>]*>', stripped, flags=re.IGNORECASE):
        return False
    if not re.search(r'</blockquote>$', stripped, flags=re.IGNORECASE):
        return False
    depth = 0
    for m in re.finditer(r'<(/?)blockquote\b[^>]*>', stripped, flags=re.IGNORECASE):
        if m.group(1):
            depth -= 1
            if depth == 0 and m.end() != len(stripped):
                return False
        else:
            depth += 1
    return depth == 0


def format_forwarded_quote(text: str, is_forward: bool = False, expandable: bool | None = None) -> str:
    """
    Wraps forwarded text or quoted board posts into native Telegram <blockquote>...</blockquote>.
    
    - If text is already wrapped in <blockquote>...</blockquote>, returns it safely without double-wrapping.
    - If is_forward is True, wraps the sanitized text in <blockquote>.
    - If text contains a board post header, extracts/wraps the board post portion in <blockquote>.
    - Preserves HTML formatting and ensures valid escaping.
    """
    if not text or not isinstance(text, str):
        return ""

    stripped = text.strip()
    if not stripped:
        return text

    # If the text is already entirely wrapped in a single <blockquote>...</blockquote>, do not double-wrap
    if _is_single_outer_blockquote(stripped):
        return text

    # Choose whether to use expandable blockquote based on content length/lines
    if expandable is None:
        line_count = stripped.count('\n') + 1
        expandable = (len(stripped) > 160 or line_count >= 4)

    tag_open = "<blockquote expandable>" if expandable else "<blockquote>"
    tag_close = "</blockquote>"

    # Case 1: Explicit forward message (or starts with board post header)
    if is_forward:
        clean_content = _clean_nested_blockquotes(stripped)
        return f"{tag_open}{clean_content}{tag_close}"

    # Case 2: Contains a board post header in text
    masked = _mask_code_blocks(stripped)
    match = RE_BOARD_POST_HEADER.search(masked)
    if match:
        start_idx = match.start()
        prefix = stripped[:start_idx].rstrip()
        board_content = stripped[start_idx:].strip()

        # If prefix has unclosed HTML tags, do NOT split and inject blockquote to avoid corrupting HTML
        if _has_unclosed_tags(prefix):
            return text

        clean_board_content = _clean_nested_blockquotes(board_content)

        if not prefix:
            return f"{tag_open}{clean_board_content}{tag_close}"
        else:
            return f"{prefix}\n\n{tag_open}{clean_board_content}{tag_close}"

    return text
