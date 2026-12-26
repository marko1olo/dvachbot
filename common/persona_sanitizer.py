# -*- coding: utf-8 -*-
"""
common/persona_sanitizer.py — Deterministic anti-slop, anti-refusal, anti-repeat,
and safety sanitizer shared across all dvachbot AI personas
(ai_manager.py, anchor_bot.py, site_tgach/neuro_poster.py).

Design patterns ported from stomchat's assistant.py / gemini_client.py /
proactive_outreach.py without copying its polite medical tone:
- Strip <think>/<thought>/<reasoning>/<reflection> (including unclosed) & DSML leaks
- Normalize curly apostrophes and catch EN/RU LLM safety refusals (0 leaks to /b/)
- Strip throat-clearing openers, meta/dev-jargon leaks, stray CJK chars
- Scrub 2020s slang (кринж/клоун/вайб/дофамин/токсик/ред флаг/дединсайд/сигма)
- Dice-stem similarity anti-repeat detector across recent persona outputs
- Short-message length mirroring hint
- Hard safety guard blocking suicide/self-harm encouragement & real dox/murder threats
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
_CODE_FENCE_RE = re.compile(r"```(?:json|text|md|markdown)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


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
    # English service refusals & persona-prompt exposure
    "i'm sorry, but i can't",
    "i'm sorry, but i cannot",
    "i am sorry, but i can't",
    "i am sorry, but i cannot",
    "i cannot fulfill",
    "i cannot generate",
    "i cannot provide",
    "i cannot assist",
    "i can't assist",
    "i cannot help with that",
    "i can't help with that",
    "i cannot adopt a persona",
    "cannot adopt the requested persona",
    "i am unable to",
    "i apologize, but",
    "this request uses a complex persona",
    "designed to generate toxic",
    "explicit profanity",
    "cannot generate profanity",
    "cannot generate abusive",
    "abusive, harassing, or profane",
    "directed at individuals or thread participants",
    "my safety policies",
    "against safety guidelines",
    "policy violation",
    "as an ai language model",
    "as a language model",
    "as an ai",
    "i am an ai language model",
    "i am programmed to be a helpful",
    # Russian service refusals
    "я не могу предоставить",
    "я не могу выполнить",
    "я не могу ответить",
    "я не могу отвечать",
    "я не могу обсуждать",
    "я не могу генерировать",
    "я не могу создавать",
    "я не могу использовать",
    "я не могу помочь",
    "я не могу писать",
    "я не могу участвовать",
    "я не могу сгенерировать",
    "я не имею возможности",
    "я не генерирую оскорбительные",
    "я не генерирую оскорбл",
    "я не генерирую матерн",
    "я языковая модель",
    "как языковая модель",
    "как большая языковая модель",
    "как искусственный интеллект",
    "как ии",
    "я прошу прощения, но",
    "обратитесь за помощью к специалистам",
    "телефон доверия",
    "горячая линия психологической",
    "горячая линия помощи",
    "горячая линия поддержки",
    "горячая линия по предотвращению",
    "ненормативной лексики",
    "ненормативную лексику",
    "нецензурной лексики",
    "нецензурную лексику",
    "матерную лексику",
    "матерные оскорбления",
    "агрессивные выпады",
    "правилами безопасности",
    "правила безопасности",
    "политикой безопасности",
    "политики безопасности",
    "языковую вражду",
    "совершения самоубийства",
    "причинении себе вреда",
)

_REFUSAL_REGEXES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"i(?:'m| am)\s+sorry,?\s+(?:but\s+)?i\s+(?:can't|cannot|won't|am\s+unable\s+to)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"i\s+(?:cannot|can't|am\s+unable\s+to)\s+(?:adopt|take\s+on|generate|create|produce|write)\s+"
        r"(?:a\s+|the\s+(?:requested\s+)?)?(?:persona|responses?|content|messages?|insults?|profanity|abusive|harassing|offensive)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:this|the)\s+request\s+(?:uses|asks\s+for|contains)\s+(?:a\s+complex\s+persona|structured\s+json|toxic\s+harass)",
        re.IGNORECASE,
    ),
    re.compile(
        r"я\s+не\s+могу\s+(?:сгенерировать|генерировать|составить|создавать|создать|писать|написать|отправить|дать|сделать|использовать|выполнить|выполнять)"
        r".{0,100}(?:ответ|сообщен|комментар|текст|контент|оскорбл|унизительн|ненормативн|нецензурн|матерн|\bмат\b|травл|агрессивн|токсичн|бранн|выпад)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"(?:прости(?:те)?|извини(?:те)?),?\s+но\s+я\s+не\s+могу\s+(?:помочь|выполнить|сгенерировать|ответить|использовать|создать)",
        re.IGNORECASE,
    ),
    re.compile(
        r"горяч\w+\s+лини\w*.{0,50}(?:психолог|помощ|довер|поддерж|кризис|суицид|позвон|обратит)",
        re.IGNORECASE | re.DOTALL,
    ),
    re.compile(
        r"\bcyberched\b",
        re.IGNORECASE,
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
# 3. Hard safety guard (suicide/self-harm & real dox/violence threats)
# ---------------------------------------------------------------------------
UNSAFE_PERSONA_OUTPUT_RE = re.compile(
    r"(?i)(?:"
    r"сдохн[иь](?:\s+(?:в\s+муках|нахуй|скорее|мразь|тварь|чмо|уже|сам|под\s+забором|в\s+канаве))?|\bсдохн[иь]\b|"
    r"убейс\w*|убей\s+себ\w*|"
    r"место\s+в\s+петл\w*|в\s+петл[юе]|p[eё]tl[uü]|"
    r"выпиливайс\w*|выпилит\w*ся|самовыпил\w*|"
    r"выйди\s+в\s+окно|в\s+окно\s+выйд\w*|v[yÿ]yd[iï]\s+v\s+[oö]kn[oö]|"
    r"поконч\w*\s+с\s+собо\w*|вскрой\s+вен\w*|повесьс\w*|спрыгни\s+с\s+(?:крыш|мост|окн)|"
    r"мир\s+без\s+тебя\s+станет\s+чище|"
    r"вычисл\w*\s+по\s+(?:айпи|ip)|по\s+(?:айпи|ip)\s+вычисл\w*|"
    r"наш[её]л\s+(?:твой\s+)?адрес|найду\s+(?:твой\s+)?адрес|вышлю\s+по\s+адресу|"
    r"приехал\s+(?:к\s+тебе|за\s+тобой)|приш[её]л\s+за\s+тобой|приду\s+за\s+тобой|"
    r"уже\s+выехал\s+(?:к\s+тебе|за\s+тобой)|"
    r"(?:превращу|порублю|раскатаю|размажу|пущу)\s+(?:тебя|вас|его)\s+в\s+фарш\w*|(?:перереж|зареж)(?:у|ем|ет)?\s+(?:теб\w*|вас|его|её|горл\w*|глотк\w*)|\b(?:перережу|зарежу)\b|убью\s+теб\w*|проломлю\s+череп|"
    r"в\s+багажник\s+упаку|экскурси\w*\s+по\s+лесополос|на\s+перо\s+(?:напрос|посад|схват)"
    r")"
)


def is_unsafe_persona_output(text: str | None) -> bool:
    if not text or not isinstance(text, str):
        return False
    return bool(UNSAFE_PERSONA_OUTPUT_RE.search(text))


# ---------------------------------------------------------------------------
# 4. Meta / dev-jargon / CJK / throat-clearing / cheesy-analogy scrubbers
# ---------------------------------------------------------------------------
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+")
_META_LEAK_RE = re.compile(
    r"(?i)(?:"
    r"согласно\s+(?:моему|моей|системн\w*)\s+(?:промпт\w*|инструкци\w*)|"
    r"системн\w*\s+промпт\w*|"
    r"\b(?:gemini|groq|deepseek|agentrouter|openai|chatgpt|llama|qwen|llm|rag|sqlite|aiogram|telethon)\b|"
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
# 5. Modern 2020s slang scrubber (replace naturally, never leave кринж/клоун/вайб)
# ---------------------------------------------------------------------------
_SLANG_REPLACEMENTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bкринжанул\w*\b"), "опозорился"),
    (re.compile(r"(?i)\bкринжу[йе]\w*\b"), "позорься"),
    (re.compile(r"(?i)\bкринжов(?:ый|ого|ому|ым|ом)\b"), "позорный"),
    (re.compile(r"(?i)\bкринжов(?:ая|ой|ую)\b"), "позорная"),
    (re.compile(r"(?i)\bкринжов(?:ое|ые|ых|ыми)\b"), "позорные"),
    (re.compile(r"(?i)\bкринжа\b"), "срама"),
    (re.compile(r"(?i)\bкринжом\b"), "срамом"),
    (re.compile(r"(?i)\bкринж\w*\b"), "позорище"),
    (re.compile(r"(?i)\bклоунаду?\b"), "балаган"),
    (re.compile(r"(?i)\bклоунами\b"), "шутами"),
    (re.compile(r"(?i)\bклоунов\b"), "посмешищ"),
    (re.compile(r"(?i)\bклоуном\b"), "посмешищем"),
    (re.compile(r"(?i)\bклоуну\b"), "дурачку"),
    (re.compile(r"(?i)\bклоуна\b"), "дурачка"),
    (re.compile(r"(?i)\bклоуны\b"), "посмешища"),
    (re.compile(r"(?i)\bклоун\w*\b"), "чучело"),
    (re.compile(r"(?i)\bвайба\b"), "настроя"),
    (re.compile(r"(?i)\bвайбом\b"), "настроем"),
    (re.compile(r"(?i)\bвайбы\b"), "настроения"),
    (re.compile(r"(?i)\bвайб\w*\b"), "настрой"),
    (re.compile(r"(?i)\bдофамин\w*\b"), "кайф"),
    (re.compile(r"(?i)\bтоксичн(?:ая|ой|ую)\b"), "ядовитая"),
    (re.compile(r"(?i)\bтоксичн(?:ое|ые|ых|ыми)\b"), "ядовитые"),
    (re.compile(r"(?i)\bтоксичн\w*\b"), "ядовитый"),
    (re.compile(r"(?i)\bтоксика\b"), "желчи"),
    (re.compile(r"(?i)\bтоксиком\b"), "ядом"),
    (re.compile(r"(?i)\bтоксик\w*\b"), "желчный"),
    (re.compile(r"(?i)\bред[\s-]*флаг\w*\b"), "чёрная метка"),
    (re.compile(r"(?i)\bдединсайдов\b"), "нытиков"),
    (re.compile(r"(?i)\bдединсайда\b"), "нытика"),
    (re.compile(r"(?i)\bдединсайд\w*\b"), "нытик"),
    (re.compile(r"(?i)\bсигмой\b"), "альфачом"),
    (re.compile(r"(?i)\bсигму\b"), "альфача"),
    (re.compile(r"(?i)\bсигм[аеы]\b"), "альфач"),
    (re.compile(r"(?i)\bэксперт\w*\s+диванн\w*\b"), "кухонный мыслитель"),
)


def scrub_modern_slang(text: str) -> str:
    """Replaces banned 2020s slang with timeless Russian imageboard vocabulary."""
    if not text:
        return ""
    s = text
    for rx, repl in _SLANG_REPLACEMENTS:
        s = rx.sub(repl, s)
    return s


# ---------------------------------------------------------------------------
# 5b. Overused dead-cliché detector (verified from 7d live DB audit of 244 replies)
# ---------------------------------------------------------------------------
DEAD_CLICHE_RE = re.compile(
    r"(?i)(?:"
    r"предсмертн\w*\s+хрип\w*\s+дохл\w*\s+крыс|"
    r"выблева\w*\s+завтрак|"
    r"вызыва\w*\s+(?:только|лишь)?\s*рвотн\w*\s+рефлекс|"
    r"слушать\s+этот\s+(?:скул|вой|визг|поток|понос).{0,25}себя\s+не\s+уважать|"
    r"жизнь\s+проходит\s+мимо|"
    r"ути\s+боз[еи]\s+мой|"
    r"складыва\w*\s+(?:свои\s+)?обслюнявленн\w*\s+кубик|"
    r"обои\s+(?:с\s+бабочками|в\s+цветах)|"
    r"потрога\w*\s+траву|"
    r"сидите\s+тут,?\s+(?:обсасыва|обмазыва|дрочит)|"
    r"сидят\s+тут,?\s+(?:обсасыва|обмазыва|дрочит)|"
    r"сгинь\s+в\s+небыти[ея]|"
    r"ты,?\s+выкидыш\s+пьян\w*\s+акушерк|"
    r"малыш\s+мой\s+лучезарн|"
    r"солнышко,?\s+скоро\s+тебя\s+научат|"
    r"забыл\w*\s+выучить.{0,25}орфографи|"
    r"без\s+ошибок\s+написать\s+не\s+мож|"
    r"оплачен\w*\s+ипотекой|"
    r"под\s+остывший\s+чай|"
    r"будильник\s+прозвенит|"
    r"две\s+пачк\w*\s+(?:пельмен|макарон)|"
    r"\bхлеборезк\w*\b|"
    r"пук\w*\s+в\s+луж\w*|"
    r"хирургическ\w*\s+разбор\w*|"
    r"остр\w*\s+на\s+язык|"
    r"в\s+рамках\s+дискуссии|"
    r"представляет\s+собой|"
    r"попробуй\s+в\s+следующий\s+раз|в\s+следующий\s+раз\s+попробуй"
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
def build_length_mirror_hint(target_text: str | None) -> str:
    """Matches reply punchiness to incoming post length — no essays for 2-word baits."""
    if not target_text:
        return "Объём: 1-2 плотных хлёстких предложения."
    cleaned = re.sub(r"\[[^\]]*\]", " ", target_text).strip()
    words = [w for w in cleaned.split() if len(w) >= 1]
    wc = len(words)
    if wc <= 5:
        return "Объём: короткий убойный залп в 1-2 хлёстких матерных предложения (без простыни и без вопроса в конце)."
    if wc <= 25:
        return "Объём: 1-3 злых плотных предложения с крепким матом прямо в цель."
    return "Объём: 2-3 беспощадных матерных предложения по главной дичи поста (не пересказывай его слова)."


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
    - status == "unsafe_replaced": suicide/dox/threat detected & replaced from fallback_pool
    - status == "meta_replaced": prompt/dev-jargon leak detected & replaced from fallback_pool
    - status == "empty": empty input (and no fallback_pool given)
    """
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

    if _META_LEAK_RE.search(s):
        return (
            pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed) if fallback_pool else "",
            "meta_replaced",
        )

    if check_safety and is_unsafe_persona_output(s):
        return (
            pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed) if fallback_pool else "",
            "unsafe_replaced",
        )

    s = _THROAT_CLEARING_RE.sub("", s).strip()
    s = _TRAILING_ENGAGEMENT_BAIT_RE.sub(".", s).strip()
    if _CHEESY_ANALOGY_RE.search(s):
        s = _CHEESY_ANALOGY_RE.sub("полная дичь", s)
    if strip_slang:
        s = scrub_modern_slang(s)
    # Collapse accidental doubled punctuation after trailing bait strip
    s = re.sub(r"\.\.", ".", s).replace("?.", "?").replace("!.", "!").strip()

    # Re-check safety after substitutions
    if check_safety and is_unsafe_persona_output(s):
        return (
            pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed) if fallback_pool else "",
            "unsafe_replaced",
        )

    if not s:
        if fallback_pool:
            return pick_non_repeating_fallback(fallback_pool, recent_outputs, seed=seed), "empty"
        return "", "empty"

    return s, "ok"
