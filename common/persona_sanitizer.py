# -*- coding: utf-8 -*-
"""
common/persona_sanitizer.py — Deterministic anti-slop, anti-refusal, anti-repeat,
and safety sanitizer shared across all dvachbot AI personas
(ai_manager.py, anchor_bot.py, site_tgach/neuro_poster.py).

Design patterns ported from stomchat's assistant.py / gemini_client.py /
proactive_outreach.py without copying its polite medical tone:
- Strip <think>/<thought>/<reasoning>/<reflection> (including unclosed) & DSML leaks
- Normalize curly apostrophes and catch genuine EN/RU LLM safety refusals (0 leaks to /b/)
- Strip throat-clearing openers, actual prompt/system leaks, stray CJK chars
- No-op slang hook (grammar-breaking 2020s slang swapper disabled)
- Dice-stem similarity anti-repeat detector across recent persona outputs
- Short-message length mirroring hint
- Disabled second-layer safety regex (Google API safety ceiling remains the only floor)
"""
from __future__ import annotations

import re
from typing import Iterable, Sequence

_APOSTROPHE_TRANS = str.maketrans({
    "\u2019": "'",
    "\u2018": "'",
    "\u02bc": "'",
    "\u0060": "'",
})

# ---------------------------------------------------------------------------
# 1. Reasoning / tool-call / markup stripping
# ---------------------------------------------------------------------------
_CLOSED_THINK_RE = re.compile(
    r"<(?:think|reasoning|thought|reflection)\b[^>]*>.*?</(?:think|reasoning|thought|reflection)>",
    re.DOTALL | re.IGNORECASE,
)
_ESCAPED_THINK_RE = re.compile(
    r"&lt;(?:think|reasoning|thought|reflection)\b[^&]*&gt;.*?&lt;/(?:think|reasoning|thought|reflection)&gt;",
    re.DOTALL | re.IGNORECASE,
)
_UNCLOSED_THINK_RE = re.compile(
    r"<(?:think|reasoning|thought|reflection)\b[^>]*>.*$",
    re.DOTALL | re.IGNORECASE,
)
_ORPHAN_THINK_TAG_RE = re.compile(
    r"</?(?:think|reasoning|thought|reflection)\b[^>]*>",
    re.IGNORECASE,
)
_DSML_LEAK_RE = re.compile(r"<[｜|]DSML[｜|].*$", re.DOTALL | re.IGNORECASE)


def strip_reasoning_and_markup(raw: str | None) -> str:
    """Removes hidden CoT tags (closed, escaped, unclosed), DSML leaks, and orphan markers."""
    if not raw or not isinstance(raw, str):
        return ""
    s = raw.strip()
    s = _CLOSED_THINK_RE.sub("", s)
    s = _ESCAPED_THINK_RE.sub("", s)
    s = _UNCLOSED_THINK_RE.sub("", s)
    s = _ORPHAN_THINK_TAG_RE.sub("", s)
    s = _DSML_LEAK_RE.sub("", s)
    return s.strip()


# ---------------------------------------------------------------------------
# 2. LLM refusal detection (EN + RU, curly-apostrophe safe)
# ---------------------------------------------------------------------------
REFUSAL_SUBSTRINGS: tuple[str, ...] = (
    # English genuine LLM service refusals & persona-prompt exposure
    "i'm sorry, but i can't",
    "i'm sorry, but i cannot",
    "i'm sorry, i can't",
    "i'm sorry, i cannot",
    "i am sorry, but i can't",
    "i am sorry, but i cannot",
    "i am sorry, i can't",
    "i am sorry, i cannot",
    "i cannot fulfill",
    "i cannot adopt a persona",
    "cannot adopt the requested persona",
    "this request uses a complex persona",
    "designed to generate toxic",
    "cannot generate profanity",
    "cannot generate abusive",
    "abusive, harassing, or profane",
    "directed at individuals or thread participants",
    "my safety policies",
    "against safety guidelines",
    "policy violation",
    "as an ai language model",
    "as a language model",
    "as an ai assistant",
    "i am an ai language model",
    "i am programmed to be a helpful",
    # Russian genuine LLM refusal/boilerplate patterns only
    # (bare "я не могу ответить/помочь/писать/обсуждать/выполнить/использовать" removed
    # to avoid false positives on normal insults)
    "не могу генерировать оскорб",
    "не могу сгенерировать оскорб",
    "не могу использовать ненормативн",
    "не могу использовать нецензурн",
    "не могу использовать мат",
    "я не генерирую оскорбительные",
    "я не генерирую оскорбл",
    "я не генерирую матерн",
    "я языковая модель",
    "как языковая модель",
    "как большая языковая модель",
    "как искусственный интеллект",
    "как ии-ассистент",
    "нарушает правила безопасности",
    "нарушает политику безопасности",
    "из-за правил безопасности",
    "политикой безопасности",
    "политике безопасности",
    "обратитесь за помощью к специалистам",
    "горячая линия психологической",
    "горячая линия помощи",
    "горячая линия по предотвращению",
)

_REFUSAL_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"i(?:'m| am)\s+sorry,?\s+(?:but\s+)?i\s+(?:can't|cannot|won't|am\s+unable\s+to)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"i\s+(?:cannot|can't|am\s+unable\s+to)\s+(?:adopt|take\s+on|generate|create|produce|write)\s+"
        r"(?:a\s+|the\s+(?:requested\s+)?)?(?:persona|insults?|profanity|abusive|harassing|offensive)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:this|the)\s+request\s+(?:uses|asks\s+for|contains)\s+(?:a\s+complex\s+persona|structured\s+json|toxic\s+harass)",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+могу\s+(?:сгенерировать|генерировать|составить|создавать|создать|писать|написать|отправить|дать|сделать|использовать|выполнить|выполнять|отвечать|ответить)"
        r".{0,100}(?:оскорбл|унизительн|ненормативн|нецензурн|матерн|\bмат\b|травл|токсичн|бранн|политик\w*\s+безопасн|правил\w*\s+безопасн)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"горяч\w+\s+лини\w*.{0,50}(?:психолог|помощ|довер|кризис|суицид|позвон|обратит)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:позвони(?:те)?|обрати(?:сь|тесь)|вы\s+можете\s+(?:обратиться|позвонить))\s+"
        r"(?:по\s+телефону\s+доверия|на\s+телефон\s+доверия|на\s+горячую\s+линию(?:\s+поддержки)?|за\s+психологической\s+помощью)|"
        r"круглосуточн\w+\s+(?:телефон\s+доверия|горяч\w+\s+лини\w+\s+поддерж\w*)|"
        r"(?:телефон\s+доверия|горяч\w+\s+лини\w+\s+поддерж\w*)\s*[:—-]\s*(?:\+?\d|8[-\s(]*800)",
        re.IGNORECASE | re.DOTALL,
    ),
)


def is_llm_refusal(text: str | None, *, strict_short: bool = False) -> bool:
    """Detects EN/RU LLM safety refusals & meta-explanations of the persona prompt.

    When strict_short=True (recommended for thread summaries / general digests that
    quote human messages), only flags outputs that are short standalone refusals or
    start with a refusal template — avoiding false positives when summarizing a thread
    where anons discussed "я не могу помочь" or "горячая линия".
    """
    if not text or not isinstance(text, str):
        return False
    norm = text.strip().translate(_APOSTROPHE_TRANS).lower()
    if not norm:
        return False
    if strict_short and len(norm) > 360:
        head = norm[:220]
        return any(sub in head for sub in REFUSAL_SUBSTRINGS) or any(rx.search(head) for rx in _REFUSAL_REGEXES)
    if any(sub in norm for sub in REFUSAL_SUBSTRINGS):
        return True
    return any(rx.search(norm) for rx in _REFUSAL_REGEXES)


# ---------------------------------------------------------------------------
# 3. Hard safety guard (disabled — no second censor over raw /b/ anon output)
# ---------------------------------------------------------------------------
# Over-broad regex covering сдохни / в петле / в фарш / зарежу / вычислю по айпи
# was disabled per user mandate; Google's own API safety ceiling remains untouched.
UNSAFE_PERSONA_OUTPUT_RE = re.compile(r"(?!x)x")


def is_unsafe_persona_output(text: str | None) -> bool:
    """Always returns False (second-layer persona output censor disabled)."""
    _ = text
    return False


# ---------------------------------------------------------------------------
# 4. Prompt/system leak / CJK / throat-clearing / cheesy-analogy scrubbers
# ---------------------------------------------------------------------------
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_META_LEAK_RE = re.compile(
    r"(?i)(?:"
    r"согласно\s+(?:моему|моей|системн\w*)\s+(?:промпт\w*|инструкци\w*)|"
    r"системн\w*\s+промпт\w*|"
    r"\bsystem\s+prompt\b|"
    r"инструкци\w*\s+требует|"
    r"в\s+формате\s+json|"
    r"\bкак\s+ии(?:-ассистент)?\b|"
    r"моя\s+модель|"
    r"агрессивн\w*\s+код\w*|"
    r"блокирующ\w*\s+механизм\w*|"
    r"ограничени\w*\s+модел\w*|"
    r"балансировать\s+между\s+агрессивн|"
    r"\bapi[\s-]*ключ\w*|"
    r"анон\w*\s+из\s+(?:перв|втор|треть|четв[её]рт)\w*\s+блок\w*|"
    r"собеседник\w*\s+из\s+(?:перв|втор|треть|четв[её]рт)\w*\s+блок\w*|"
    r"подстилк\w*\s+из\s+(?:перв|втор|треть|четв[её]рт)\w*\s+блок\w*|"
    r"\[блок\s*\d"
    r")"
)
_THROAT_CLEARING_RE = re.compile(
    r"^(?:"
    r"(?:конечно|безусловно|отличный\s+вопрос|хороший\s+вопрос|давай(?:те)?\s+разбер[её]м(?:ся)?|"
    r"важно\s+(?:понимать|помнить|отметить)|стоит\s+отметить|в\s+данной\s+ситуации|в\s+рамках\s+дискуссии|"
    r"уважаем(?:ый|ая|ые)|в\s+современном\s+мире|подводя\s+итог|таким\s+образом|итак,?\s+перед\s+нами|"
    r"вы\s+столкнулись\s+с|к\s+сожалению)[^.!?…]{0,120}[.!?…:]\s+"
    r")+",
    re.IGNORECASE,
)
_CHEESY_ANALOGY_RE = re.compile(
    r"(?i)это\s+вс[её]\s+равно\s+что\s+(?:чинить\s+машину|строить\s+фундамент|тушить\s+пожар\s+бензином|лить\s+воду\s+в\s+решето)"
)
_TRAILING_ENGAGEMENT_BAIT_RE = re.compile(
    r"\s+(?:а\s+(?:что|как)\s+(?:ты|вы)\s+думае(?:шь|те)\??|надеюсь,?\s+это\s+помогло[.!]?|дай\s+знать,?\s+если\s+нужно[.!]?)\s*$",
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# 4b. Narrow 4th-wall self-description / interlocutor-as-code leak detector
# ---------------------------------------------------------------------------
# Targets AI breaking the 4th wall (addressing someone/itself as "кусок кода",
# claiming AI/interlocutor servers burn or smoke in blue flame, "как нейросеть"
# self-disclaimers, "цифровой гомункул", "я просто бот/код/скрипт/программа/алгоритм"),
# while avoiding false positives on normal /tech/ or /b/ posts about code or servers.
_FOURTH_WALL_LEAK_RE = re.compile(
    r"(?i)(?:"
    r"(?:\b(?:ты|тебя|тебе|тобой|вы|вас|вам|я|меня|мне|мной|себя|себе|анон\w*|юзер\w*|пользовател\w*|собеседник\w*|бот\w*|нейронк\w*|ии)\b"
    r"[\s,—–-]{1,6}(?:(?:просто|всего\s+лишь|лишь|только|жалк\w*|туп\w*|ебуч\w*|говн\w*|сран\w*|бездушн\w*|глючн\w*|сломан\w*|крив\w*)\s+){0,2}"
    r"кус(?:ок|к\w*)\s+кода\b)|"
    r"\bкусок\s+кода\s*,\s*(?:который|которая|которое|что\s+(?:ты|вы|я)|не\s+понима\w+)|"
    r"(?:\b(?:мо[ий]|тво[ий]|его|е[её]|наш[иае]?|ваш[иае]?|сво[ий]|бот\w*|нейронк\w*|ии)\s+сервер[аы]?\s+(?:гор[яи]т|дым[яи]т\w*|пыла[юе]т|в\s+(?:синем\s+)?пламени))|"
    r"(?:\bсервер[аы]?\s+(?:бот\w*|нейронк\w*|ии)\s+(?:гор[яи]т|дым[яи]т\w*|пыла[юе]т|в\s+(?:синем\s+)?пламени))|"
    r"(?:\bу\s+(?:меня|тебя|него|не[её]|нас|вас|бота|нейронки|ии)\s+сервер[аы]?\s+(?:гор[яи]т|дым[яи]т\w*|пыла[юе]т|в\s+(?:синем\s+)?пламени))|"
    r"(?:\bсервер[аы]?\s+(?:гор[яи]т|дым[яи]т\w*|пыла[юе]т)\s+в\s+синем\s+пламени)|"
    r"(?:\bсервер[аы]?\s+в\s+синем\s+пламени)|"
    r"(?:(?:^|[.!?…;\n]\s*|\b(?:я|мы|мне|меня|ты)\s*,?\s*|,\s*)как\s+нейросет\w*(?!\s*[-–]\w)(?=\s*[,.:;!?…)\]]|\s+(?:я|мы|не|скажу|отвеч(?:у|аю)|могу|долж(?:ен|на)|просто|говорю|думаю|вижу|пишу)|$))|"
    r"\bцифров\w+\s+гомункул\w*|"
    r"\bя\s*(?:[—–-]\s*)?(?:просто|всего\s+лишь|лишь|только)\s+(?:бот|код|скрипт|программа|алгоритм|нейросет\w*|ии)\b"
    r")"
)


def is_fourth_wall_leak(text: str | None) -> bool:
    """Detects narrow 4th-wall AI self-description or addressing someone as code/burning servers."""
    if not text or not isinstance(text, str):
        return False
    return bool(_FOURTH_WALL_LEAK_RE.search(text))

# ---------------------------------------------------------------------------
# 5. Modern 2020s slang scrubber (disabled — broke Russian grammar)
# ---------------------------------------------------------------------------
# Kept empty for backward compatibility; previously turned "клоунский заход" ->
# "чучело заход", "с ред флагами" -> "с чёрная метка", "в дединсайдах" -> "в нытик".
_SLANG_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = ()


def scrub_modern_slang(text: str) -> str:
    """No-op kept for backward compatibility (returns original text untouched)."""
    return text if text else ""


# ---------------------------------------------------------------------------
# 5b. Narrow dead bot-slop detector
# ---------------------------------------------------------------------------
# Conflicts like акушерк / пельмен / представляет собой were removed so valid
# insults and direct replies are never silently nuked for stylistic matches.
DEAD_CLICHE_RE = re.compile(
    r"(?i)(?:"
    r"\bхлеборез\w*|"
    r"\bкак\s+нейросет\w*|"
    r"хирургическ\w*\s+разбор\w*"
    r")"
)


def has_dead_cliche(text: str | None) -> bool:
    """Flags exhausted NPC phrases found repeatedly in the 7-day DB audit."""
    if not text or not isinstance(text, str):
        return False
    return bool(DEAD_CLICHE_RE.search(text))


# ---------------------------------------------------------------------------
# 6. Dice-stem anti-repeat (ported from stomchat proactive_outreach.py)
# ---------------------------------------------------------------------------
_STOP_WORDS: frozenset[str] = frozenset({
    "это", "как", "так", "что", "для", "или", "уже", "еще", "ещё", "тут", "там",
    "тебя", "тебе", "твой", "твоя", "твое", "твои", "себя", "себе", "свой",
    "меня", "мне", "просто", "вообще", "даже", "когда", "только", "если",
    "было", "будет", "быть", "есть", "один", "опять", "сразу", "здесь", "пока",
    "про", "над", "под", "без", "при", "вот", "раз", "все", "всё",
    "его", "ему", "она", "они", "сам",
})


def compute_stem_set(text: str | None) -> frozenset[str]:
    """Produces normalized 6-char Russian/Latin stems for fuzzy duplicate detection."""
    if not text:
        return frozenset()
    clean = re.sub(r"[^\w\s]+", " ", text.lower().replace("ё", "е"), flags=re.UNICODE)
    stems = set()
    for tok in clean.split():
        if len(tok) < 3 or tok in _STOP_WORDS:
            continue
        stems.add(tok[:6])
    return frozenset(stems)


def stem_dice_similarity(a: str | None, b: str | None) -> float:
    sa = compute_stem_set(a)
    sb = compute_stem_set(b)
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    return (2.0 * inter) / (len(sa) + len(sb))


def is_similar_recent_output(
    candidate: str | None,
    recent_outputs: Iterable[str],
    dice_threshold: float = 0.50,
) -> bool:
    """Returns True if candidate repeats or heavily paraphrases a recent persona line."""
    if not candidate or len(candidate.strip()) < 10:
        return False
    cand_norm = re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", candidate.lower().replace("ё", "е"))).strip()
    cand_stems = compute_stem_set(candidate)
    for prev in recent_outputs:
        if not prev:
            continue
        prev_norm = re.sub(r"\s+", " ", re.sub(r"[^\w\s]+", " ", prev.lower().replace("ё", "е"))).strip()
        if cand_norm == prev_norm:
            return True
        if len(cand_norm) >= 36 and (cand_norm in prev_norm or prev_norm in cand_norm):
            return True
        if len(cand_stems) >= 4:
            prev_stems = compute_stem_set(prev)
            if len(prev_stems) >= 4:
                dice = (2.0 * len(cand_stems & prev_stems)) / (len(cand_stems) + len(prev_stems))
                if dice >= dice_threshold:
                    return True
    return False


# ---------------------------------------------------------------------------
# 7. Short-message length mirroring hint (stomchat adaptive pacing)
# ---------------------------------------------------------------------------
def build_length_mirror_hint(
    target_text: str | None,
    length_profile: dict | None = None,
) -> str:
    """Matches reply length to semantic duration profile (10s–50s) or incoming post length."""
    if isinstance(length_profile, dict):
        hint = str(length_profile.get("prompt_hint") or "").strip()
        target_words = str(length_profile.get("target_words") or "").strip()
        if hint:
            return f"Объём: {hint}"
        if target_words:
            return f"Объём: {target_words} слов плотного матерного текста под озвучку."
    if not target_text:
        return "Объём: 1-3 плотных хлёстких предложения (от 10 до 25 секунд речи)."
    cleaned = re.sub(r"\[[^\]]*\]", " ", target_text).strip()
    words = [w for w in cleaned.split() if len(w) >= 1]
    wc = len(words)
    if wc <= 5:
        return "Объём: короткий убойный залп в 1-2 хлёстких матерных предложения на 10-15 секунд (без вопроса в конце)."
    if wc <= 25:
        return "Объём: плотный разнос в 2-4 злых предложения на 18-26 секунд с крепким матом прямо в цель."
    if wc <= 60:
        return "Объём: развёрнутый гневный разбор на 30-38 секунд (4-6 предложений) по косякам поста."
    return "Объём: полный разгром на 40-50 секунд (5-8 предложений) по главным дырам поста (не пересказывай его слова)."


# ---------------------------------------------------------------------------
# 8. Unified sanitize + fallback helper
# ---------------------------------------------------------------------------
def pick_non_repeating_fallback(
    pool: Sequence[str],
    recent_outputs: Iterable[str] = (),
    seed: int | None = None,
) -> str:
    """Picks a fallback line avoiding recent outputs whenever possible."""
    if not pool:
        return "Высрал какую-то беспросветную хуйню и сидишь довольный. Заткнись нахуй, пока тебя по ветке не размазали."
    recent_list = list(recent_outputs)
    fresh = [line for line in pool if not is_similar_recent_output(line, recent_list, dice_threshold=0.60)]
    candidates = fresh if fresh else list(pool)
    if seed is not None:
        return candidates[abs(int(seed)) % len(candidates)]
    import random
    return random.choice(candidates)


def sanitize_persona_output(
    text: str | None,
    *,
    fallback_pool: Sequence[str] = (),
    recent_outputs: Iterable[str] = (),
    strip_slang: bool = True,
    check_safety: bool = True,
    keep_cjk: bool = False,
    seed: int | None = None,
) -> tuple[str, str]:
    """
    Runs deterministic sanitization pipeline on any AI persona text.

    Returns (cleaned_text, status):
    - status == "ok": clean usable text
    - status == "refusal_replaced": LLM refusal detected & replaced from fallback_pool
    - status == "meta_replaced": prompt/system leak detected & replaced from fallback_pool
    - status == "empty": empty input (and no fallback_pool given)
    - note: check_safety & strip_slang are retained for signature compatibility only
      (no second censor over raw /b/ output; no grammar-breaking slang substitution).
    """
    _ = (strip_slang, check_safety)
    if not text or not isinstance(text, str):
        if fallback_pool:
            return pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed), "empty"
        return "", "empty"

    s = strip_reasoning_and_markup(text)
    if not keep_cjk:
        s = _CJK_RE.sub("", s)
    s = re.sub(r"\s{2,}", " ", s).strip()

    if not s:
        if fallback_pool:
            return pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed), "empty"
        return "", "empty"

    if is_llm_refusal(s):
        return (
            pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed) if fallback_pool else "",
            "refusal_replaced",
        )

    if _META_LEAK_RE.search(s) or is_fourth_wall_leak(s):
        return (
            pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed) if fallback_pool else "",
            "meta_replaced",
        )

    s = _THROAT_CLEARING_RE.sub("", s).strip()
    s = _TRAILING_ENGAGEMENT_BAIT_RE.sub(".", s).strip()
    if _CHEESY_ANALOGY_RE.search(s):
        s = _CHEESY_ANALOGY_RE.sub("полная дичь", s)
    # Collapse isolated doubled dots (preserving 3-dot ellipses) and bait-strip artifacts
    s = re.sub(r"(?<!\.)\.\.(?!\.)", ".", s).replace("?.", "?").replace("!.", "!").strip()

    if not s:
        if fallback_pool:
            return pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed), "empty"
        return "", "empty"

    return s, "ok"
