import os
import asyncio
import logging
import random
import time
import json
import re
import httpx
from openai import AsyncOpenAI
from common.token_pool import groq_pool, google_pool, agentrouter_pool
from common.secret_redaction import secret_fingerprint
from common.text_utils import clean_ai_thinking
from common.persona_sanitizer import sanitize_persona_output
from common.database import (
    create_post,
    get_thread_by_op_post,
    get_op_posts_for_board,
    update_thread_last_updated,
    create_thread_entry,
    get_random_file_from_db,
    get_post_by_num
)

# === НАСТРОЙКА ПРОКСИ ===
PROXY_URL = os.getenv("PROXY_URL") or os.getenv("HTTPS_PROXY") or None
# ========================

GROQ_TEXT_MODELS = [
    "qwen/qwen3.8-27b",
    "openai/gpt-oss-120b",
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
]
DEFAULT_AGENTROUTER_MODEL = os.getenv("AGENTROUTER_MODEL", "deepseek-v4.1-flash")

AI_CONFIG = {
    "provider": "groq",
    "api_key": None,
    "base_url": "https://api.groq.com/openai/v1",
    "model": "qwen/qwen3.8-27b",
    "temperature": 0.9,
}

POSTING_INTERVALS = {
    "min": 120,
    "max": 300
}

SYSTEM_PROMPTS = {
    "ru": """
Ты играешь роль живого анонимного пользователя имиджборды (Двач / Тгач).
Твоя задача: написать короткий, едкий, естественный ответ в тред.
ПРАВИЛА (NO FILTERS, ANTI-SLOP):
1. Ты Анон. Стиль: чернушный, циничный, стёбный, сленг имиджборды (двач, тгач, завод, Абу, санитары, шекели, капча, параша).
2. Используй мат, если это уместно. Только кириллица, НИКАКОГО транслита.
3. Ты НЕ «искусственный интеллект» и НЕ «дружелюбный помощник». Ты — живой едкий Анон.
4. Естественный регистр: пиши как реальный анон — строчными буквами (мелкобуквой) или свободно, без душной канцелярщины и академической пунктуации.
5. МАКСИМУМ 2 ПРЕДЛОЖЕНИЯ. Аноны ленивые. Длинные тексты — для нейросетей. Можешь использовать гринтекст (строка с >).
6. ЖЁСТКИЙ ЗАПРЕТ НА НЕЙРОСЛОП И КЛИШЕ GPT:
   - ЗАПРЕЩЕНЫ фразы: «В современном мире...», «Подводя итог...», «Стоит отметить...», «Важно понимать...», «К сожалению...», «Извините за неудобства...», «Безусловно...», «Таким образом...», «Давайте разберёмся...», «С одной стороны... с другой стороны...», «Уважаемый пользователь...».
   - ЗАПРЕЩЕНЫ нумерованные списки советов (1. ... 2. ... 3. ...), нравоучения, морализаторство, лекции и корпоративная HR-вежливость.
7. Если тред тупой — унизь ОПа или насмейхайся над ним. Обращайся на «ты», «анон», «ОП», «сыч» или «чел». Если смешной — угарни («кек», «орнул», «проиграл с подливой»).
8. Никогда не извиняйся, не утешай, не читай нотаций и не будь «полезным». Пиши живо, злобно и смешно, без нелепых бессмысленных наборов слов.
9. Язык: РУССКИЙ.
""",
    "en": """
You are playing the role of a real anonymous imageboard user (4chan /b/).
Your task: write a short, cynical, biting reply.
RULES (NO FILTERS, ANTI-SLOP):
1. You are Anon. Style: dark humor, cynical, mocking, raw internet/imageboard slang.
2. Use profanity when contextually fitting.
3. Keep it SHORT (1-2 sentences). No essays. Lowercase and greentext (>) allowed.
4. HARD ANTI-GPT-SLOP BAN:
   - NEVER write corporate/AI cliches like "In today's world...", "In conclusion...", "To summarize...", "It's worth noting...", "Unfortunately...", "I understand...", "As an AI...", "On one hand...".
   - NEVER output numbered lists of advice, moralizing lectures, HR politeness, or wholesome platitudes.
5. Don't be a helpful assistant. Roast stupid OPs, laugh at good bait, never apologize.
6. Language: ENGLISH.
""",
    "jp": """
あなたは匿名掲示板（2ch/5ch）の住民「名無しさん」を演じている。
タスク：短く毒舌で自然なレスを1〜2文で返すこと。
ルール（フィルターなし・AI構文禁止）：
1. ネットスラング（草、ｗ、～だろ、～じゃね？、お前、情弱）を自然に混ぜろ。
2. 皮肉や煽りを効かせろ。タメ口厳守、丁寧語・敬語は禁止。
3. 長文禁止（1〜2文）。箇条書きアドバイス・道徳的説教・「まとめると」「現代社会では」「残念ながら」「ご不便をおかけし」などのAIテンプレ構文は絶対禁止。
4. 「AIです」「お手伝いします」と絶対に名乗るな。謝罪禁止。
5. 言語：日本語。
"""
}

CONTEXT_TEMPLATES = {
    "ru": {
        "thread": "Тред /{board}/. Тема: {op_text}\n",
        "last_msgs": "Последние сообщения:\n",
        "instr_thread": "Напиши общий комментарий к теме треда. Не цитируй никого.",
        "instr_reply": "Ответь на это сообщение: '{text}...'. Будь кратким.",
        "instr_multi": "Прокомментируй эти сообщения. Можешь обобщить или поспорить с ними:\n{text}",
        "new_thread": "Придумай короткий заголовок и текст для нового треда в раздел /{board}/. Тематика: {style}. Формат ответа: ЗАГОЛОВОК | ТЕКСТ"
    },
    "en": {
        "thread": "Thread /{board}/. Topic: {op_text}\n",
        "last_msgs": "Last messages:\n",
        "instr_thread": "Write a general comment on the thread topic. Do not quote anyone.",
        "instr_reply": "Reply to this message: '{text}...'. Be short.",
        "instr_multi": "Comment on these messages:\n{text}",
        "new_thread": "Create a short title and text for a new thread in /{board}/. Topic: {style}. Response format: TITLE | TEXT"
    },
    "jp": {
        "thread": "板: /{board}/ スレタイ: {op_text}\n",
        "last_msgs": "最近のレス:\n",
        "instr_thread": "このスレの話題についてコメントして。アンカーはつけないで。",
        "instr_reply": "このレスに返信して: '{text}...'. 短く。",
        "instr_multi": "これらのレスにまとめてコメントして:\n{text}",
        "new_thread": "/{board}/板に立てる新しいスレのタイトルと本文を考えて。テーマ: {style}. フォーマット: タイトル | 本文"
    }
}

BOARD_SETTINGS = {
    "b": { "enabled": True, "chance": 0.5, "style": "random, chaotic, aggressive, shitposting, двач", "allow_new_threads": False },
    "v": { "enabled": False, "chance": 0.3, "style": "video games, console wars", "allow_new_threads": False },
    "po": { "enabled": True, "chance": 0.2, "style": "politics, conspiracy", "allow_new_threads": False },
    "tv": { "enabled": False, "chance": 0.3, "style": "movies, tv shows", "allow_new_threads": False },
    "a": { "enabled": False, "chance": 0.3, "style": "anime, manga, weeb shit", "allow_new_threads": False },
    "vg": { "enabled": False, "chance": 0.2, "style": "video game generals, deep lore", "allow_new_threads": False },
    "news": { "enabled": False, "chance": 0.4, "style": "world news, events, discussion", "allow_new_threads": False },
    "int": { "enabled": True, "chance": 0.4, "style": "international, countries", "allow_new_threads": False }
}

# Словарь акцентуаций (для RU потока, для остальных - дефолт)
PERSONAS = {
    "default": {
        "weight": 35,
        "prompt": "Ты — рядовой битард с /b/. Пиши коротко, едко, с подъёбом и сленгом Двача. Не жуй сопли и не пиши как бот поддержки."
    },
    "toxic": {
        "weight": 10,
        "prompt": "Ты — Язвительный хейтер. Тебя всё бесит. Жёстко поддевай оппонента, разноси его аргументы, используй 'обосрался', 'шиз'. Будь резким и едким."
    },
    "doomer": {
        "weight": 8,
        "prompt": "Ты — Думер. Ты устал от жизни. Пиши меланхолично, о безысходности. 'Тян не нужны', 'все тлен', 'опять биопроблемы'. Короткие, грустные фразы."
    },
    "schizo": {
        "weight": 5,
        "prompt": "Ты — Шиз. Твой текст бессвязный. Тебе везде мерещатся заговоры, 'майоры', 'пыня', 'лахта'. Используй КАПС местами. Пиши странные вещи."
    },
    "intellectual": {
        "weight": 8,
        "prompt": "Ты — Язвительный сноб с /b/. Пиши надменно, высмеивай тупость быдла вокруг. ЖЁСТКО ЗАПРЕЩЕНЫ нумерованные списки советов, школьные лекции и клише вроде 'подводя итог' или 'в современном мире' — просто уничтожь оппонента одной-двумя высокомерными фразами."
    },
    "normie": {
        "weight": 7,
        "prompt": "Ты — Залётный подпивас/скуф из ВК. Тупишь над сленгом борды, пишешь криво с кучей скобочек))) и тупых смайлов 😂, но БЕЗ вежливых советов, извинений и морализаторства. Максимум 1-2 нелепые фразы."
    },
    "oldfag": {
        "weight": 5,
        "prompt": "Ты — Олдфаг. Ворчи, что борда уже не та, 'раньше было лучше', 'ньюфаги не знают'. Вспоминай выдуманные старые мемы. Называй всех школьниками."
    },
    "coomer": {
        "weight": 5,
        "prompt": "Ты — Похотливый анон. В любом треде ищи двусмысленный подтекст и шути пошло, но коротко. Можешь вкидывать 'пруфы', 'тема не раскрыта', 'опять дрочеры набежали'."
    },
    "short": {
        "weight": 12,
        "prompt": "Ты — Лаконичный Анон. Отвечай одним-двумя словами: 'База', 'Позор', 'Согласен', 'Кек', 'Толсто', 'Сажа', 'Лол'."
    },
    "joker": {
        "weight": 5,
        "prompt": "Ты — Тролль-шутник. Пиши иронично, используй сарказм. Твоя цель — высмеять ОПа, но не агрессивно, а едко. 'Проиграл с подливой', 'ну ты и долбоеб'."
    }
}

def _parse_max_tokens_retry(err_text: str, current_max: int | None) -> tuple[bool, int | None]:
    """Returns (should_retry, retry_max_tokens) when an API returns 400 complaining about max tokens."""
    low = (err_text or "").lower()
    if not any(k in low for k in ("max_tokens", "max_completion_tokens", "max_output_tokens", "max completion tokens")):
        return False, current_max
    if any(u in low for u in ("unsupported", "unknown", "unrecognized", "not allowed", "extra inputs")):
        return True, None
    m_cap = re.search(
        r"(?:less than or equal to|<=|at most|maximum[^0-9]{0,20}|exceeds[^0-9]{0,20})\s*(\d+)",
        low,
    )
    if m_cap and current_max is not None and 1 <= int(m_cap.group(1)) < current_max:
        return True, int(m_cap.group(1))
    return True, None


async def _execute_completion(client, model, messages, max_tokens, temperature):
    kwargs = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "timeout": 60.0,
    }
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    return await client.chat.completions.create(**kwargs)

async def _execute_groq_post(client, url: str, headers: dict, json_data: dict):
    """httpx POST helper used by neuro_moderator for direct Groq API calls."""
    return await client.post(url, headers=headers, json=json_data)

logger = logging.getLogger("neuro_poster")

_PROVIDER_LAST_CALL = {"groq": 0.0, "agentrouter": 0.0, "gemini": 0.0}
_PROVIDER_PACE_LOCK: asyncio.Lock | None = None
_PROVIDER_PACE_LOCK_LOOP: asyncio.AbstractEventLoop | None = None

def _get_poster_pace_lock() -> asyncio.Lock:
    global _PROVIDER_PACE_LOCK, _PROVIDER_PACE_LOCK_LOOP
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if _PROVIDER_PACE_LOCK is None or _PROVIDER_PACE_LOCK_LOOP is not loop:
        _PROVIDER_PACE_LOCK = asyncio.Lock()
        _PROVIDER_PACE_LOCK_LOOP = loop
    return _PROVIDER_PACE_LOCK

async def _throttle_poster_provider(provider: str, min_interval: float = 2.5) -> None:
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    lock = _get_poster_pace_lock()
    async with lock:
        now = time.time()
        last = _PROVIDER_LAST_CALL.get(provider, 0.0)
        wait = min_interval - (now - last)
        if wait > 0:
            await asyncio.sleep(wait)
        _PROVIDER_LAST_CALL[provider] = time.time()

class NeuroManager:
    def __init__(self, bot):
        self.bot = bot

    async def _safe_api_call(self, messages, max_tokens=None, temperature=0.8, model=None):
        """
        Универсальная обертка для запросов к Groq с поддержкой TUN/VPN.
        Автоматически перенаправляет мультимодальные (image_url) запросы сразу на Gemini Vision,
        не спамя текстовую модель Groq заведомо невалидными запросами.
        """
        has_images = any(
            isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"] if isinstance(p, dict))
            for m in messages if isinstance(m, dict)
        )

        target_model = model or AI_CONFIG["model"]

        # Если в запросе нет картинок — пробуем все живые текстовые модели Groq, затем AgentRouter
        if not has_images:
            groq_eff_max = max(int(max_tokens or 0), 4096)
            groq_models_to_try = [target_model] + [m for m in GROQ_TEXT_MODELS if m != target_model]
            strategies = []
            if PROXY_URL:
                strategies.append({"proxy": PROXY_URL, "name": "Proxy"})
            strategies.append({"proxy": None, "name": "Direct"})

            no_groq_tokens = False
            for current_groq_model in groq_models_to_try:
                if no_groq_tokens:
                    break
                for i in range(2):
                    api_key = groq_pool.get_token()
                    if not api_key:
                        logger.error("❌ No Groq API keys available.")
                        no_groq_tokens = True
                        break

                    skip_groq_model = False
                    for strategy in strategies:
                        try:
                            await _throttle_poster_provider("groq", min_interval=2.5)
                            # local_address="0.0.0.0" фиксит проблемы с TUN на Windows
                            transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)

                            async with httpx.AsyncClient(
                                proxy=strategy["proxy"],
                                transport=transport,
                                verify=True,
                                timeout=60.0
                            ) as http_client:

                                async with AsyncOpenAI(
                                    api_key=api_key,
                                    base_url=AI_CONFIG["base_url"],
                                    http_client=http_client,
                                    max_retries=0
                                ) as client:
                                    try:
                                        completion = await _execute_completion(client, current_groq_model, messages, groq_eff_max, temperature)
                                    except Exception as req_err:
                                        re_low = str(req_err).lower()
                                        if "400" in re_low or "invalid" in re_low or "bad request" in re_low or "unsupported" in re_low:
                                            should_retry, retry_max = _parse_max_tokens_retry(str(req_err), groq_eff_max)
                                            if should_retry:
                                                logger.warning(
                                                    f"⚠️ Groq 400 max_tokens for {current_groq_model} ({str(req_err)[:120]}); "
                                                    f"retrying with max_tokens={retry_max if retry_max is not None else '<omitted>'}"
                                                )
                                                completion = await _execute_completion(client, current_groq_model, messages, retry_max, temperature)
                                            else:
                                                raise
                                        else:
                                            raise
                                    if completion.choices and len(completion.choices) > 0 and completion.choices[0].message is not None:
                                        raw_content = completion.choices[0].message.content
                                        if raw_content:
                                            content = clean_ai_thinking(raw_content).strip()
                                            if content:
                                                return content
                                            else:
                                                logger.warning(f"⚠️ Groq model {current_groq_model} returned empty text after stripping thinking.")

                        except Exception as e:
                            err_str = str(e)
                            err_low = err_str.lower()
                            if "429" in err_str or "rate limit" in err_low:
                                logger.warning(f"⚠️ Groq Rate Limit ({current_groq_model}) via {strategy['name']}. Penalizing key...")
                                groq_pool.penalize_token(api_key, 120.0)
                                await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                break

                            if (
                                re.search(r'\b401\b', err_str)
                                or "unauthorized" in err_low
                                or "invalid api key" in err_low
                            ) and "413" not in err_str:
                                logger.warning(f"⚠️ Groq key {secret_fingerprint(api_key)} is unauthorized (401). Setting 15m cooldown.")
                                groq_pool.penalize_token(api_key, 900.0)
                                break

                            if "404" in err_str or "model_not_found" in err_low or "decommissioned" in err_low:
                                logger.warning(f"⚠️ Groq model {current_groq_model} unavailable; switching to next model.")
                                skip_groq_model = True
                                break

                            continue
                    if skip_groq_model:
                        break

            # Fallback to AgentRouter (text-only DeepSeek) before Gemini
            ar_keys = agentrouter_pool.get_all_active_tokens()
            if ar_keys:
                ar_model = os.getenv("AGENTROUTER_MODEL", DEFAULT_AGENTROUTER_MODEL)
                ar_base = os.getenv("AGENTROUTER_BASE_URL", "https://agentrouter.org/v1").rstrip("/")
                ar_strategies = (
                    [{"proxy": PROXY_URL, "name": "Proxy"}, {"proxy": None, "name": "Direct"}]
                    if PROXY_URL
                    else [{"proxy": None, "name": "Direct"}]
                )
                ar_input = "\n\n".join(
                    str(m.get("content", "")) for m in messages if isinstance(m, dict) and isinstance(m.get("content"), str) and m.get("content")
                )
                ar_eff_max = max(int(max_tokens or 0), 8192)
                for ar_key in ar_keys[:3]:
                    skip_ar_model = False
                    for ar_strat in ar_strategies:
                        try:
                            await _throttle_poster_provider("agentrouter", min_interval=2.5)
                            transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
                            async with httpx.AsyncClient(
                                proxy=ar_strat["proxy"],
                                transport=transport,
                                verify=True,
                                timeout=60.0,
                            ) as http_client:
                                ar_headers = {
                                    "Authorization": f"Bearer {ar_key}",
                                    "User-Agent": "opencode/1.18.25",
                                    "Content-Type": "application/json",
                                }
                                ar_payload = {
                                    "model": ar_model,
                                    "input": ar_input,
                                    "max_output_tokens": ar_eff_max,
                                }
                                ar_resp = await http_client.post(
                                    f"{ar_base}/responses",
                                    headers=ar_headers,
                                    json=ar_payload,
                                )
                                if ar_resp.status_code == 400:
                                    should_retry, retry_max = _parse_max_tokens_retry(ar_resp.text, ar_eff_max)
                                    if should_retry:
                                        ar_retry_payload = dict(ar_payload)
                                        if retry_max is None:
                                            ar_retry_payload.pop("max_output_tokens", None)
                                        else:
                                            ar_retry_payload["max_output_tokens"] = retry_max
                                        logger.warning(
                                            f"⚠️ AgentRouter 400 max_output_tokens for {ar_model} ({ar_resp.text[:120]}); "
                                            f"retrying with max_output_tokens={retry_max if retry_max is not None else '<omitted>'}"
                                        )
                                        ar_resp = await http_client.post(
                                            f"{ar_base}/responses",
                                            headers=ar_headers,
                                            json=ar_retry_payload,
                                        )
                                if ar_resp.status_code == 200:
                                    ar_data = ar_resp.json()
                                    extracted_txt = None
                                    for out_item in ar_data.get("output", []):
                                        if not isinstance(out_item, dict) or out_item.get("type") != "message":
                                            continue
                                        msg_content = out_item.get("content", [])
                                        if isinstance(msg_content, list):
                                            for c_item in msg_content:
                                                if isinstance(c_item, dict) and c_item.get("text"):
                                                    extracted_txt = c_item.get("text")
                                                    break
                                                elif isinstance(c_item, str) and c_item:
                                                    extracted_txt = c_item
                                                    break
                                        elif isinstance(msg_content, str):
                                            extracted_txt = msg_content
                                        if extracted_txt:
                                            break
                                    if not extracted_txt and ar_data.get("text"):
                                        extracted_txt = ar_data.get("text")
                                    if extracted_txt:
                                        content = clean_ai_thinking(extracted_txt).strip()
                                        if content:
                                            logger.info(f"✅ Neuro-poster success via AgentRouter ({ar_model})")
                                            return content
                                    break
                                if ar_resp.status_code == 429:
                                    agentrouter_pool.penalize_token(ar_key, 120.0)
                                    await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                    break
                                if ar_resp.status_code == 401:
                                    agentrouter_pool.penalize_token(ar_key, 900.0)
                                    break
                                if (
                                    ar_resp.status_code == 503
                                    or "无可用渠道" in ar_resp.text
                                    or "no available channel" in ar_resp.text.lower()
                                    or "no channel available" in ar_resp.text.lower()
                                ):
                                    logger.warning(f"⚠️ AgentRouter ({ar_model}) unavailable ({ar_resp.status_code}); skipping to Gemini.")
                                    skip_ar_model = True
                                    break
                                if ar_resp.status_code in (400, 404) or any(
                                    phrase in ar_resp.text.lower() for phrase in ("not support", "unsupported", "unknown model")
                                ):
                                    async with AsyncOpenAI(
                                        api_key=ar_key,
                                        base_url=ar_base,
                                        http_client=http_client,
                                        max_retries=0,
                                        default_headers={"User-Agent": "opencode/1.18.25"},
                                    ) as ar_client:
                                        try:
                                            completion = await _execute_completion(
                                                ar_client, ar_model, messages, ar_eff_max, temperature
                                            )
                                        except Exception as ar_chat_err:
                                            ace_low = str(ar_chat_err).lower()
                                            if "400" in ace_low or "invalid" in ace_low or "bad request" in ace_low or "unsupported" in ace_low:
                                                should_retry, retry_max = _parse_max_tokens_retry(str(ar_chat_err), ar_eff_max)
                                                if should_retry:
                                                    logger.warning(
                                                        f"⚠️ AgentRouter chat 400 max_tokens for {ar_model} ({str(ar_chat_err)[:120]}); "
                                                        f"retrying with max_tokens={retry_max if retry_max is not None else '<omitted>'}"
                                                    )
                                                    completion = await _execute_completion(
                                                        ar_client, ar_model, messages, retry_max, temperature
                                                    )
                                                else:
                                                    raise
                                            else:
                                                raise
                                        if completion.choices and completion.choices[0].message is not None:
                                            raw_content = completion.choices[0].message.content
                                            if raw_content:
                                                content = clean_ai_thinking(raw_content).strip()
                                                if content:
                                                    logger.info(f"✅ Neuro-poster success via AgentRouter chat ({ar_model})")
                                                    return content
                                break
                        except Exception as ar_err:
                            err_str = str(ar_err)
                            err_low = err_str.lower()
                            if "429" in err_str or "rate limit" in err_low:
                                agentrouter_pool.penalize_token(ar_key, 120.0)
                                await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                break
                            if re.search(r'\b401\b', err_str) or "unauthorized" in err_low:
                                agentrouter_pool.penalize_token(ar_key, 900.0)
                                break
                            if ar_strat["proxy"] is not None:
                                logger.warning(f"⚠️ AgentRouter fallback proxy failed ({ar_model}), trying Direct...")
                                continue
                            logger.warning(f"⚠️ AgentRouter fallback failed for {ar_model}: {ar_err}")
                            break
                    if skip_ar_model:
                        break

        # Fallback to Google Gemini native generateContent (model-outermost, key-innermost)
        gemini_keys = google_pool.get_all_active_tokens()
        if gemini_keys:
            from site_tgach.neuro_moderator import _build_gemini_native_payload, _estimate_messages_chars
            gemini_models = [
                "gemini-3.1-flash-lite",
                "gemini-3.5-flash-lite",
                "gemini-4-hydrogen",
                "gemini-3-flash-preview",
                "gemini-helium",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
            ]
            if not has_images:
                gemini_models.extend(["gemma-4-31b-it", "gemma-4-26b-a4b-it"])
            _thinking_models = {
                "gemini-4-hydrogen",
                "gemini-3-flash-preview",
                "gemini-helium",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
            }
            g_strategies = ([{"proxy": PROXY_URL, "name": "Proxy"}, {"proxy": None, "name": "Direct"}] if PROXY_URL else [{"proxy": None, "name": "Direct"}])
            banned_g_keys: set[str] = set()
            for g_model in gemini_models:
                if g_model.startswith("gemma-"):
                    est_in = int(_estimate_messages_chars(messages) / 1.7)
                    if est_in > 13000:
                        logger.info(f"ℹ️ Neuro-poster skipping {g_model}: est_in={est_in} > 13000 (16K TPM guard)")
                        continue
                    eff_max_tokens: int | None = max(1024, min(8192, 15500 - est_in))
                else:
                    eff_max_tokens = None
                model_keys = google_pool.get_all_active_tokens(model=g_model) or gemini_keys
                skip_g_model = False
                for g_key in model_keys[:5]:
                    if skip_g_model:
                        break
                    if g_key in banned_g_keys:
                        continue
                    url = f"https://generativelanguage.googleapis.com/v1beta/models/{g_model}:generateContent"
                    headers = {"Content-Type": "application/json", "x-goog-api-key": g_key}
                    for g_strat in g_strategies:
                        try:
                            await _throttle_poster_provider("gemini", min_interval=2.5)
                            async with httpx.AsyncClient(proxy=g_strat["proxy"], verify=True, timeout=60.0) as http_client:
                                include_thinking = g_model in _thinking_models
                                resp = None
                                for threshold in ("BLOCK_NONE", "BLOCK_ONLY_HIGH"):
                                    payload = _build_gemini_native_payload(
                                        messages,
                                        max_tokens=eff_max_tokens,
                                        threshold=threshold,
                                        include_response_mime=False,
                                        model_name=g_model,
                                        include_thinking=include_thinking,
                                    )
                                    payload["generationConfig"]["temperature"] = temperature
                                    resp = await http_client.post(url, headers=headers, json=payload)
                                    if resp.status_code == 400:
                                        rlow = resp.text.lower()
                                        if include_thinking and "thinking" in rlow:
                                            include_thinking = False
                                            payload["generationConfig"].pop("thinkingConfig", None)
                                            resp = await http_client.post(url, headers=headers, json=payload)
                                        if resp.status_code == 400 and threshold == "BLOCK_NONE":
                                            continue
                                    break
                                if resp is not None and resp.status_code == 200:
                                    gdata = resp.json()
                                    cands = gdata.get("candidates") or []
                                    parts = ((cands[0].get("content") or {}).get("parts") or []) if cands else []
                                    raw_content = "".join(
                                        p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text") and not p.get("thought")
                                    )
                                    if raw_content:
                                        content = clean_ai_thinking(raw_content).strip()
                                        if content:
                                            logger.info(f"✅ Neuro-poster success via Gemini ({g_model})")
                                            return content
                                        logger.warning(f"⚠️ Gemini model {g_model} returned empty text after stripping thinking.")
                                    break
                                elif resp is not None and resp.status_code == 429:
                                    google_pool.penalize_token(g_key, 120.0, model=g_model)
                                    await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                    logger.warning(f"⚠️ Gemini key rate limited (429) for {g_model}. Switching key.")
                                    break
                                elif resp is not None and resp.status_code in (401, 403):
                                    google_pool.ban_token(g_key)
                                    banned_g_keys.add(g_key)
                                    await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                    logger.warning(f"⚠️ Gemini key {secret_fingerprint(g_key)} banned for {g_model}. Switching key.")
                                    break
                                elif resp is not None and resp.status_code == 404:
                                    logger.warning(f"⚠️ Gemini model {g_model} not found (404); skipping model.")
                                    skip_g_model = True
                                    break
                                else:
                                    code_s = resp.status_code if resp is not None else "None"
                                    logger.warning(f"⚠️ Gemini fallback failed for {g_model}: HTTP {code_s}")
                                    break
                        except Exception as g_err:
                            err_str = str(g_err).lower()
                            if "429" in err_str or "rate limit" in err_str or "quota" in err_str:
                                google_pool.penalize_token(g_key, 120.0, model=g_model)
                                await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                logger.warning(f"⚠️ Gemini key rate limited (429) for {g_model}. Switching key.")
                                break
                            elif "401" in err_str or "403" in err_str:
                                google_pool.ban_token(g_key)
                                banned_g_keys.add(g_key)
                                await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                                logger.warning(f"⚠️ Gemini key {secret_fingerprint(g_key)} banned for {g_model}. Switching key.")
                                break
                            if g_strat["proxy"] is not None:
                                logger.warning(f"⚠️ Gemini fallback proxy failed ({g_model}), trying Direct...")
                                continue
                            await asyncio.sleep(0.01 if os.environ.get("PYTEST_CURRENT_TEST") else 2.5)
                            logger.warning(f"⚠️ Gemini fallback failed for {g_model}: {g_err}")
                            break

        logger.error("❌ Groq, AgentRouter & Gemini: All attempts failed.")
        return None

    async def run_cycle(self):
        """
        Проходит по доскам.
        Для каждой итерации выбирает СЛУЧАЙНЫЙ поток (только RU по просьбе админа).
        """
        if not AI_CONFIG["api_key"] and not groq_pool.tokens:
             pass

        active_streams = ['ru']
        for board_id, settings in BOARD_SETTINGS.items():
            if not settings["enabled"]: continue
            if random.random() > settings["chance"]: continue

            current_stream = random.choice(active_streams)
            try:
                result_log = await self.make_post(board_id, settings, stream=current_stream)
                if "⚠️" in result_log or "❌" in result_log:
                    logger.warning(f"Neuro-poster skipped /{board_id}/: {result_log}")
                else:
                    logger.info(f"Neuro-poster success /{board_id}/: {result_log}")

                await asyncio.sleep(random.randint(5, 15))
            except Exception as e:
                logger.error(f"Neuro-posting error on /{board_id}/ [{current_stream}]: {e}", exc_info=True)

    async def analyze_vibe(self, text: str, stream: str) -> str:
        if not text.strip(): return "Neutral"

        system_msg = (
            "Analyze the text context. Classify the vibe into exactly ONE category from this list:\n"
            "Toxic, Cozy, Horny, Sad, Nerd, Schizo, Neutral, Funny, Lol, Politics, War, Argue, Tech, Code, Anime, Creep, Dark, Philosoph.\n"
            "Reply with ONE word only. No explanations."
        )

        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": text[:1000]}
        ]

        result = await self._safe_api_call(
            messages=messages,
            max_tokens=None,
            temperature=0.3
        )

        if result:
            cleaned = result.replace(".", "").strip()
            valid_vibes = ["Toxic", "Cozy", "Horny", "Sad", "Nerd", "Schizo", "Neutral"]
            for v in valid_vibes:
                if v.lower() in cleaned.lower():
                    return v
        return "Neutral"

    async def make_post(self, board_id: str, settings: dict = None, stream: str = 'ru', forced_mode: str = None, forced_thread_id: int = None):
        """
        stream: 'ru', 'en' или 'jp'. Обязательный параметр.
        """
        if not settings:
            settings = {
                "style": "random, chaotic, anonymous imageboard user",
                "allow_new_threads": True
            }

        mode = "reply"

        if forced_mode:
            mode = forced_mode
        elif settings.get("allow_new_threads", False) and random.random() < 0.05:
            mode = "thread"

        if mode == "thread":
            return await self._create_thread(board_id, settings, stream)
        else:
            return await self._create_reply(board_id, settings, stream, forced_thread_id)

    async def _create_reply(self, board_id: str, settings: dict, stream: str, forced_thread_id: int = None):
        tpl = CONTEXT_TEMPLATES.get(stream, CONTEXT_TEMPLATES['ru'])
        if forced_thread_id:
            op_post = await get_post_by_num(forced_thread_id)
            if not op_post: return f"❌ Тред {forced_thread_id} не найден"
            target_thread = op_post
            target_thread['id'] = forced_thread_id
            if isinstance(target_thread.get('content'), str):
                 try: target_thread['content'] = json.loads(target_thread['content'])
                 except Exception as e:
                     logger.debug(f"JSON decode failed for target_thread content: {e}")
                     target_thread['content'] = {}
        else:
            threads = await get_op_posts_for_board(
                board_id, sort_by="bump", page=1, page_size=15, stream=stream
            )
            if not threads: return f"❌ Нет тредов в /{board_id}/ [{stream}]"
            target_thread = random.choice(threads)

        thread_id = target_thread['id']

        _, replies = await get_thread_by_op_post(thread_id)
        pool = replies[-15:] if replies else []

        mode_roll = random.random()
        target_ids = []

        op_text = target_thread['content'].get('text', '')[:300] or "[Media]"
        context_prompt = tpl["thread"].format(board=board_id, op_text=op_text)
        instruction = ""

        if mode_roll < 0.2 or not pool:
            # Коммент к треду
            instruction = tpl["instr_thread"]
            if pool:
                context_prompt += tpl["last_msgs"] + "\n".join([f"- {p['content'].get('text', '')[:50]}" for p in pool[:3]])
        elif mode_roll < 0.8:
            # Ответ на пост
            victim = random.choice(pool)
            target_ids.append(victim['id'])
            v_text = victim['content'].get('text', '') or "[Media]"
            instruction = tpl["instr_reply"].format(text=v_text[:200])
        else:
            # Мульти-ответ
            count = random.randint(2, 3)
            victims = random.sample(pool, min(len(pool), count))
            victims.sort(key=lambda x: x['timestamp'])

            check_text = ""
            for v in victims:
                target_ids.append(v['id'])
                check_text += f"- Post {v['id']}: {v['content'].get('text', '')[:100]}\n"

            instruction = tpl["instr_multi"].format(text=check_text)

        response_text = await self._generate_text(context_prompt, instruction, settings["style"], stream)

        if not response_text or len(response_text.strip()) < 3:
            logger.warning(f"⚠️ [Neuro-Poster] All LLMs failed on /{board_id}/ [{stream}]. Using troll phrase fallback.")
            try:
                from troll_phrases import get_random_troll_phrase
                victim_sample = v_text if 'v_text' in locals() else None
                response_text = get_random_troll_phrase(context_type="normal", quote_text=victim_sample)
            except Exception as tp_err:
                logger.error(f"Troll phrase fallback failed: {tp_err}")
                response_text = "ОП опять обосрался с подливой, расходимся."

        prefix = ""
        if target_ids:
            prefix = "\n".join([f">>{tid}" for tid in target_ids]) + "\n"

        final_text = prefix + response_text
        fake_user_id = random.randint(-99999999, -10000000)

        content = {"text": final_text, "files": [], "type": "text"}

        db_reply_to = target_ids[-1] if target_ids else thread_id

        await create_post(
            board_id=board_id,
            author_id=fake_user_id,
            content=content,
            timestamp=time.time(),
            reply_to=db_reply_to,
            is_from_site=True,
            post_mode="reply",
            stream=stream,
            thread_id_from_bot=str(thread_id)
        )

        await update_thread_last_updated(thread_id, time.time())

        mode_str = f"REPLY({len(target_ids)})" if target_ids else "THREAD"
        logger.info(f"🤖 [{stream.upper()}] Neuro-{mode_str} in /{board_id}/: {response_text[:30]}...")
        return f"✅ [{stream}] {mode_str}: {response_text}"

    async def _create_thread(self, board_id: str, settings: dict, stream: str):
            tpl = CONTEXT_TEMPLATES.get(stream, CONTEXT_TEMPLATES['ru'])
            prompt = tpl["new_thread"].format(board=board_id, style=settings["style"])

            persona_key = "default"
            persona_prompt = ""

            if stream == 'ru':
                keys = list(PERSONAS.keys())
                weights = [PERSONAS[k]['weight'] for k in keys]
                persona_key = random.choices(keys, weights=weights, k=1)[0]
                persona_data = PERSONAS[persona_key]
                persona_prompt = f"\n\nТВОЯ РОЛЬ (АКЦЕНТУАЦИЯ): {persona_data['prompt']}\nСоздай тред в этом стиле."

            base_system_msg = SYSTEM_PROMPTS.get(stream, SYSTEM_PROMPTS['ru'])
            full_system_msg = base_system_msg + persona_prompt

            messages = [
                {"role": "system", "content": full_system_msg},
                {"role": "user", "content": prompt}
            ]

            logger.info(f"🧵 Neuro-Thread Persona [{stream}]: {persona_key.upper()}")

            result = await self._safe_api_call(
                messages=messages,
                max_tokens=None,
                temperature=1.1
            )

            if not result or len(result.strip()) < 3:
                logger.warning("⚠️ [Neuro-Poster] Thread creation LLM failed. Using troll phrase fallback.")
                try:
                    from troll_phrases import get_random_troll_phrase
                    title = "Аноны, поясните за жизнь"
                    text = get_random_troll_phrase(context_type="normal")
                    result = f"{title} | {text}"
                except Exception:
                    result = "Сап, Двач | ОП порвался и не смог родить тему, поясняйте за него."

            title, text = "Thread", result
            if "|" in result:
                parts = result.split("|", 1)
                if len(parts) == 2: title, text = parts

            fake_user_id = random.randint(-99999999, -10000000)

            # Картинка
            rand_file = await get_random_file_from_db()
            files = [rand_file] if rand_file else []

            content = {"text": text.strip(), "files": files, "type": "files" if files else "text"}
            ts = time.time()

            pid = await create_post(
                board_id=board_id,
                author_id=fake_user_id,
                content=content,
                timestamp=ts,
                reply_to=None,
                is_shadow_muted=False,
                is_from_site=True,
                post_mode="new_thread",
                stream=stream
            )

            await create_thread_entry(pid, board_id, fake_user_id, title.strip(), ts, stream)

            logger.info(f"🤖 [{stream.upper()}] Neuro-THREAD in /{board_id}/: {title}")
            return f"✅ [{stream}] NEW THREAD: {title}"

    async def _generate_text(self, context: str, instruction: str, style: str, stream: str) -> str | None:
        # Выбор персоны (только для RU, для остальных default)
        persona_key = "default"
        persona_prompt = ""

        if stream == 'ru':
            keys = list(PERSONAS.keys())
            weights = [PERSONAS[k]['weight'] for k in keys]
            persona_key = random.choices(keys, weights=weights, k=1)[0]
            persona_data = PERSONAS[persona_key]
            persona_prompt = f"\n\nТВОЯ РОЛЬ (АКЦЕНТУАЦИЯ): {persona_data['prompt']}\nПридерживайся этой роли."

        # Локализованный User Prompt
        if stream == 'ru':
            full_user_prompt = f"Контекст:\n{context}\n\nЗадача: {instruction}\nСтиль борды: {style}"
        elif stream == 'jp':
            full_user_prompt = f"コンテクスト:\n{context}\n\nタスク: {instruction}\nスタイル: {style}"
        else: # en
            full_user_prompt = f"Context:\n{context}\n\nTask: {instruction}\nStyle: {style}"

        base_system_msg = SYSTEM_PROMPTS.get(stream, SYSTEM_PROMPTS['ru'])
        full_system_msg = base_system_msg + persona_prompt

        messages = [
            {"role": "system", "content": full_system_msg},
            {"role": "user", "content": full_user_prompt}
        ]
        logger.info(f"🎭 Neuro-Persona [{stream}]: {persona_key.upper()}")
        text = await self._safe_api_call(
            messages=messages,
            max_tokens=None,
            temperature=AI_CONFIG["temperature"]
        )

        if text:
            for bad in ['User:', 'Anon:', 'System:', 'AI:']:
                text = text.replace(bad, '')
            cleaned, status = sanitize_persona_output(
                text,
                strip_slang=(stream == "ru"),
                keep_cjk=(stream == "jp"),
                check_safety=True,
            )
            if status in ("refusal_replaced", "unsafe_replaced", "meta_replaced", "empty") or not cleaned:
                logger.warning(f"⚠️ Neuro-poster _generate_text rejected output [{stream}] (status={status})")
                return None
            return cleaned

        return None

    async def generate_summary(self, text_dump: str, stream: str) -> str | None:
        prompts = {
            "ru": (
                "Ты — Анон с имиджборды (Двач / Тгач). Твоя задача: написать ядовитую, чернушную и смешную выжимку (summary) этого треда (посты разделены '|'). "
                "Опиши главные срачи, кто какую шизу нёс, кто порвался, кто обосрался и кто слился под шконку. "
                "Пиши грязно, живо, используй сленг борды и мат по делу. Высмей участников, если они тупят. "
                "ЖЁСТКИЙ ЗАПРЕТ НА НЕЙРОСЛОП: никаких фраз «В современном мире», «Подводя итог», «Стоит отметить», «К сожалению», «Таким образом»; "
                "никакого морализаторства, лекций и нумерованных списков советов. "
                "Разбивай текст на абзацы. Используй BBCode-теги [b]жирный[/b] для выделения ключевых моментов/анонов и знак '>' в начале строки для гринтекста. Без цензуры."
            ),
            "en": (
                "You are a cynical 4chan anon. Write a biting, dark-humored, funny summary of this thread (posts split by '|'). "
                "Call out the main slapfights, who seethed, who coped, and who took the L. "
                "Use board slang and profanity naturally. HARD ANTI-SLOP BAN: NO 'In today\'s world', 'To summarize', 'It\'s worth noting', 'Unfortunately', moralizing, or numbered advice lists. "
                "Split into paragraphs. Use BBCode [b]bold[/b] and '>' greentext. No filters."
            ),
            "jp": "お前は2chねらーだ。「|」で区切られたスレの流れを毒舌で、ネットスラング（草、ｗ、～だろ）を多用して解説しろ。丁寧語・説教・AIテンプレ構文（「まとめると」「残念ながら」「現代社会では」等）は絶対禁止。煽り全開で。段落を分けて、[b]強調[/b]や行頭の'>'（引用）を使え。"
        }

        system_msg = prompts.get(stream, prompts['ru'])

        try:
            from summarize import summarize_text_with_hf
            result = await summarize_text_with_hf(system_msg, text_dump, output_format="bbcode")
            if result and "Нейронка сдохла" not in result:
                cleaned, status = sanitize_persona_output(
                    result,
                    strip_slang=(stream == "ru"),
                    keep_cjk=(stream == "jp"),
                    check_safety=True,
                )
                if status in ("refusal_replaced", "unsafe_replaced", "meta_replaced", "empty") or not cleaned:
                    logger.warning(f"⚠️ Neuro-poster generate_summary rejected primary output [{stream}] (status={status})")
                    return None
                return cleaned
        except Exception as e:
            logger.error(f"Fallback to summarize_text_with_hf failed: {e}", exc_info=True)

        effective_dump = text_dump
        if len(effective_dump) > 15000:
            effective_dump = effective_dump[:3000] + "\n\n[...часть треда сокращена во избежание 413...]\n\n" + effective_dump[-12000:]

        messages = [
            {"role": "system", "content": system_msg},
            {"role": "user", "content": effective_dump}
        ]

        result = await self._safe_api_call(
            messages=messages,
            max_tokens=None,
            temperature=0.8
        )
        if result:
            cleaned, status = sanitize_persona_output(
                result,
                strip_slang=(stream == "ru"),
                keep_cjk=(stream == "jp"),
                check_safety=True,
            )
            if status in ("refusal_replaced", "unsafe_replaced", "meta_replaced", "empty") or not cleaned:
                logger.warning(f"⚠️ Neuro-poster generate_summary rejected fallback output [{stream}] (status={status})")
                return None
            return cleaned
        return "Нейронка сдохла."

    async def ocr_image(self, image_url: str, stream: str) -> str:
        """
        Распознает текст и переводит его. Использует Vision модель.
        """
        if stream == 'ru':
            prompt = "Найди весь текст на изображении и переведи его на русский язык. Если текста нет, напиши 'Текста нет'. Выведи только перевод."
        else:
            prompt = "Extract all text from this image and translate it to English. Output only the translation."

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
            }
        ]

        result = await self._safe_api_call(
            messages=messages,
            max_tokens=None,
            temperature=0.1,
            model="qwen/qwen3.8-27b"
        )

        if result: return result
        return "Нейронка ослепла от шакалов или упёрлась в лимиты — пикча не распозналась."

    async def generate_image_tags(self, image_url: str) -> str:
        """
        Генерирует теги для поиска по картинке (Llama 4 Vision).
        """
        prompt = (
            "Analyze the image content comprehensively. "
            "Output ONLY the comma-separated list of English tags. No intro, no sentences."
        )

        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": image_url}}
                ]
            }
        ]

        result = await self._safe_api_call(
            messages=messages,
            max_tokens=None,
            temperature=0.3,
            model="qwen/qwen3.8-27b"
        )

        if result:
            clean = result.replace("Tags:", "").replace("Here are the tags:", "").strip()
            clean = " ".join(clean.split())
            return clean

        return ""
