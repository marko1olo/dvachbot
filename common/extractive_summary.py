"""
Extractive and Heuristic Summarizer for Dvachbot.
Provides 100% reliable, zero-API fallback summarization for imageboard threads,
chats, and periodic digests when external LLMs fail or hit rate limits.
"""

import re
import html
import random
from collections import Counter, defaultdict
from common.text_utils import clean_html_tags

_CONTENT_TYPE_TOKEN_RE = re.compile(r'\[ContentType\.[A-Z0-9_]+\]', re.IGNORECASE)
_BARE_MEDIA_PLACEHOLDERS = frozenset({
    '[sticker]', '[photo]', '[animation]', '[video]', '[document]',
    '[media_group]', '[voice]', '[video_note]', '[audio]',
})
_ENRICHED_LINE_RE = re.compile(
    r'^(?:#(\d+)\s+)?([^:(]+?)(?:\s*\(([^)]*)\))?\s*:\s*(.*)$'
)
_REPLY_META_RE = re.compile(r'(?:Ответ на|reply to|>>|↪)\s*#?(\d+)', re.IGNORECASE)
_REACTION_META_RE = re.compile(r'([^\w\s#(),↪:]+)\s*(\d*)')
_INLINE_REF_RE = re.compile(r'>>(\d+)')
_LORE_SKIP_PREFIXES = (
    '=== [БЛОК ЛОРА',
    '• Локальные мемы',
)

WAHA_THOUGHTS = [
    "Неведение — величайшее благословение слабого разума.",
    "Каждый шаг без веры — шаг во тьму.",
    "Истинный воин не ищет славы, он ищет исполнения долга.",
    "Жалость к еретику — это предательство человечества.",
    "Не спрашивай, почему ты должен умереть, спрашивай, как тебе умереть за Терру.",
    "Смерть в бою — высочайшая награда для верного.",
    "Пусть ксенос плачет, а еретик сгорает в очищающем огне!",
    "Молитва очищает душу, а болтер очищает плоть.",
    "Император знает, Император видит, Император воздаст.",
    "Сомнение рождает ересь, ересь рождает возмездие."
]

BLAT_INTRO_VARIANTS = [
    "Вечер в хату, босота! Пока вы спали, Кибер-Смотрящий раскидал расклад по понятиям.",
    "Часик в радость, чифир в сладость! Держите свежий воровской прогон по нашей хате.",
    "Зенки протрите, фраера. Смотрящий разобрал ночные малявы и определил кто есть кто.",
    "Расклад по хате готов. Внимательно слушайте базар и мотайте на ус."
]

STOPWORDS_RU = {
    "и", "в", "во", "не", "что", "он", "на", "я", "с", "со", "как", "а", "то", "все",
    "она", "так", "его", "но", "да", "ты", "к", "у", "же", "вы", "за", "бы", "по",
    "только", "ее", "мне", "было", "вот", "от", "меня", "еще", "нет", "о", "из", "ему",
    "теперь", "когда", "даже", "ну", "вдруг", "ли", "если", "уже", "или", "ни", "быть",
    "был", "него", "до", "вас", "нибудь", "опять", "уж", "вам", "ведь", "там", "потом",
    "себя", "ничего", "ей", "может", "они", "тут", "где", "есть", "надо", "ней", "для",
    "мы", "тебя", "их", "чем", "была", "сам", "чтоб", "без", "будто", "чего", "раз",
    "тоже", "себе", "под", "будет", "ж", "тогда", "кто", "этот", "того", "потому",
    "этого", "какой", "совсем", "ним", "здесь", "этом", "один", "почти", "мой", "тем",
    "чтобы", "нее", "сейчас", "были", "куда", "зачем", "всех", "никогда", "можно",
    "при", "наконец", "два", "об", "другой", "хоть", "после", "над", "больше", "тот",
    "через", "эти", "нас", "про", "всего", "них", "какая", "много", "разве", "три",
    "эту", "моя", "впрочем", "хорошо", "свою", "этой", "перед", "иногда", "лучше", "чуть",
    "том", "нельзя", "такой", "им", "более", "всегда", "конечно", "всю", "между",
    "это", "блять", "нах", "нахуй", "похуй", "сука", "ебать", "лол", "кек", "хз", "очень",
    "просто", "вообще", "кстати", "типа", "вроде", "короче"
}


def _parse_reaction_count(meta_text: str | None) -> int:
    """Count total human reactions embedded in line metadata (e.g. '↪#123, 👍4 💩2')."""
    if not meta_text:
        return 0
    # Strip reply marker fragments first so post numbers are never counted as reactions
    cleaned = _REPLY_META_RE.sub(' ', meta_text)
    cleaned = re.sub(r'[#,()]+', ' ', cleaned)
    total = 0
    for m in _REACTION_META_RE.finditer(cleaned):
        sym = (m.group(1) or '').strip()
        num_str = (m.group(2) or '').strip()
        if not sym or sym in ('↪', '-', '—', '–', '.', '/', '|'):
            continue
        # Require non-ASCII emoji/symbol character to avoid counting punctuation
        if not any(ord(ch) > 127 for ch in sym):
            continue
        if num_str.isdecimal():
            total += int(num_str)
        else:
            total += 1
    return total


def _parse_dump_lines(text_dump: str) -> list[dict]:
    """Parse unstructured or enriched imageboard/chat dump into structured post objects."""
    posts = []
    lines = text_dump.strip().split("\n")

    current_author = "Анон"
    in_lore_block = False

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            in_lore_block = False
            continue
        if any(line.startswith(pfx) for pfx in _LORE_SKIP_PREFIXES):
            in_lore_block = True
            continue
        if in_lore_block and line.startswith('• '):
            continue
        in_lore_block = False

        post_num = None
        current_reply = None
        reaction_count = 0

        m = _ENRICHED_LINE_RE.match(line)
        if m:
            if m.group(1):
                try:
                    post_num = int(m.group(1))
                except ValueError:
                    post_num = None
            current_author = m.group(2).strip()
            meta = m.group(3) or ""
            if meta:
                rm = _REPLY_META_RE.search(meta)
                if rm:
                    current_reply = rm.group(1)
                reaction_count = _parse_reaction_count(meta)
            content = m.group(4).strip()
        else:
            content = line

        clean_text = clean_html_tags(content).strip()
        clean_text = _CONTENT_TYPE_TOKEN_RE.sub('', clean_text).strip()
        clean_text = re.sub(r'\s{2,}', ' ', clean_text)
        # Filter out noisy placeholders and sticker tags
        clean_lower = clean_text.lower()
        if clean_lower in _BARE_MEDIA_PLACEHOLDERS:
            continue
        if len(clean_text) < 4:
            continue

        posts.append({
            "post_num": post_num,
            "author": current_author or "Анон",
            "reply_to": current_reply,
            "reaction_count": reaction_count,
            "text": clean_text,
            "raw": line
        })

    return posts


def _build_reply_counts(posts: list[dict]) -> Counter:
    """Count inbound replies per post_num using both header reply edges and inline >>refs."""
    counts: Counter = Counter()
    for p in posts:
        seen_targets: set[str] = set()
        if p.get("reply_to"):
            seen_targets.add(str(p["reply_to"]))
        for ref in _INLINE_REF_RE.findall(p.get("text", "")):
            seen_targets.add(str(ref))
        for tgt in seen_targets:
            counts[tgt] += 1
    return counts


def _score_post(post: dict, reply_counts: Counter) -> float:
    """Score post spiciness by human reactions + reply count, NOT raw wall-of-text length."""
    pnum = post.get("post_num")
    r_cnt = reply_counts.get(str(pnum), 0) if pnum is not None else 0
    rx_cnt = int(post.get("reaction_count") or 0)
    text = post.get("text") or ""
    clean_body = re.sub(r'>>\d+', '', text).strip()
    tlen = len(clean_body)
    if tlen < 12:
        len_bonus = 0.0
    elif tlen <= 280:
        len_bonus = 0.8
    elif tlen <= 500:
        len_bonus = 0.3
    else:
        len_bonus = -1.0  # penalize spam walls / copypastas
    voice_bonus = 0.5 if ("[Голосовое:" in text or "[Кружочек:" in text) else 0.0
    return (rx_cnt * 3.0) + (r_cnt * 2.5) + voice_bonus + len_bonus


def _extract_reply_subtrees(posts: list[dict], reply_counts: Counter) -> list[list[int]]:
    """Cluster posts into connected reply-to drama subtrees ordered by total heat."""
    pnum_to_idx: dict[str, int] = {}
    for idx, p in enumerate(posts):
        if p.get("post_num") is not None:
            pnum_to_idx[str(p["post_num"])] = idx

    parent: list[int] = list(range(len(posts)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for idx, p in enumerate(posts):
        rt = p.get("reply_to")
        if rt and str(rt) in pnum_to_idx:
            union(idx, pnum_to_idx[str(rt)])
        for ref in _INLINE_REF_RE.findall(p.get("text", "")):
            if str(ref) in pnum_to_idx:
                union(idx, pnum_to_idx[str(ref)])

    groups: dict[int, list[int]] = defaultdict(list)
    for idx in range(len(posts)):
        groups[find(idx)].append(idx)

    subtrees = [idxs for idxs in groups.values() if len(idxs) >= 2]
    subtrees.sort(
        key=lambda idxs: (
            sum(_score_post(posts[i], reply_counts) for i in idxs) + len(idxs) * 1.5,
            len(idxs),
        ),
        reverse=True,
    )
    return subtrees


def _extract_key_topics(posts: list[dict], max_topics: int = 5, reply_counts: Counter | None = None) -> list[dict]:
    """Cluster posts by reply-to drama subtrees first, then keyword frequency ranked by heat."""
    if not posts:
        return []
    rc = reply_counts if reply_counts is not None else _build_reply_counts(posts)

    topics: list[dict] = []
    used_posts: set[int] = set()

    # 1. Biggest reply-to drama subtrees first
    for subtree_idxs in _extract_reply_subtrees(posts, rc):
        if len(topics) >= max_topics:
            break
        best_idx = max(subtree_idxs, key=lambda i: _score_post(posts[i], rc))
        best_post = posts[best_idx]
        # Extract representative keyword from the subtree text
        sub_words: Counter = Counter()
        for i in subtree_idxs:
            for w in re.findall(r'[A-Za-zА-Яа-яЁё0-9_-]{3,}', posts[i]["text"].lower()):
                if w not in STOPWORDS_RU and not w.isdigit():
                    sub_words[w] += 1
        if sub_words:
            kw = sub_words.most_common(1)[0][0].capitalize()
        elif best_post.get("post_num") is not None:
            kw = f"Тред #{best_post['post_num']}"
        else:
            kw = re.sub(r'>>\d+', '', best_post["text"]).strip()[:25] + "..."
        topics.append({
            "keyword": kw,
            "post": best_post,
            "count": len(subtree_idxs),
            "is_subtree": True,
            "score": sum(_score_post(posts[i], rc) for i in subtree_idxs),
        })
        used_posts.update(subtree_idxs)

    # 2. Keyword clusters across remaining posts
    if len(topics) < max_topics:
        word_freq: Counter = Counter()
        for i, p in enumerate(posts):
            if i in used_posts:
                continue
            words = re.findall(r'[A-Za-zА-Яа-яЁё0-9_-]{3,}', p["text"].lower())
            for w in words:
                if w not in STOPWORDS_RU and not w.isdigit():
                    word_freq[w] += 1

        for kw, _ in word_freq.most_common(15):
            matching_idxs = [
                i for i, p in enumerate(posts)
                if i not in used_posts and kw in p["text"].lower()
            ]
            if matching_idxs:
                best_idx = max(matching_idxs, key=lambda i: _score_post(posts[i], rc))
                used_posts.add(best_idx)
                topics.append({
                    "keyword": kw.capitalize(),
                    "post": posts[best_idx],
                    "count": len(matching_idxs),
                    "is_subtree": False,
                    "score": _score_post(posts[best_idx], rc),
                })
                if len(topics) >= max_topics:
                    break

    # 3. Fill remaining slots by highest heat score
    if len(topics) < max_topics:
        remaining = sorted(
            [i for i in range(len(posts)) if i not in used_posts],
            key=lambda i: _score_post(posts[i], rc),
            reverse=True,
        )
        for idx in remaining:
            p = posts[idx]
            clean_sub = re.sub(r'>>\d+', '', p["text"]).strip()
            if len(clean_sub) >= 20:
                topics.append({
                    "keyword": clean_sub[:25] + "...",
                    "post": p,
                    "count": 1,
                    "is_subtree": False,
                    "score": _score_post(p, rc),
                })
            if len(topics) >= max_topics:
                break

    return topics


def generate_extractive_summary(
    text_dump: str,
    prompt: str = "",
    lang: str = "ru",
    paragraph_count: int = 4,
    board_id: str = "b",
    context_name: str = "",
    include_header: bool = True,
) -> str:
    """
    Generate a rich, cohesive, styled summary directly from the text dump.
    Never fails, immune to rate limits, censorship, or upstream network failures.
    Set include_header=False when caller supplies its own single header wrapper.
    """
    posts = _parse_dump_lines(text_dump)
    if not posts:
        if not include_header:
            if lang == 'en':
                return "No active discussion was recorded in this window."
            elif lang == 'jp':
                return "この期間に目立った投稿はありませんでした。"
            return "За последнее время активных обсуждений зафиксировано не было."
        if lang == 'en':
            return "📝 <b>Board Summary:</b> No active discussion was recorded in this window."
        elif lang == 'jp':
            return "📝 <b>スレ要約:</b> この期間に目立った投稿はありませんでした。"
        return "☕️ <b>Сводка палаты:</b> За последнее время активных обсуждений зафиксировано не было."

    # Style detection from prompt with strict word boundaries to avoid substring collisions (e.g. 'ордо' in 'бордовый')
    prompt_lower = (prompt or "").lower()
    is_warhammer = bool(re.search(r'\b(вархаммер|wh40k|ордо\s+(?:маллеус|еретикус)|инквизиц\w*|омнисси\w*|адептус|маллеус|еретик\w*)\b', prompt_lower))
    is_blat = bool(re.search(r'\b(воровск\w*|поняти\w*|хат\w*|смотрящ\w*|маляв\w*|прогон\w*|босот\w*|ауе)\b', prompt_lower))

    author_counts = Counter(p["author"] for p in posts)
    top_authors = [auth for auth, _ in author_counts.most_common(5)]

    reply_counts = _build_reply_counts(posts)

    # Best quotes scored by human reactions + reply count (not raw spam length!)
    non_trivial_posts = [p for p in posts if len(p["text"]) > 15 and not p["text"].startswith('/')]
    spicy_quotes = sorted(
        non_trivial_posts or posts,
        key=lambda p: _score_post(p, reply_counts),
        reverse=True,
    )
    highlight_quote = spicy_quotes[0] if spicy_quotes else posts[0]
    secondary_quote = spicy_quotes[1] if len(spicy_quotes) > 1 else None

    # Topics clustered by reply-to drama subtrees first, then keywords
    topics = _extract_key_topics(posts, max_topics=max(3, min(7, paragraph_count)), reply_counts=reply_counts)

    if is_warhammer:
        return _format_warhammer_summary(board_id, posts, topics, highlight_quote, secondary_quote, top_authors, paragraph_count, include_header=include_header)
    elif is_blat:
        return _format_blat_summary(board_id, posts, topics, highlight_quote, secondary_quote, author_counts, paragraph_count, include_header=include_header)
    elif lang == 'en':
        return _format_en_summary(board_id, posts, topics, highlight_quote, paragraph_count, include_header=include_header)
    elif lang == 'jp':
        return _format_jp_summary(board_id, posts, topics, highlight_quote, paragraph_count, include_header=include_header)
    else:
        return _format_classic_summary(board_id, posts, topics, highlight_quote, secondary_quote, author_counts, paragraph_count, context_name, include_header=include_header)


def _format_warhammer_summary(board_id: str, posts: list, topics: list, quote: dict, sec_quote: dict | None, top_authors: list, paragraph_count: int, include_header: bool = True) -> str:
    paragraphs = []

    # 1. Header & Astro-vibe
    if include_header:
        p1 = (
            f"⚙️ <b>СВЯЩЕННОЕ ВОКС-ДОСЬЕ СЕКТОРА /{board_id}/</b> ⚙️\n\n"
            f"Слуги Императора! Священный инквизиционный сервитор обработал астропатические перехваты сектора /{board_id}/. "
            f"Уровень варп-возмущений и ментальной скверны за контрольный интервал оценен как критический, "
            f"однако рубежи Терры удерживаются несокрушимой волей верных."
        )
        paragraphs.append(p1)

    # 2. Key nodes of heresy and debate
    p2 = "📜 <b>Вскрытые узлы ереси и инфо-активности:</b>\n"
    for i, t in enumerate(topics[:4], 1):
        clean_snippet = html.escape(re.sub(r'>>\d+', '', t["post"]["text"]).strip())
        if len(clean_snippet) > 130:
            clean_snippet = clean_snippet[:127] + "..."
        p2 += f"• <b>Узел #{i} [{html.escape(t['post']['author'])}]:</b> <i>«{clean_snippet}»</i>\n"
    paragraphs.append(p2.strip())

    # 3. Dossier on subjects
    suspects_lines = []
    for auth in top_authors[:3]:
        status = random.choice([
            "Класс Угрозы: Еретик-вольнодумец",
            "Статус: Верный гвардеец Империума",
            "Статус: Подозрение в псайкерской мутации",
            "Класс Угрозы: Сервитор-болтун"
        ])
        suspects_lines.append(f"• <b>{html.escape(auth)}</b> ({status}) — отмечен в основных протоколах дознания.")
    p3 = "🔰 <b>Досье подозреваемых и аколитов сектора:</b>\n" + "\n".join(suspects_lines)
    paragraphs.append(p3)

    # 4. Intercept quote
    q_author = html.escape(quote["author"])
    q_text = html.escape(re.sub(r'>>\d+', '', quote["text"]).strip())
    p4 = (
        f"🎙 <b>Главный вокс-перехват дня:</b>\n"
        f"<i>«{q_text[:240]}»</i>\n"
        f"— <code>{q_author}</code>"
    )
    paragraphs.append(p4)

    # 5. Thought of the day & Verdict
    thought = random.choice(WAHA_THOUGHTS)
    p5 = (
        f"📖 <b>Мысль Дня:</b> <i>«{thought}»</i>\n\n"
        f"📊 <b>Анализ вокс-эфира:</b> Проверено депеш: {len(posts)}. Очагов ереси локализовано: {len(topics)}.\n"
        f"⚡️ <b>Приговор Инквизиции:</b> Экстерминатус временно отложен. Личному составу продолжать несение службы!\n"
        f"<i>Хвала Омниссии и Бессмертному Повелителю Человечества!</i>"
    )
    paragraphs.append(p5)

    return "\n\n".join(paragraphs[:max(3, paragraph_count)])


def _format_blat_summary(board_id: str, posts: list, topics: list, quote: dict, sec_quote: dict | None, author_counts: Counter, paragraph_count: int, include_header: bool = True) -> str:
    paragraphs = []

    # 1. Intro
    if include_header:
        intro = random.choice(BLAT_INTRO_VARIANTS)
        p1 = f"♠️ <b>ВОРОВСКОЙ ПРОГОН ИЗ КИБЕР-ХАТЫ</b> ♠️\n\n{intro}"
        paragraphs.append(p1)

    # 2. Main chatter and moves
    p2 = "🔥 <b>О чем гудела хата и какие были терки:</b>\n"
    for i, t in enumerate(topics[:4], 1):
        clean_snippet = html.escape(re.sub(r'>>\d+', '', t["post"]["text"]).strip())
        if len(clean_snippet) > 130:
            clean_snippet = clean_snippet[:127] + "..."
        p2 += f"• <b>Замес #{i} ({html.escape(t['post']['author'])}):</b> <i>«{clean_snippet}»</i>\n"
    paragraphs.append(p2.strip())

    # 3. Crowd breakdown
    p3 = (
        f"👁 <b>Расклад по пассажирам:</b>\n"
        f"Всего в хате сегодня отметилось <b>{len(author_counts)}</b> душ, накидали суммарно <b>{len(posts)}</b> маляв. "
        f"Самые говорливые бродяги держали рамсы по понятиям, гнилых стукачей вовремя приструнили."
    )
    paragraphs.append(p3)

    # 4. Spiciest quote
    q_author = html.escape(quote["author"])
    q_text = html.escape(re.sub(r'>>\d+', '', quote["text"]).strip())
    p4 = (
        f"📌 <b>Малява дня из общака:</b>\n"
        f"<i>«{q_text[:240]}»</i>\n"
        f"— <b>{q_author}</b>"
    )
    paragraphs.append(p4)

    # 5. Signet
    p5 = (
        "♠️ <b>Вердикт Смотрящего:</b> Хата живет, общак полон, масть держится ровно.\n\n"
        "<i>Жизнь ворам, хуй мусорам! АУЕ!</i>"
    )
    paragraphs.append(p5)

    return "\n\n".join(paragraphs[:max(3, paragraph_count)])


def _format_classic_summary(board_id: str, posts: list, topics: list, quote: dict, sec_quote: dict | None, author_counts: Counter, paragraph_count: int, context_name: str, include_header: bool = True) -> str:
    paragraphs = []

    # 1. Header
    if include_header:
        title = f"/{board_id}/" if not context_name else context_name
        p1 = (
            f"☕️ <b>АВТО-САММАРИ И СВОДКА ПАЛАТЫ ({title})</b> ☕️\n\n"
            f"<i>Сводка ключевых обсуждений, холиваров и активности за прошедший интервал:</i>"
        )
        paragraphs.append(p1)

    # 2. Main topics
    p2 = "🔥 <b>Главные темы и горячие обсуждения:</b>\n"
    for i, t in enumerate(topics[:5], 1):
        clean_snippet = html.escape(re.sub(r'>>\d+', '', t["post"]["text"]).strip())
        if len(clean_snippet) > 140:
            clean_snippet = clean_snippet[:137] + "..."
        p2 += f"• <b>{html.escape(t['post']['author'])}:</b> <i>«{clean_snippet}»</i>\n"
    paragraphs.append(p2.strip())

    # 3. Secondary topics / quotes if long summary requested
    if paragraph_count >= 4 and sec_quote:
        sq_auth = html.escape(sec_quote["author"])
        sq_text = html.escape(re.sub(r'>>\d+', '', sec_quote["text"]).strip())
        p3 = (
            f"💡 <b>Заметная мысль из тредов:</b>\n"
            f"<i>«{sq_text[:200]}»</i> — <b>{sq_auth}</b>"
        )
        paragraphs.append(p3)

    # 4. Quote of the day
    q_author = html.escape(quote["author"])
    q_text = html.escape(re.sub(r'>>\d+', '', quote["text"]).strip())
    p4 = (
        f"💬 <b>Цитата палаты:</b>\n"
        f"<i>«{q_text[:250]}»</i>\n"
        f"— <b>{q_author}</b>"
    )
    paragraphs.append(p4)

    # 5. Stats
    p5 = (
        f"📊 <b>Статистика движухи:</b> обработано сообщений: <b>{len(posts)}</b>, уникальных анонов: <b>{len(author_counts)}</b>.\n"
        f"🚀 <i>Деградация продолжается в штатном режиме!</i>"
    )
    paragraphs.append(p5)

    return "\n\n".join(paragraphs[:max(3, paragraph_count)])


def _format_en_summary(board_id: str, posts: list, topics: list, quote: dict, paragraph_count: int, include_header: bool = True) -> str:
    paragraphs = []
    if include_header:
        paragraphs.append(
            f"📝 <b>BOARD DIGEST (/{board_id}/)</b>\n\n"
            f"<i>A breakdown of recent discussions, bantz, and highlights:</i>"
        )

    p2 = "🔥 <b>Key Discussions:</b>\n"
    for i, t in enumerate(topics[:4], 1):
        clean_snippet = html.escape(re.sub(r'>>\d+', '', t["post"]["text"]).strip())
        if len(clean_snippet) > 130:
            clean_snippet = clean_snippet[:127] + "..."
        p2 += f"• <b>{html.escape(t['post']['author'])}:</b> <i>\"{clean_snippet}\"</i>\n"
    paragraphs.append(p2.strip())

    q_author = html.escape(quote["author"])
    q_text = html.escape(re.sub(r'>>\d+', '', quote["text"]).strip())
    paragraphs.append(
        f"💬 <b>Highlight of the Session:</b>\n"
        f"<i>\"{q_text[:220]}\"</i> — <b>{q_author}</b>"
    )

    paragraphs.append(
        f"📊 <b>Activity Stats:</b> Analyzed <b>{len(posts)}</b> posts. Status: Chaotic neutral."
    )
    return "\n\n".join(paragraphs[:max(3, paragraph_count)])


def _format_jp_summary(board_id: str, posts: list, topics: list, quote: dict, paragraph_count: int, include_header: bool = True) -> str:
    paragraphs = []
    if include_header:
        paragraphs.append(
            f"📝 <b>スレダイジェスト (/{board_id}/)</b>\n\n"
            f"<i>最近の話題と注目のレスまとめ:</i>"
        )

    p2 = "🔥 <b>主な話題:</b>\n"
    for i, t in enumerate(topics[:4], 1):
        clean_snippet = html.escape(re.sub(r'>>\d+', '', t["post"]["text"]).strip())
        if len(clean_snippet) > 100:
            clean_snippet = clean_snippet[:97] + "..."
        p2 += f"• <b>{html.escape(t['post']['author'])}:</b> <i>「{clean_snippet}」</i>\n"
    paragraphs.append(p2.strip())

    q_author = html.escape(quote["author"])
    q_text = html.escape(re.sub(r'>>\d+', '', quote["text"]).strip())
    paragraphs.append(
        f"💬 <b>注目のレス:</b>\n"
        f"<i>「{q_text[:180]}」</i> — <b>{q_author}</b>"
    )

    paragraphs.append(
        f"📊 <b>統計:</b> 合計 <b>{len(posts)}</b> レス解析済み。"
    )
    return "\n\n".join(paragraphs[:max(3, paragraph_count)])
