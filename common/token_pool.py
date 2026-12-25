import os
import time
import random
import threading
import asyncio
from pathlib import Path


import re

def _clean_and_dedup_keys(*sources: str | list | tuple | set | None) -> list[str]:
    """
    Чистит, нормализует и строго дедуплицирует список API-ключей,
    сохраняя порядок первого появления.
    Удаляет лишние пробелы, кавычки, переводы строк и комментарии.
    """
    seen = set()
    result = []
    for src in sources:
        if not src:
            continue
        if isinstance(src, str):
            items = re.split(r'[,;\n\r]+', src)
        elif isinstance(src, (list, tuple, set)):
            items = src
        else:
            continue
        for item in items:
            k = str(item).strip().strip('"\'')
            if k and k not in seen and not k.startswith('#'):
                seen.add(k)
                result.append(k)
    return result


def _load_env_keys(env_vars: list[str], extra_files: list[str] = None) -> list[str]:
    """
    Загружает ключи из указанных файлов и переменных окружения, дедуплицируя их.
    Поддерживает синтаксис 'export VAR=...', 'VAR = ...', комментарии и переводы строк.
    """
    collected = []
    if extra_files:
        project_root = Path(__file__).resolve().parent.parent
        for fname in extra_files:
            fpath = project_root / fname
            if fpath.is_file():
                try:
                    with open(fpath, "r", encoding="utf-8") as f:
                        for line in f:
                            raw_line = line.strip()
                            if not raw_line or raw_line.startswith("#"):
                                continue
                            if raw_line.startswith("export "):
                                raw_line = raw_line[7:].strip()
                            for var in env_vars:
                                prefix = f"{var}="
                                if raw_line.startswith(prefix) or (raw_line.startswith(var) and "=" in raw_line and raw_line.split("=", 1)[0].strip() == var):
                                    val = raw_line.split("=", 1)[1].strip()
                                    collected.append(val)
                except Exception:
                    pass

    for var in env_vars:
        val = os.getenv(var, "")
        if val:
            collected.append(val)

    return _clean_and_dedup_keys(*collected)


class TokenRotator:
    """
    Потокобезопасный и асинхронный ротатор API-ключей (Round-Robin) с:
    - строгой дедупликацией
    - защитой от спама (минимальный интервал между вызовами одного и того же ключа)
    - временным штрафом при ошибках (429 Rate Limit) с сортировкой по скорейшему выходу из кулдауна
    - перманентным баном при 401/403 и возможностью явного разбана (unban_token)
    - очисткой устаревшего состояния и автоматическим разбаном при явном обновлении set_tokens
    """
    def __init__(self, raw: str | list[str] = "", min_interval: float = 2.5, name: str = "TokenPool"):
        self.name = name
        self.min_interval = min_interval
        self._lock = threading.Lock()
        self.tokens: list[str] = _clean_and_dedup_keys(raw)
        self._index: int = 0
        self._last_used: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._model_cooldown_until: dict[tuple[str, str], float] = {}
        self._banned: set[str] = set()
        self._banned_until: dict[str, float] = {}

    @staticmethod
    def _clean_token_str(token: str) -> str:
        return str(token or "").strip().strip('"\'')

    def set_tokens(self, raw: str | list[str]):
        with self._lock:
            new_tokens = _clean_and_dedup_keys(raw)
            # Если ключи явно переданы заново (например, админ обновил .env), снимаем бан с переданных
            for tok in new_tokens:
                self._banned.discard(tok)
                self._banned_until.pop(tok, None)
            self.tokens = new_tokens
            if self._index >= len(self.tokens):
                self._index = 0
            # Очистка устаревших кулдаунов и временных банов токенов, которых больше нет в пуле
            valid_set = set(self.tokens)
            self._banned_until = {k: v for k, v in self._banned_until.items() if k in valid_set}
            self._cooldown_until = {k: v for k, v in self._cooldown_until.items() if k in valid_set}
            self._model_cooldown_until = {
                (k, m): v for (k, m), v in self._model_cooldown_until.items() if k in valid_set
            }
            self._last_used = {k: v for k, v in self._last_used.items() if k in valid_set}

    def add_token(self, token: str):
        with self._lock:
            clean = self._clean_token_str(token)
            if clean and clean not in self.tokens and clean not in self._banned:
                self.tokens.append(clean)

    def remove_token(self, token: str):
        with self._lock:
            clean = self._clean_token_str(token)
            if clean in self.tokens:
                self.tokens.remove(clean)
            if clean:
                self._banned.add(clean)
            self._banned_until.pop(clean, None)
            self._cooldown_until.pop(clean, None)
            for km in [k for k in self._model_cooldown_until if k[0] == clean]:
                self._model_cooldown_until.pop(km, None)
            self._last_used.pop(clean, None)
            if self._index >= len(self.tokens):
                self._index = 0

    def _prune_expired_bans(self, now: float):
        if not self._banned_until:
            return
        expired = [t for t, until in self._banned_until.items() if now >= until]
        for t in expired:
            self._banned_until.pop(t, None)
            self._banned.discard(t)
            if t not in self.tokens:
                self.tokens.append(t)

    def ban_token(self, token: str, duration: float = 3600.0):
        with self._lock:
            clean = self._clean_token_str(token)
            if not clean:
                return
            if clean in self.tokens:
                self.tokens.remove(clean)
            self._banned.add(clean)
            self._banned_until[clean] = time.time() + float(duration)
            self._cooldown_until.pop(clean, None)
            for km in [k for k in self._model_cooldown_until if k[0] == clean]:
                self._model_cooldown_until.pop(km, None)
            self._last_used.pop(clean, None)
            if self._index >= len(self.tokens):
                self._index = 0

    def unban_token(self, token: str) -> bool:
        """Снимает бан с токена и возвращает его в активный пул."""
        with self._lock:
            clean = self._clean_token_str(token)
            was_banned = clean in self._banned or clean in self._banned_until
            self._banned.discard(clean)
            self._banned_until.pop(clean, None)
            self._cooldown_until.pop(clean, None)
            for km in [k for k in self._model_cooldown_until if k[0] == clean]:
                self._model_cooldown_until.pop(km, None)
            if clean and clean not in self.tokens:
                self.tokens.append(clean)
            return was_banned

    def get_banned_tokens(self) -> set[str]:
        with self._lock:
            return set(self._banned)

    def _effective_cooldown_until_locked(self, token: str, model: str | None = None) -> float:
        cd = self._cooldown_until.get(token, 0.0)
        if model:
            cd = max(cd, self._model_cooldown_until.get((token, str(model)), 0.0))
        return cd

    def get_token_cooldown_until(self, token: str, model: str | None = None) -> float:
        clean = self._clean_token_str(token)
        if not clean:
            return 0.0
        with self._lock:
            return self._effective_cooldown_until_locked(clean, model=model)

    def is_token_on_cooldown(self, token: str, model: str | None = None) -> bool:
        return self.get_token_cooldown_until(token, model=model) > time.time()

    def penalize_token(self, token: str, duration: float = 60.0, model: str | None = None):
        """Накладывает штрафной кулдаун на ключ (глобально или гранулярно для конкретной модели)."""
        clean = self._clean_token_str(token)
        if not clean:
            return
        until = time.time() + float(duration)
        with self._lock:
            if model:
                km = (clean, str(model))
                self._model_cooldown_until[km] = max(self._model_cooldown_until.get(km, 0.0), until)
            else:
                self._cooldown_until[clean] = max(self._cooldown_until.get(clean, 0.0), until)

    def get_token(self, model: str | None = None) -> str | None:
        """
        Классический честный Round-Robin выбор ключа.
        Пропускает забаненные токены и приоритезирует токены, не находящиеся на штрафном кулдауне.
        """
        with self._lock:
            self._prune_expired_bans(time.time())
            active = [t for t in self.tokens if t not in self._banned]
            if not active:
                return None
            now = time.time()
            ready = [t for t in active if self._effective_cooldown_until_locked(t, model) <= now]
            candidates = ready if ready else active
            token = candidates[self._index % len(candidates)]
            self._index = (self._index + 1) % len(candidates)
            self._last_used[token] = now
            return token

    def get_random(self, model: str | None = None) -> str | None:
        with self._lock:
            self._prune_expired_bans(time.time())
            active = [t for t in self.tokens if t not in self._banned]
            if not active:
                return None
            now = time.time()
            ready = [t for t in active if self._effective_cooldown_until_locked(t, model) <= now]
            candidates = ready if ready else active
            return random.choice(candidates)

    def get_all_active_tokens(self, model: str | None = None) -> list[str]:
        """
        Возвращает все активные дедуплицированные токены в порядке очереди.
        Автоматически сдвигает указатель (Round-Robin ротация) на каждом вызове,
        чтобы распределять нагрузку по всему пулу ключей равномерно, а не долбить первый ключ.
        Приоритезирует готовые токены, а остывающие сортирует по времени скорейшего завершения кулдауна.
        """
        with self._lock:
            self._prune_expired_bans(time.time())
            active = [t for t in self.tokens if t not in self._banned]
            if not active:
                return []
            now = time.time()
            ready = [t for t in active if self._effective_cooldown_until_locked(t, model) <= now]
            cooling = [t for t in active if self._effective_cooldown_until_locked(t, model) > now]

            if ready:
                idx = self._index % len(ready)
                self._index = (self._index + 1) % len(ready)
                # Остывающие токены сортируем по времени до окончания кулдауна (скорейшие первыми)
                sorted_cooling = sorted(cooling, key=lambda t: self._effective_cooldown_until_locked(t, model))
                return ready[idx:] + ready[:idx] + sorted_cooling
            else:
                # Если все в кулдауне, сортируем по времени скорейшего выхода
                return sorted(active, key=lambda t: self._effective_cooldown_until_locked(t, model))

    async def acquire_token_async(self, min_interval: float | None = None, max_wait: float = 15.0, model: str | None = None) -> tuple[str | None, float]:
        """
        Асинхронный умный выбор токена:
        1. Ищет токен, у которого истек штраф (429) и прошло не менее min_interval секунд с последнего запроса.
        2. Если все токены сейчас 'отдыхают', вычисляет минимальную необходимую паузу и делает sleep.
        3. Возвращает (выбранный_токен, время_ожидания_в_секундах).
        """
        interval = min_interval if min_interval is not None else self.min_interval

        selected_token = None
        wait_time = 0.0
        now = time.time()

        with self._lock:
            self._prune_expired_bans(now)
            active = [t for t in self.tokens if t not in self._banned]
            if not active:
                return None, 0.0

            # 1. Поиск готового токена без ожидания
            for i in range(len(active)):
                idx = (self._index + i) % len(active)
                tok = active[idx]
                cd = self._effective_cooldown_until_locked(tok, model)
                last_u = self._last_used.get(tok, 0.0)

                if now >= cd and (now - last_u) >= interval:
                    selected_token = tok
                    self._index = (idx + 1) % len(active)
                    self._last_used[tok] = now
                    break

            # 2. Если все заняты/остывают — находим токен с минимальным временем ожидания
            if not selected_token:
                min_delay = float('inf')
                best_tok = None
                best_idx = 0
                for i in range(len(active)):
                    idx = (self._index + i) % len(active)
                    tok = active[idx]
                    cd = self._effective_cooldown_until_locked(tok, model)
                    last_u = self._last_used.get(tok, 0.0)

                    delay_cd = max(0.0, cd - now)
                    delay_rate = max(0.0, (last_u + interval) - now)
                    delay = max(delay_cd, delay_rate)

                    if delay < min_delay:
                        min_delay = delay
                        best_tok = tok
                        best_idx = idx

                if best_tok and min_delay <= max_wait:
                    selected_token = best_tok
                    wait_time = min_delay
                    self._index = (best_idx + 1) % len(active)
                    self._last_used[best_tok] = now + wait_time
                else:
                    return None, 0.0

        if wait_time > 0:
            await asyncio.sleep(wait_time)

        return selected_token, wait_time


class HfPairRotator:
    """
    Ротатор с умным чередованием (Interleaving).
    Равномерно распределяет нагрузку по разным репозиториям.
    
    Порядок выдачи:
    Repo1-Token1 -> Repo2-Token1 -> ... -> RepoN-Token1 -> 
    Repo1-Token2 -> Repo2-Token2 -> ... -> RepoN-Token2
    """
    def __init__(self):
        self._lock = threading.Lock()
        self._reload()

    def _reload(self):
        raw = os.getenv("HF_ACCOUNTS", "")
        repo_map = {}
        repos_order = []

        if raw:
            items = raw.split(',')
            for item in items:
                item = item.strip()
                if ':' in item:
                    parts = item.split(':', 1)
                    token = parts[0].strip()
                    repo = parts[1].strip()

                    if token and repo:
                        if repo not in repo_map:
                            repo_map[repo] = []
                            repos_order.append(repo)
                        if token not in repo_map[repo]:
                            repo_map[repo].append(token)

        self.pairs = []
        if repo_map:
            max_tokens = max(len(tokens) for tokens in repo_map.values())
            for i in range(max_tokens):
                for repo in repos_order:
                    tokens = repo_map[repo]
                    if i < len(tokens):
                        self.pairs.append((tokens[i], repo))

        self._index = 0

    def get_pair(self) -> tuple[str, str] | tuple[None, None]:
        """Возвращает (token, repo_id) или (None, None)"""
        with self._lock:
            if not self.pairs:
                return None, None
            pair = self.pairs[self._index % len(self.pairs)]
            self._index = (self._index + 1) % len(self.pairs)
            return pair


# === ГЛОБАЛЬНЫЕ ИНИЦИАЛИЗИРОВАННЫЕ ПУЛЫ ===

hf_pool = TokenRotator(
    raw=_load_env_keys(["HF_TOKENS", "HF_TOKEN"], extra_files=[".env"]),
    min_interval=2.0,
    name="HuggingFacePool"
)

groq_pool = TokenRotator(
    raw=_load_env_keys(["GROQ_API_KEYS", "GROQ_KEYS", "GROQ_API_KEY"], extra_files=[".env", ".envgroq"]),
    min_interval=2.5,
    name="GroqPool"
)

google_pool = TokenRotator(
    raw=_load_env_keys(
        ["GOOGLE_API_KEYS", "GOOGLE_KEYS", "GEMINI_API_KEY", "GOOGLE_API_KEY"],
        extra_files=[".envgoogle", ".env"]
    ),
    min_interval=3.0,
    name="GoogleGeminiPool"
)

agentrouter_pool = TokenRotator(
    raw=_load_env_keys(
        ["AGENTROUTER_API_KEYS", "AGENTROUTER_KEYS", "AGENTROUTER_API_KEY", "DEEPSEEK_API_KEYS", "DEEPSEEK_API_KEY"],
        extra_files=[".envagentrouter", ".env"]
    ),
    min_interval=1.0,
    name="AgentRouterPool"
)

hf_accounts = HfPairRotator()
