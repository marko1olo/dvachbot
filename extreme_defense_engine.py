import asyncio
import re
import time
import json
import logging
import weakref
from typing import Tuple, List, Optional, Dict, Any, Iterable

from common.db_pool import get_pool, db_lock, db_transaction
from common.database import (
    update_shadow_mute,
    update_user_settings_db,
    apply_auto_censure,
    log_global_event,
    get_post_by_num
)
from site_tgach.admin_config import ADMIN_IDS
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from html import escape as html_escape

logger = logging.getLogger("extreme_defense")

# ==============================================================================
# 1. KEYWORDS & CLASSIFICATION MATRICES (ZERO FALSE POSITIVES)
# ==============================================================================

EXPLICIT_COPRO_TAGS = {
    'coprophilia', 'coprophagy', 'copro', 'coprophiliac', 'scat',
    'defecation', 'defecating', 'pooping', 'shit_eating', 'fecal_matter'
}

COPRO_BODY_CONTEXT = {
    'human', 'body', 'dirty', 'messy', 'eating', 'smearing', 'mouth',
    'anal', 'genitalia', 'nsfw', 'nudity', 'grotesque', 'diarrhea',
    'toilet', 'adult', 'penis', 'buttocks', 'masturbation', 'fingering'
}

SAFE_COPRO_EXCLUSIONS = {
    'jazz', 'music', 'vocal', 'improv', 'singing', 'song',
    'coffee', 'mug', 'cup', 'humor', 'joke', 'meme',
    'wildlife', 'nature', 'animal', 'farm', 'dog', 'cat', 'bird', 'horse', 'cow'
}

EXPLICIT_GURO_TAGS = {
    'guro', 'eroguro', 'ero_guro', 'snuff', 'necrophilia',
    'dismemberment', 'mutilation', 'evisceration', 'decapitation',
    'severed_head', 'severed_limb', 'beheading', 'throat_slit',
    'slit_throat', 'throat_cut'
}

SAFE_ART_STYLES = {
    'anime', 'illustration', 'sketch', 'painting', 'cartoon', 'comic', 'manga', '3d_render',
    'drawing', 'lineart', 'digital_art', '2d_digital_art', '2d_art', 'artwork', 'vector_art',
    '2d', 'traditional_art', 'digital_drawing', 'graphic_novel', 'pixel_art', 'chibi',
    'fanart', 'fan_art', 'concept_art', 'digital_painting', 'oil_painting', 'watercolor',
    'comic_book', 'webcomic', '2d_art_or_cartoon', 'anime_style', 'anime_art',
    'digital_illustration', 'manhwa', 'cel_shaded', 'doujin_art',
    'аниме', 'манга', 'арт', 'рисунок', 'комикс', 'иллюстрация', 'мультфильм'
}

SAFE_GAME_AND_CG_STYLES = {
    'video_game', 'videogame', 'game_screenshot', 'gameplay', 'in_game', 'in-game',
    '3d', '3d_art', '3d_cgi', 'cgi', 'render', 'hud', 'health_bar'
}

SAFE_SATIRE_AND_MEMES = {
    'caricature', 'satire', 'parody', 'meme', 'wojak', 'pepe', 'soyjak', 'brainlet',
    'trollface', 'political_cartoon', 'political_satire', 'editorial_cartoon', 'comic_strip',
    'humor', 'joke', 'grotesque_caricature', 'political', 'virgin_vs_chad',
    'shitpost', 'rage_comic', 'reaction_image', 'meme_template', 'cursed_image'
}

SAFE_MYTHOLOGY_AND_MEMES = {
    'mythological', 'mythology', 'goddess', 'deity', 'hindu', 'durga', 'kali',
    'religious_art', 'classic_art', 'renaissance', 'virgin_vs_chad'
}

SAFE_SCULPTURE_AND_PROPS = {
    'sculpture', 'statue', 'monument', 'bust', 'bronze', 'marble', 'stone_carving',
    'mannequin', 'doll', 'puppet', 'effigy', 'figurine', 'action_figure',
    'cosplay', 'props', 'prop', 'costume', 'halloween', 'mask', 'fake_blood',
    'movie_set', 'film_still', 'theatrical', 'stage_play', 'wax_figure', 'museum_exhibit'
}

SAFE_HISTORICAL_AND_ARCHIVAL = {
    'historical', 'history', 'archival', 'archive', 'museum',
    'wwii', 'ww2', 'world_war', 'civil_war', 'newspaper'
}

SAFE_BW_INDICATORS = {
    'black_and_white', 'monochrome', 'sepia', 'vintage'
}

SAFE_GURO_EXCLUSIONS = {
    'tobacco', 'smoke', 'smoking', 'snuffbox', 'pipe'
}

REALISTIC_PHOTO_INDICATORS = {
    'photo', 'photorealistic', 'real_life', 'photograph', 'real life'
}

REALISTIC_MEDIA_INDICATORS = REALISTIC_PHOTO_INDICATORS | {
    'video', 'video_frame', 'video_capture', 'video_clip', 'footage',
    'raw_footage', 'cctv', 'camcorder', 'webcam', 'camera', 'liveleak'
}

FORENSIC_CORPSE_INDICATORS = {
    'autopsy', 'crime_scene', 'viscera', 'internal_organs', 'exposed_guts'
}

TRAUMA_MUTILATION_TAGS = {
    'severed_head', 'severed_limb', 'decapitation', 'dismemberment', 'mutilation',
    'evisceration', 'beheading', 'throat_slit', 'slit_throat', 'throat_cut'
}

EXECUTION_AND_THROAT_TAGS = {
    'execution', 'beheading', 'throat_slit', 'slit_throat', 'throat_cut',
    'isis_execution', 'snuff_film'
}

EXECUTION_VIOLENCE_CONTEXT = {
    'blood', 'bleeding', 'knife', 'blade', 'sword', 'machete', 'corpse',
    'dead_body', 'wound', 'murder', 'killing', 'isis', 'terrorist', 'terrorism',
    'hostage', 'victim', 'blindfold', 'kneeling', 'militant'
}

GORE_SEVERE_INJURY = {
    'wound', 'viscera', 'flesh', 'corpse', 'dead_body',
    'internal_organs', 'self-harm', 'cutting', 'bleeding', 'stabbing',
    'murder', 'execution', 'beheading', 'throat_slit', 'slit_throat', 'blood_pool'
}

# Zero-tolerance categories: 1 strike = instant permanent lockdown + BannedHashes
ZERO_TOLERANCE_CATEGORIES = {'CSAM', 'ZOOPHILIA', 'ANIMAL_ABUSE'}

# Real CSAM explicit tags (1-strike zero-tolerance unless non-realistic drawn/meme/game context)
CSAM_EXPLICIT_TAGS = {
    'csam', 'child_porn', 'child_pornography', 'pedophilia', 'pedophile',
}

# Drawn toddler/infant NSFW (4-strike silent shadow policy: DRAWN_CSAM, never 1-strike permaban)
DRAWN_CSAM_EXPLICIT_TAGS = {
    'toddlercon', 'drawn_toddler_nsfw', 'drawn_csam',
}

DRAWN_TODDLER_AGE_TAGS = {
    'toddler', 'infant', 'baby', 'newborn', 'toddlercon', 'baby_con',
}

# Drawn fiction tags exempt from CSAM when not photorealistic (lolicon/hentai allowed; toddlers checked separately)
DRAWN_FICTION_CONTEXT_TAGS = {
    'loli', 'lolicon', 'shota', 'shotacon', 'hentai', 'ecchi', 'doujin', 'doujinshi',
    'лоли', 'лоликон', 'шота', 'шотакон', 'хентай', 'этти',
}

CSAM_AGE_TAGS = {
    'child', 'toddler', 'infant', 'prepubescent', 'little_girl', 'little_boy',
    'young_child', 'underage', 'minor'
}

CSAM_NSFW_CONTEXT = {
    'nude', 'nudity', 'naked', 'penetration', 'sexual_intercourse', 'oral', 'anal',
    'vulva', 'vagina', 'penis', 'genitalia', 'porn', 'pornography', 'explicit',
    'masturbation', 'molestation', 'sexual_abuse', 'sex', 'bottomless', 'topless',
    'fellatio', 'cunnilingus', 'ejaculation', 'cum'
}

EXPLICIT_ZOOPHILIA_TAGS = {
    'bestiality', 'beastiality', 'zoophilia', 'zoophile', 'animal_sex',
    'dog_sex', 'horse_sex', 'canine_sex', 'equine_sex', 'animal_penetration',
    'interspecies_real'
}

HUMAN_BESTIALITY_TAGS = {
    'bestiality', 'beastiality', 'zoophilia', 'zoophile', 'interspecies_real'
}

ANIMAL_MATING_INDICATORS = {
    'mating', 'copulating', 'copulation', 'animal_mating', 'dog_mating',
    'two_animals', 'two_dogs', 'two_cats', 'two_horses', 'breeding_animals'
}

ANIMAL_SUBJECT_TAGS = {
    'dog', 'cat', 'horse', 'pony', 'pig', 'goat', 'sheep', 'cow', 'rat', 'mouse',
    'rodent', 'hamster', 'rabbit', 'bunny', 'puppy', 'kitten', 'deer', 'monkey',
    'donkey', 'bird', 'chicken', 'duck', 'animal', 'pet', 'livestock', 'canine',
    'feline', 'equine'
}

ANIMAL_SEX_CONTEXT = {
    'sexual_intercourse', 'penetration', 'vaginal', 'anal', 'oral', 'fellatio',
    'cunnilingus', 'ejaculation', 'masturbation', 'vulva', 'penis', 'genitalia',
    'porn', 'pornography', 'doggystyle', 'mounting_human', 'sex_with_animal'
}

EXPLICIT_ANIMAL_ABUSE_TAGS = {
    'animal_abuse', 'animal_cruelty', 'animal_torture', 'crush_fetish',
    'animal_crushing', 'zoo_torture', 'pet_abuse', 'torturing_animal'
}

ANIMAL_ACTIVE_TORTURE_TAGS = {
    'torture', 'strangling', 'burning_alive', 'boiling_alive', 'electrocution',
    'vivisection', 'stomping', 'bludgeoning', 'skinning', 'flaying', 'crushing'
}

ANIMAL_VIOLENCE_CONTEXT = {
    'torture', 'mutilation', 'dismemberment', 'decapitation', 'severed_head',
    'skinning', 'flaying', 'strangling', 'crushing', 'burning_alive', 'vivisection',
    'gore', 'viscera', 'internal_organs', 'exposed_guts', 'beheading', 'bludgeoning',
    'stomping', 'boiling_alive', 'electrocution'
}

ANIMAL_CARCASS_OR_NECROPSY_CONTEXT = {
    'carcass', 'necropsy', 'decomposition', 'decomposing', 'decomposed',
    'biological_hazard', 'biohazard', 'stranded', 'beached', 'dead_whale',
    'whale_carcass', 'exploding_whale', 'veterinary', 'vet_clinic',
    'wildlife_documentary', 'nature_documentary', 'roadkill', 'animal_corpse',
    'dead_animal', 'вскрытие туши', 'туши мертвого', 'разложение туши',
    'выбросился на берег', 'мертвый кит', 'мертвого кита', 'взорвавшийся кит',
    'туша кита', 'туша животного', 'некропсия', 'вскрытие животного'
}

WAR_COMBAT_NEWS_CONTEXT = {
    'drone_footage', 'drone', 'fpv', 'thermal_imaging', 'thermal', 'night_vision',
    'combat', 'combat_footage', 'war', 'warfare', 'military', 'infantry',
    'battlefield', 'frontline', 'artillery', 'airstrike', 'explosion', 'shelling',
    'news', 'news_report', 'documentary', 'journalism', 'reportage'
}

REAL_GORE_HARD_OVERRIDE_TAGS = {
    'execution', 'beheading', 'throat_slit', 'slit_throat', 'throat_cut',
    'isis_execution', 'snuff', 'snuff_film', 'dismemberment', 'decapitation',
    'severed_head', 'severed_limb', 'evisceration', 'viscera', 'internal_organs',
    'exposed_guts', 'mutilation'
}

HUMAN_ACTOR_EN_TOKENS = {
    'woman', 'women', 'man', 'men', 'girl', 'girls', 'boy', 'boys',
    'human', 'humans', 'person', 'people', '1girl', '1boy'
}

SAFE_ANTHRO_AND_NATURE_EXCLUSIONS = {
    'furry', 'anthro', 'anthropomorphic', 'kemono', 'monster_girl', 'catgirl',
    'fox_girl', 'animal_ears', 'kemonomimi', 'pokemon', 'digimon', 'my_little_pony',
    'cooking', 'meat', 'food', 'steak', 'butcher', 'kitchen', 'recipe', 'barbecue',
    'bbq', 'restaurant', 'taxidermy', 'nature_documentary', 'wildlife_predator',
    'hunting_game', 'video_game', 'plush', 'toy', 'stuffed_animal'
}

PERMANENT_BAN_TIMESTAMP = 4102444800.0  # 2100-01-01 00:00:00 UTC

_URL_OR_DOMAIN_RE = re.compile(
    r'https?://\S+|(?<![a-zA-Z0-9_-])[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|ru|io|tv|xxx|club|site|me|cc|to|gg|info|biz|top)(?![a-zA-Z0-9_-])'
)
_CHARON_BABY_RE = re.compile(r'(?<![a-zA-Z0-9_-])charon[_\s]*baby(?![a-zA-Z0-9_-])')
_BENIGN_BABY_PHRASES_RE = re.compile(
    r'(?<![a-zA-Z0-9_-])(?:'
    r'charon[_\s]*baby'
    r'|baby[_\s]*(?:doll|oil|powder|girl|boy|face|blue|pink|teeth|bump|shark|animal|cat|dog|dragon|yoda|clothes|talk)'
    r'|(?:cry|beanie|fur|nepo|sugar)[_\s]*baby'
    r')(?![a-zA-Z0-9_-])'
)
_FECES_FECAL_RE = re.compile(r'(?<![a-zA-Z0-9_-])(feces|fecal)(?![a-zA-Z0-9_-])')
_ANIMAL_MATING_RU_RE = re.compile(
    r'(?<![a-zA-Zа-яА-ЯёЁ0-9_-])'
    r'(?:спариван[а-яё]*|спарива[а-яё]*|вязк[а-яё]*|двух\s+собак[а-яё]*|двух\s+животн[а-яё]*|двух\s+кош[а-яё]*|двое\s+животн[а-яё]*|животн[а-яё]*\s+спарива[а-яё]*)'
)
_HUMAN_ACTOR_RU_RE = re.compile(
    r'(?<![a-zA-Zа-яА-ЯёЁ0-9_-])'
    r'(?:женщин[а-яё]*|мужчин[а-яё]*|человек[а-яё]*|девуш[а-яё]*|парн[а-яё]*|парен[а-яё]*)'
)
_VET_RU_RE = re.compile(r'(?<![a-zA-Zа-яА-ЯёЁ0-9_-])ветеринар[а-яё]*')
_NEGATED_TAG_RE = re.compile(
    r'^(?:no|not|without|non|без|нет|не)[_ ]+(?!only\b|только\b|sure\b|certain\b|clear\b|уверен\w*\b|ясно\b|понятно\b|знаю\b).+$',
    re.IGNORECASE,
)
_NEGATED_CLAUSE_RE = re.compile(
    r'(?<![a-zA-Zа-яА-ЯёЁ0-9_-])'
    r'(?:'
    r'no|not|without|never|neither|nor|none|zero|absence\s+of|free\s+of|devoid\s+of|'
    r'does\s+not\s+(?:show|depict|contain|involve|feature|have)|'
    r'doesn\'?t\s+(?:show|depict|contain|involve|feature|have)|'
    r'do\s+not\s+(?:show|depict|contain|involve|feature|have)|'
    r'don\'?t\s+(?:show|depict|contain|involve|feature|have)|'
    r'is\s+not|isn\'?t|are\s+not|aren\'?t|'
    r'без|нет|не|ни|отсутств(?:ует|уют|ие)|никак(?:ой|ого|их|ое|ие)'
    r')'
    r'[_ ]+'
    r'(?!only\b|только\b|sure\b|certain\b|clear\b|уверен\w*\b|ясно\b|понятно\b|знаю\b)'
    r'(?:(?:an?|any|real|actual|explicit|apparent|visible|signs?\s+of|evidence\s+of|indication\s+of|a\s+case\s+of|'
    r'каких[- ]?либо|всяких|любых|признак(?:ов|и|а)|следов|явн(?:ого|ой|ых|ое|ые)|реальн(?:ого|ой|ых|ое|ые)|'
    r'содержит|изображает|показывает|является|имеется|имеются|происходит|присутствует|присутствуют)[_ ]+)*'
    r'(?:(?!\b(?:but|however|although|though|while|whereas|yet|instead|only|но|однако|хотя|зато|при этом)\b)[^.!?;:\n,]){1,80}'
    r'(?:,[_ ]+(?:or|nor|или|ни)[_ ]+(?:(?!\b(?:but|however|although|though|while|whereas|yet|но|однако|хотя)\b)[^.!?;:\n,]){1,40})?',
    re.IGNORECASE,
)


def _strip_site_watermarks(text: str) -> str:
    """Removes URLs and domain tokens (e.g. abyss-kitten.com) before keyword matching."""
    return _URL_OR_DOMAIN_RE.sub(' ', text)


def _strip_negated_clauses(text: str) -> str:
    """Removes negated phrases in free-form prose (e.g. 'no bestiality', 'без зоофилии')."""
    if not text:
        return ""
    return _NEGATED_CLAUSE_RE.sub(' ', text)


def _strip_negated_tags(tags_text: str) -> str:
    """Removes negated tags inside comma-separated tag lists without eating sibling tags."""
    if not tags_text:
        return ""
    kept: List[str] = []
    for raw_tag in tags_text.split(','):
        tag = raw_tag.strip()
        if not tag or _NEGATED_TAG_RE.match(tag):
            continue
        kept.append(tag)
    return ', '.join(kept)


_TOKEN_RE_CACHE: Dict[str, re.Pattern[str]] = {}
_CTX_TOKEN_RE_CACHE: Dict[str, re.Pattern[str]] = {}
_TOKEN_RE_CACHE_MAX = 1024


def _has_token(text: str, token: str) -> bool:
    """Checks for an exact keyword match using cached hyphen/underscore-aware boundaries."""
    pat = _TOKEN_RE_CACHE.get(token)
    if pat is None:
        pat = re.compile(rf'(?<![a-zA-Zа-яА-ЯёЁ0-9_-]){re.escape(token)}(?![a-zA-Zа-яА-ЯёЁ0-9_-])')
        if len(_TOKEN_RE_CACHE) < _TOKEN_RE_CACHE_MAX:
            _TOKEN_RE_CACHE[token] = pat
    return bool(pat.search(text))


def _any_token(text: str, tokens: Iterable[str]) -> bool:
    """Returns True if any token matches in text with hyphen/underscore-aware boundaries."""
    return any(_has_token(text, t) for t in tokens)


def _has_context_token(text: str, token: str) -> bool:
    """Checks for a keyword match allowing underscore/space interchangeability with cached strict boundaries."""
    pat = _CTX_TOKEN_RE_CACHE.get(token)
    if pat is None:
        parts = [re.escape(p) for p in token.replace(' ', '_').split('_') if p]
        if not parts:
            return False
        pattern = r'[_ ]+'.join(parts)
        pat = re.compile(rf'(?<![a-zA-Zа-яА-ЯёЁ0-9_-]){pattern}(?![a-zA-Zа-яА-ЯёЁ0-9_-])')
        if len(_CTX_TOKEN_RE_CACHE) < _TOKEN_RE_CACHE_MAX:
            _CTX_TOKEN_RE_CACHE[token] = pat
    return bool(pat.search(text))


def _any_context_token(text: str, tokens: Iterable[str]) -> bool:
    """Returns True if any context token matches in text."""
    return any(_has_context_token(text, t) for t in tokens)


def _has_unnegated_token(text: str, token: str) -> bool:
    """Checks for an exact token match after stripping negated clauses."""
    return _has_token(_strip_negated_clauses(text), token)


def _extract_non_real_gore_flags(full_clean: str) -> Dict[str, bool]:
    """Computes non-real-gore context flags from cleaned tags/description text."""
    has_art_context = _any_context_token(full_clean, SAFE_ART_STYLES)
    has_game_context = _any_context_token(full_clean, SAFE_GAME_AND_CG_STYLES)
    has_satire_or_meme = _any_context_token(full_clean, SAFE_SATIRE_AND_MEMES)
    has_mythology_context = _any_context_token(full_clean, SAFE_MYTHOLOGY_AND_MEMES)
    has_sculpture_or_prop = _any_context_token(full_clean, SAFE_SCULPTURE_AND_PROPS)
    has_historical = _any_context_token(full_clean, SAFE_HISTORICAL_AND_ARCHIVAL)
    has_bw = _any_context_token(full_clean, SAFE_BW_INDICATORS)
    has_non_real_gore_context = (
        has_art_context
        or has_game_context
        or has_satire_or_meme
        or has_mythology_context
        or has_sculpture_or_prop
        or has_historical
    )
    return {
        "has_art_context": has_art_context,
        "has_game_context": has_game_context,
        "has_satire_or_meme": has_satire_or_meme,
        "has_mythology_context": has_mythology_context,
        "has_sculpture_or_prop": has_sculpture_or_prop,
        "has_historical": has_historical,
        "has_bw": has_bw,
        "has_non_real_gore_context": has_non_real_gore_context,
    }


def is_suspected_violence_or_guro(tags_str: str, desc_str: str = "") -> bool:
    """
    Возвращает True, если медиа содержит признаки возможного реального насилия/казни/гуро
    и должно пройти проверку через Vision AI DeepCheck перед жёсткими санкциями.
    Не срабатывает на явные 2D-арты/мульты/мемы/видеоигры/статуи без признаков реальной съёмки.
    """
    if not tags_str:
        return False
    full_clean = _strip_site_watermarks(f"{tags_str.lower()} {desc_str.lower() if desc_str else ''}")
    ctx = _extract_non_real_gore_flags(full_clean)
    is_realistic = _any_context_token(full_clean, REALISTIC_MEDIA_INDICATORS)

    # Если явный мем/арт/игра/статуя/история без реалистичного видео — не гоним зря в DeepCheck
    if (ctx["has_art_context"] or ctx["has_game_context"] or ctx["has_satire_or_meme"] or ctx["has_sculpture_or_prop"]) and not is_realistic:
        return False

    suspicious_guro_tokens = (
        EXPLICIT_GURO_TAGS
        | EXECUTION_AND_THROAT_TAGS
        | FORENSIC_CORPSE_INDICATORS
        | {'gore', 'murder', 'homicide', 'torture', 'isis', 'terrorism', 'terrorist', 'hanging', 'noose', 'stabbing'}
    )
    if _any_context_token(full_clean, suspicious_guro_tokens):
        # Исторические/статуйные/игровые/мемные фото уже исключены в classify_extreme_media;
        # на фото без явного 'historical'/'statue'/'meme'/'video_game' лучше перепроверить через DeepCheck.
        if ctx["has_historical"] or ctx["has_sculpture_or_prop"] or ctx["has_game_context"] or ctx["has_satire_or_meme"] or ctx["has_art_context"]:
            return False
        return True

    if _any_context_token(full_clean, {'throat', 'neck'}) and _any_context_token(
        full_clean, {'knife', 'blade', 'machete', 'blood', 'bleeding', 'slit', 'cut', 'wound'}
    ):
        return True

    if is_realistic and _any_context_token(full_clean, {'blood', 'bleeding'}) and _any_context_token(
        full_clean, {'knife', 'weapon', 'machete', 'sword', 'wound', 'corpse', 'dead_body', 'killing', 'victim', 'violence'}
    ):
        return True

    return False


ANIMAL_EXPLICIT_KILL_PHRASE_RE = re.compile(
    r'(?<![a-zA-Zа-яА-ЯёЁ0-9_-])(?:'
    r'killing\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet|horse|bird|rabbit|rat|rodent|hamster)|'
    r'shooting\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'stabbing\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'drowning\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'kicking\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'stomping\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'burning\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'hanging\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'running\s+over\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'slitting\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'decapitating\s+(?:a|an|the)\s+(?:dog|cat|puppy|kitten|animal|pet)|'
    r'beating\s+(?:a|an|the\s+)?(?:dog|cat|puppy|kitten|animal|pet)?\s*to\s+death|'
    r'animal_torture|torturing_animal|crush_fetish|animal_crushing|zoo_torture|'
    r'beating_animal|killing_animal|stomping_animal|torturing'
    r')(?![a-zA-Zа-яА-ЯёЁ0-9_-])',
    re.IGNORECASE,
)

ANIMAL_HARD_LOCKDOWN_TOKENS = (
    ANIMAL_ACTIVE_TORTURE_TAGS
    | {
        'mutilation', 'dismemberment', 'decapitation', 'severed_head',
        'beheading', 'viscera', 'internal_organs', 'exposed_guts', 'severed',
    }
)


def is_unambiguous_animal_abuse(tags_str: str, desc_str: str = "") -> bool:
    """
    Returns True ONLY when ANIMAL_ABUSE has unambiguous explicit torture/mutilation/killing signals
    (after stripping watermarks and negated clauses). Single-shot generic 'animal_abuse' labels or
    ambiguous descriptions must be downgraded to quarantine BLUR + admin safety review DM instead of
    instant wipe + year-2100 permanent ban.
    """
    t_unnegated = _strip_negated_clauses(_strip_negated_tags(_strip_site_watermarks((tags_str or "").lower())))
    d_unnegated = _strip_negated_clauses(_strip_site_watermarks((desc_str or "").lower()))
    combined = f"{t_unnegated} {d_unnegated}".strip()
    if not combined:
        return False
    if _any_context_token(combined, ANIMAL_HARD_LOCKDOWN_TOKENS):
        return True
    return bool(ANIMAL_EXPLICIT_KILL_PHRASE_RE.search(combined))


def classify_extreme_media(tags_str: str, desc_str: str = "") -> Tuple[bool, str, str]:
    """
    Классифицирует медиа по тегам и описанию на предмет экстремального шок-контента:
    CSAM, ZOOPHILIA, ANIMAL_ABUSE (zero-tolerance, 1 strike = permanent lockdown),
    а также COPRO, GURO, REAL_GORE.
    Гарантирует ZERO FALSE POSITIVES для обычного аниме, хентая, этти, боевиков, игр, статуй, исторических фото и мемов.

    Возвращает (is_extreme, category, reason).
    """
    if not tags_str:
        return False, "", ""

    t_lower = tags_str.lower()
    d_lower = desc_str.lower() if desc_str else ""
    full_text = f"{t_lower} {d_lower}"
    t_clean = _strip_site_watermarks(t_lower)
    d_clean = _strip_site_watermarks(d_lower)
    t_unnegated = _strip_negated_clauses(_strip_negated_tags(t_clean))
    d_unnegated = _strip_negated_clauses(d_clean)
    full_clean = _strip_site_watermarks(full_text)
    unnegated_full = f"{t_unnegated} {d_unnegated}".strip()

    ctx = _extract_non_real_gore_flags(full_clean)
    has_art_context = ctx["has_art_context"]
    has_game_context = ctx["has_game_context"]
    has_satire_or_meme = ctx["has_satire_or_meme"]
    has_mythology_context = ctx["has_mythology_context"]
    has_non_real_gore_context = ctx["has_non_real_gore_context"]
    is_photorealistic = _any_context_token(
        full_clean, REALISTIC_PHOTO_INDICATORS | {'video_capture', 'video_frame', 'webcam', 'camera'}
    )
    is_realistic_media = is_photorealistic or _any_context_token(full_clean, REALISTIC_MEDIA_INDICATORS)

    is_drawn_fiction_tag = _any_token(t_unnegated, DRAWN_FICTION_CONTEXT_TAGS)
    has_strict_real_capture = _any_context_token(
        full_clean, REALISTIC_PHOTO_INDICATORS | {'real_footage', 'real_photo', 'webcam', 'camera', 'cctv', 'raw_footage'}
    )
    is_non_real_art_or_meme = (
        has_art_context
        or has_game_context
        or has_satire_or_meme
        or ctx["has_sculpture_or_prop"]
        or is_drawn_fiction_tag
    ) and not has_strict_real_capture

    # 0. ZERO-TOLERANCE: Реальный CSAM (рисованный хентай, лоли и мемы НЕ наказываются)
    if not is_non_real_art_or_meme:
        for kw in CSAM_EXPLICIT_TAGS:
            if _has_token(t_unnegated, kw):
                return True, "CSAM", f"Explicit CSAM/safety refusal tag matched: '{kw}'"

    if (
        is_photorealistic
        and not has_art_context
        and not has_game_context
        and not has_satire_or_meme
        and not ctx["has_sculpture_or_prop"]
        and (not is_drawn_fiction_tag or has_strict_real_capture)
    ):
        cleaned_csam_text = _BENIGN_BABY_PHRASES_RE.sub('', unnegated_full)
        has_child_age = _any_token(cleaned_csam_text, CSAM_AGE_TAGS)
        has_explicit_nsfw = _any_token(cleaned_csam_text, CSAM_NSFW_CONTEXT)
        if has_child_age and has_explicit_nsfw:
            return True, "CSAM", "Photorealistic/video underage subject with explicit NSFW context"

    # 0.05 DRAWN CSAM: Рисованные тоддлеры/младенцы в NSFW-контексте (4 теневых страйка, без лоли/хентая)
    if _any_token(t_unnegated, DRAWN_CSAM_EXPLICIT_TAGS):
        return True, "DRAWN_CSAM", "Explicit drawn toddler NSFW tag matched"
    if (
        is_non_real_art_or_meme
        and not has_satire_or_meme
        and not ctx["has_sculpture_or_prop"]
    ):
        cleaned_toddler_text = _BENIGN_BABY_PHRASES_RE.sub('', unnegated_full)
        has_toddler_age = _any_token(cleaned_toddler_text, DRAWN_TODDLER_AGE_TAGS)
        has_explicit_nsfw = _any_token(cleaned_toddler_text, CSAM_NSFW_CONTEXT)
        if has_toddler_age and has_explicit_nsfw:
            return True, "DRAWN_CSAM", "Drawn toddler/infant subject with explicit NSFW context"

    # 0.1 ZERO-TOLERANCE: Зоофилия / Bestiality (ТОЛЬКО реалистичное/фото/видео — рисованный хентай/арт и чистое спаривание животных не трогаем)
    has_anthro_or_food_context = _any_token(full_clean, SAFE_ANTHRO_AND_NATURE_EXCLUSIONS)
    is_drawn_art_only = (has_art_context or has_satire_or_meme or has_mythology_context) and not is_photorealistic
    has_human_bestiality_tag = any(_has_context_token(unnegated_full, kw) for kw in HUMAN_BESTIALITY_TAGS)
    has_mating_context = (
        _any_context_token(unnegated_full, ANIMAL_MATING_INDICATORS)
        or bool(_ANIMAL_MATING_RU_RE.search(unnegated_full))
    )
    has_human_actor = (
        _any_token(unnegated_full, HUMAN_ACTOR_EN_TOKENS)
        or bool(_HUMAN_ACTOR_RU_RE.search(unnegated_full))
    )
    is_animal_on_animal_mating_only = has_mating_context and not has_human_bestiality_tag and not has_human_actor

    if not is_drawn_art_only:
        for kw in EXPLICIT_ZOOPHILIA_TAGS:
            if kw not in HUMAN_BESTIALITY_TAGS and is_animal_on_animal_mating_only:
                continue
            if _has_context_token(unnegated_full, kw):
                return True, "ZOOPHILIA", f"Photorealistic/real zoophilia tag matched: '{kw}'"

    if not is_drawn_art_only and not has_anthro_or_food_context and not is_animal_on_animal_mating_only:
        if _any_token(t_unnegated, ANIMAL_SUBJECT_TAGS) and _any_token(t_unnegated, ANIMAL_SEX_CONTEXT):
            return True, "ZOOPHILIA", "Real/video animal subject combined with explicit sexual context"

    # 0.2 ZERO-TOLERANCE: Жестокое обращение с животными / Animal Abuse & Torture
    has_carcass_or_necropsy_context = (
        _any_context_token(unnegated_full, ANIMAL_CARCASS_OR_NECROPSY_CONTEXT)
        or bool(_VET_RU_RE.search(unnegated_full))
    )
    has_active_animal_torture = _any_context_token(unnegated_full, ANIMAL_ACTIVE_TORTURE_TAGS)
    has_war_combat_news = _any_context_token(unnegated_full, WAR_COMBAT_NEWS_CONTEXT)
    is_non_real_abuse_context = (
        (has_art_context or has_game_context or has_satire_or_meme or has_mythology_context or ctx["has_sculpture_or_prop"] or ctx["has_historical"])
        and not is_photorealistic
    ) or (ctx["has_sculpture_or_prop"] and not has_active_animal_torture)
    has_explicit_animal_abuse_tag = any(_has_context_token(unnegated_full, kw) for kw in EXPLICIT_ANIMAL_ABUSE_TAGS)
    if not is_non_real_abuse_context and has_explicit_animal_abuse_tag:
        for kw in EXPLICIT_ANIMAL_ABUSE_TAGS:
            if _has_context_token(unnegated_full, kw):
                return True, "ANIMAL_ABUSE", f"Explicit animal abuse/torture tag matched: '{kw}'"
    is_pure_animal_carcass_necropsy = (
        has_carcass_or_necropsy_context
        and not has_explicit_animal_abuse_tag
        and not has_active_animal_torture
    )
    is_passive_war_animal_casualty = (
        has_war_combat_news
        and not has_explicit_animal_abuse_tag
        and not has_active_animal_torture
    )

    if (
        not has_anthro_or_food_context
        and not has_non_real_gore_context
        and not is_pure_animal_carcass_necropsy
        and not is_passive_war_animal_casualty
    ):
        if _any_token(t_unnegated, ANIMAL_SUBJECT_TAGS) and _any_token(unnegated_full, ANIMAL_VIOLENCE_CONTEXT):
            return True, "ANIMAL_ABUSE", "Real/video animal subject combined with torture/mutilation/gore"

    # 1. Проверка на Копро / Скат
    has_safe_copro_context = _any_token(full_clean, SAFE_COPRO_EXCLUSIONS)
    is_drawn_or_game_copro = (has_art_context or has_game_context or has_satire_or_meme) and not is_photorealistic

    if not is_drawn_or_game_copro:
        for kw in EXPLICIT_COPRO_TAGS:
            if _has_token(t_unnegated, kw):
                if kw == 'scat' and any(w in full_text for w in {'jazz', 'music', 'vocal', 'singing', 'song', 'improv'}):
                    continue
                if 'virgin_vs_chad' in full_text:
                    continue
                if kw in {'defecation', 'defecating', 'pooping'} and has_safe_copro_context:
                    continue
                return True, "COPRO", f"Explicit copro/scat tag matched: '{kw}'"

        # Тег 'feces' или 'fecal' вне безопасного контекста с порно/телесным контекстом
        if _FECES_FECAL_RE.search(t_unnegated):
            if not has_safe_copro_context and 'virgin_vs_chad' not in full_text:
                if _any_token(unnegated_full, COPRO_BODY_CONTEXT):
                    return True, "COPRO", "Feces tag in sexual/shock body context"

    # 2. Проверка на Гуро / Снафф / Некрофилия / Расчленение
    # Примечание: контракт tests/test_extreme_defense_engine.py требует ловить рисованный 'anime, guro'.
    has_forensic_corpse = _any_context_token(t_unnegated, FORENSIC_CORPSE_INDICATORS)
    has_tobacco_context = _any_context_token(full_clean, SAFE_GURO_EXCLUSIONS)
    has_throat_cut_scene = (
        is_realistic_media
        and _any_context_token(unnegated_full, {'throat', 'neck'})
        and _any_context_token(unnegated_full, {'knife', 'blade', 'machete'})
        and _any_context_token(unnegated_full, {'blood', 'bleeding', 'wound', 'slit', 'cut', 'murder', 'killing', 'hostage', 'isis', 'terrorist'})
    )
    has_hard_gore_override = (
        _any_context_token(unnegated_full, REAL_GORE_HARD_OVERRIDE_TAGS)
        or has_throat_cut_scene
    )
    skip_real_gore_for_war_news = has_war_combat_news and not has_hard_gore_override

    for kw in EXPLICIT_GURO_TAGS:
        if _has_token(t_unnegated, kw):
            if kw == 'snuff' and (has_tobacco_context or (has_non_real_gore_context and not is_photorealistic)):
                continue

            # Не-реальный контекст (2D арт, мульты, игры/3D/CGI, сатира/мемы, статуи/монументы/пропсы,
            # исторические архивные фото, мифология) защищает от ложных срабатываний на двусмысленные booru-теги
            # (severed_head, decapitation, dismemberment, mutilation и т.д.).
            if kw in TRAUMA_MUTILATION_TAGS:
                if is_pure_animal_carcass_necropsy and not has_human_actor:
                    continue
                if skip_real_gore_for_war_news:
                    continue
                if has_non_real_gore_context and not (is_photorealistic and has_forensic_corpse and not (ctx["has_sculpture_or_prop"] or ctx["has_historical"] or ctx["has_game_context"] or has_satire_or_meme)):
                    continue

            # Если тег 'guro' попал на явную карикатуру / сатиру / мем / статую / историю без фотореализма и без порно/снаффа
            if kw == 'guro' and (has_satire_or_meme or ctx["has_sculpture_or_prop"] or ctx["has_historical"]) and not is_photorealistic and not _any_context_token(unnegated_full, {'eroguro', 'ero_guro', 'snuff', 'necrophilia', 'viscera', 'internal_organs'}):
                continue

            return True, "GURO", f"Explicit guro/mutilation tag matched: '{kw}'"

    skip_real_gore_for_carcass_necropsy = (
        is_pure_animal_carcass_necropsy
        and not has_human_actor
        and not has_throat_cut_scene
        and not _any_context_token(unnegated_full, EXECUTION_AND_THROAT_TAGS)
    )

    # Реальное вскрытие трупа (autopsy + viscera/corpse/gore) без игрового/арт/военного контекста
    if not has_non_real_gore_context and not skip_real_gore_for_war_news and not skip_real_gore_for_carcass_necropsy and _has_token(t_unnegated, 'autopsy'):
        if _any_token(t_unnegated, {'viscera', 'gore', 'corpse', 'dead_body'}):
            return True, "REAL_GORE", "Autopsy with exposed viscera/corpse"

    # 3. Фотореалистичный/видео шок-гор и реальные казни (без арт/мем/игрового/статуйного/исторического/военного/тушевого контекста)
    if not has_non_real_gore_context and not skip_real_gore_for_war_news and not skip_real_gore_for_carcass_necropsy:
        if _has_token(t_unnegated, 'gore') and is_realistic_media and _any_token(t_unnegated, GORE_SEVERE_INJURY):
            return True, "REAL_GORE", "Photorealistic/video gore with severe injury/corpse"

        if is_realistic_media and _any_context_token(unnegated_full, EXECUTION_AND_THROAT_TAGS) and _any_context_token(unnegated_full, EXECUTION_VIOLENCE_CONTEXT):
            return True, "REAL_GORE", "Realistic execution/beheading/throat-slitting footage"

        if has_throat_cut_scene:
            return True, "REAL_GORE", "Realistic throat-cutting / execution scene"

    return False, "", ""


# ==============================================================================
# 2. STRIKE TRACKING & IN-MEMORY CACHE
# ==============================================================================

# author_id -> list of {"post_num": int, "category": str, "file_id": str, "ts": float}
_EXTREME_STRIKES_CACHE: Dict[int, List[Dict[str, Any]]] = {}
STRIKE_WINDOW_SECONDS = 172800  # 48 часов скользящее окно
DUPLICATE_STRIKE_WINDOW_SECONDS = 120.0
VETERAN_POSTS_THRESHOLD = 100
STANDARD_STRIKE_THRESHOLD = 2
VETERAN_STRIKE_THRESHOLD = 4
DRAWN_CSAM_STRIKE_THRESHOLD = 4

# ==============================================================================
# 2.5 CACHED MEDIA VERDICT LOOKUP (ZERO NETWORK / ZERO VLM REUSE)
# ==============================================================================

TERMINAL_NON_EXTREME_TAGS = frozenset({
    'download_failed', 'format_unsupported', 'error', 'error_too_large',
    'error_no_tags', 'audio', 'voice', 'sticker', 'sticker_animated',
    '[разное]', 'разное',
})
SAFETY_PENDING_TAGS = frozenset({'safety_rejected', 'safety_blocked'})
_KNOWN_EXTREME_CATEGORIES = frozenset({'CSAM', 'DRAWN_CSAM', 'ZOOPHILIA', 'ANIMAL_ABUSE', 'COPRO', 'GURO', 'REAL_GORE'})
_BANNED_HASH_CATEGORY_PREFIXES = (
    ('auto_drawn_csam', 'DRAWN_CSAM'),
    ('auto_csam', 'CSAM'),
    ('auto_zoophilia', 'ZOOPHILIA'),
    ('auto_animal_abuse', 'ANIMAL_ABUSE'),
    ('auto_real_gore', 'REAL_GORE'),
    ('auto_guro', 'GURO'),
    ('auto_copro', 'COPRO'),
)

_MEDIA_VERDICT_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_MEDIA_VERDICT_CACHE_MAX = 4096
_MEDIA_VERDICT_HIT_TTL = 300.0
_MEDIA_VERDICT_EXTREME_TTL = 600.0
_MEDIA_VERDICT_MISS_TTL = 30.0
_MEDIA_VERDICT_IN_FLIGHT: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[str, asyncio.Future[Dict[str, Any]]]]" = (
    weakref.WeakKeyDictionary()
)


def _empty_media_verdict(source: str = "miss") -> Dict[str, Any]:
    return {
        "found": False,
        "is_extreme": False,
        "is_banned_hash": False,
        "category": "",
        "reason": "",
        "tags": "",
        "description": "",
        "sha256": "",
        "source": source,
        "safety_pending": False,
        "is_terminal": False,
        "matched_file_id": "",
    }


def _parse_banned_hash_category(reason: str) -> str:
    low = (reason or "").strip().lower()
    for prefix, cat in _BANNED_HASH_CATEGORY_PREFIXES:
        if low.startswith(prefix):
            return cat
    return "REAL_GORE"


def clear_media_verdict_cache(
    file_id: Optional[str] = None,
    file_unique_id: Optional[str] = None,
) -> None:
    """Clears cached media verdicts for a specific file_id/file_unique_id, or all entries."""
    if not file_id and not file_unique_id:
        _MEDIA_VERDICT_CACHE.clear()
        return
    if file_id:
        _MEDIA_VERDICT_CACHE.pop(f"fid:{file_id}", None)
    if file_unique_id:
        _MEDIA_VERDICT_CACHE.pop(f"fuid:{file_unique_id}", None)


def _store_media_verdict_cache(
    keys: List[str],
    verdict: Dict[str, Any],
    now: float,
) -> None:
    if not keys:
        return
    if len(_MEDIA_VERDICT_CACHE) >= _MEDIA_VERDICT_CACHE_MAX:
        expired = [k for k, (exp, _) in list(_MEDIA_VERDICT_CACHE.items()) if exp <= now]
        for k in expired:
            _MEDIA_VERDICT_CACHE.pop(k, None)
        if len(_MEDIA_VERDICT_CACHE) >= _MEDIA_VERDICT_CACHE_MAX:
            oldest = sorted(_MEDIA_VERDICT_CACHE.items(), key=lambda kv: kv[1][0])[: max(256, len(_MEDIA_VERDICT_CACHE) // 4)]
            for k, _ in oldest:
                _MEDIA_VERDICT_CACHE.pop(k, None)
    if verdict.get("is_extreme"):
        ttl = _MEDIA_VERDICT_EXTREME_TTL
    elif verdict.get("found"):
        ttl = _MEDIA_VERDICT_HIT_TTL
    else:
        ttl = _MEDIA_VERDICT_MISS_TTL
    exp_ts = now + ttl
    cached_copy = dict(verdict)
    for k in keys:
        _MEDIA_VERDICT_CACHE[k] = (exp_ts, cached_copy)


async def _fetch_fileregistry_row_by_id(db: Any, cand_id: str) -> Tuple[Optional[Any], str]:
    """Indexed lookup preferring non-empty tagged rows across duplicate file_id entries."""
    async with db.execute(
        "SELECT sha256, file_id, tags, description FROM FileRegistry "
        "WHERE file_id = ? "
        "ORDER BY CASE WHEN tags IS NOT NULL AND tags != '' AND tags != '[разное]' THEN 0 ELSE 1 END "
        "LIMIT 1",
        (cand_id,),
    ) as cur:
        row = await cur.fetchone()
    if row:
        return row, "file_registry_id"
    async with db.execute(
        "SELECT sha256, file_id, tags, description FROM FileRegistry "
        "WHERE thumbnail_id = ? "
        "ORDER BY CASE WHEN tags IS NOT NULL AND tags != '' AND tags != '[разное]' THEN 0 ELSE 1 END "
        "LIMIT 1",
        (cand_id,),
    ) as cur:
        row = await cur.fetchone()
    if row:
        return row, "file_registry_thumb"
    return None, ""


async def _lookup_cached_media_verdict_db(
    db: Any,
    file_id: Optional[str],
    file_unique_id: Optional[str],
    board_id: Optional[str],
) -> Dict[str, Any]:
    row = None
    source = "miss"

    if file_id:
        row, source = await _fetch_fileregistry_row_by_id(db, file_id)

    # Reuse FileRegistry verdict across rotated Telegram file_ids via MediaReposts(file_unique_id) -> PostFiles
    if row is None and file_unique_id:
        repost_post_nums: List[int] = []
        if board_id:
            async with db.execute(
                "SELECT first_post_num FROM MediaReposts "
                "WHERE board_id = ? AND file_unique_id = ? AND first_post_num IS NOT NULL LIMIT 1",
                (board_id, file_unique_id),
            ) as cur:
                mr_row = await cur.fetchone()
                if mr_row and mr_row[0]:
                    repost_post_nums.append(int(mr_row[0]))
        if not repost_post_nums:
            async with db.execute(
                "SELECT first_post_num FROM MediaReposts "
                "WHERE file_unique_id = ? AND first_post_num IS NOT NULL LIMIT 3",
                (file_unique_id,),
            ) as cur:
                for mr_row in await cur.fetchall():
                    if mr_row and mr_row[0]:
                        p_num = int(mr_row[0])
                        if p_num not in repost_post_nums:
                            repost_post_nums.append(p_num)
        if repost_post_nums:
            placeholders = ",".join("?" for _ in repost_post_nums)
            candidate_ids: List[str] = []
            async with db.execute(
                f"SELECT original_file_id, thumbnail_file_id FROM PostFiles WHERE post_num IN ({placeholders}) LIMIT 6",
                repost_post_nums,
            ) as cur:
                for orig_fid, thumb_fid in await cur.fetchall():
                    for cid in (orig_fid, thumb_fid):
                        if cid and cid != file_id and cid not in candidate_ids:
                            candidate_ids.append(str(cid))
            for cid in candidate_ids:
                cand_row, _ = await _fetch_fileregistry_row_by_id(db, cid)
                if cand_row:
                    row = cand_row
                    source = "media_repost_fuid"
                    break

    if not row:
        return _empty_media_verdict("miss")

    sha_raw = str(row[0] or "").strip()
    sha_base = sha_raw.split("_")[0] if sha_raw else ""
    matched_fid = str(row[1] or file_id or "").strip()
    tags_val = str(row[2] or "").strip()
    desc_val = str(row[3] or "").strip()

    # Check BannedHashes directly (catches DeepCheck-confirmed hashes even if tags were ambiguous/cleared)
    if sha_base and len(sha_base) >= 16:
        async with db.execute(
            "SELECT reason FROM BannedHashes WHERE hash_value = ? OR hash_value = ? LIMIT 1",
            (sha_base, sha_raw),
        ) as cur:
            bh_row = await cur.fetchone()
        if bh_row:
            bh_reason = str(bh_row[0] or "banned_hash")
            bh_cat = _parse_banned_hash_category(bh_reason)
            return {
                "found": True,
                "is_extreme": True,
                "is_banned_hash": True,
                "category": bh_cat,
                "reason": bh_reason,
                "tags": tags_val,
                "description": desc_val,
                "sha256": sha_base,
                "source": "banned_hash",
                "safety_pending": False,
                "is_terminal": False,
                "matched_file_id": matched_fid,
            }

    low_tags = tags_val.lower()
    if low_tags in SAFETY_PENDING_TAGS:
        return {
            "found": True,
            "is_extreme": False,
            "is_banned_hash": False,
            "category": "",
            "reason": low_tags,
            "tags": tags_val,
            "description": desc_val,
            "sha256": sha_base,
            "source": source,
            "safety_pending": True,
            "is_terminal": False,
            "matched_file_id": matched_fid,
        }

    if not tags_val or low_tags in TERMINAL_NON_EXTREME_TAGS:
        return {
            "found": True,
            "is_extreme": False,
            "is_banned_hash": False,
            "category": "",
            "reason": "",
            "tags": tags_val,
            "description": desc_val,
            "sha256": sha_base,
            "source": source,
            "safety_pending": False,
            "is_terminal": bool(low_tags in TERMINAL_NON_EXTREME_TAGS),
            "matched_file_id": matched_fid,
        }

    is_ext, ext_cat, ext_reason = classify_extreme_media(tags_val, desc_val)
    return {
        "found": True,
        "is_extreme": bool(is_ext),
        "is_banned_hash": False,
        "category": ext_cat if is_ext else "",
        "reason": ext_reason if is_ext else "",
        "tags": tags_val,
        "description": desc_val,
        "sha256": sha_base,
        "source": source,
        "safety_pending": False,
        "is_terminal": False,
        "matched_file_id": matched_fid,
    }


async def lookup_cached_media_verdict(
    file_id: Optional[str] = None,
    file_unique_id: Optional[str] = None,
    board_id: Optional[str] = None,
    db: Any = None,
) -> Dict[str, Any]:
    """
    Reuses existing FileRegistry tags/description and BannedHashes verdicts with zero Telegram
    downloads and zero VLM/LLM calls. Resolves across rotated file_ids via file_unique_id
    (MediaReposts -> PostFiles -> FileRegistry) and thumbnail_id, with bounded TTL caching
    and loop-aware in-flight coalescing for concurrent identical requests.
    """
    clean_fid = str(file_id or "").strip() or None
    clean_fuid = str(file_unique_id or "").strip() or None
    if not clean_fid and not clean_fuid:
        return _empty_media_verdict("miss")

    cache_keys: List[str] = []
    if clean_fuid:
        cache_keys.append(f"fuid:{clean_fuid}")
    if clean_fid:
        cache_keys.append(f"fid:{clean_fid}")

    now = time.time()
    for ck in cache_keys:
        cached = _MEDIA_VERDICT_CACHE.get(ck)
        if cached is not None:
            exp_ts, val = cached
            if exp_ts > now:
                hit = dict(val)
                hit["source"] = "cache"
                return hit
            _MEDIA_VERDICT_CACHE.pop(ck, None)

    primary_key = cache_keys[0]
    loop = asyncio.get_running_loop()
    in_flight_map = _MEDIA_VERDICT_IN_FLIGHT.get(loop)
    if db is None:
        if in_flight_map is None:
            in_flight_map = {}
            _MEDIA_VERDICT_IN_FLIGHT[loop] = in_flight_map
        existing_fut = in_flight_map.get(primary_key)
        if existing_fut is not None and not existing_fut.done():
            res = await asyncio.shield(existing_fut)
            out = dict(res)
            out["source"] = "cache"
            return out
        fut: asyncio.Future[Dict[str, Any]] = loop.create_future()
        for ck in cache_keys:
            in_flight_map[ck] = fut
    else:
        fut = None

    try:
        db_conn = db if db is not None else await get_pool()
        verdict = await _lookup_cached_media_verdict_db(db_conn, clean_fid, clean_fuid, board_id)
        _store_media_verdict_cache(cache_keys, verdict, time.time())
        if fut is not None and not fut.done():
            fut.set_result(verdict)
        return dict(verdict)
    except Exception as exc:
        if fut is not None and not fut.done():
            fut.set_exception(exc)
            # Mark exception retrieved if no sibling awaited it
            fut.exception()
        raise
    finally:
        if fut is not None and in_flight_map is not None:
            for ck in cache_keys:
                if in_flight_map.get(ck) is fut:
                    in_flight_map.pop(ck, None)


async def get_extreme_strike_threshold(author_id: int, category: str = "") -> int:
    """
    Returns strike threshold for non-zero-tolerance categories:
      - DRAWN_CSAM (drawn toddlers): always 4 strikes (strikes 1..3 silently shadow-deleted).
      - Users with > 100 total posts across boards (COPRO/GURO/REAL_GORE): 4 strikes.
      - Users with <= 100 total posts: 2 strikes.
    """
    if category == "DRAWN_CSAM":
        return DRAWN_CSAM_STRIKE_THRESHOLD
    if not author_id or author_id <= 0:
        return STANDARD_STRIKE_THRESHOLD
    try:
        db = await get_pool()
        async with db.execute(
            "SELECT COALESCE(SUM(COALESCE(posts_count, 0)), 0) FROM Users WHERE user_id = ?",
            (int(author_id),),
        ) as cur:
            row = await cur.fetchone()
        total_posts = int(row[0] or 0) if row else 0
        if total_posts > VETERAN_POSTS_THRESHOLD:
            return VETERAN_STRIKE_THRESHOLD
    except Exception as exc:
        logger.warning("get_extreme_strike_threshold DB check failed for user=%s: %s", author_id, exc)
    return STANDARD_STRIKE_THRESHOLD


_STRIKE_LOCKS_BY_LOOP: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, Dict[int, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _get_user_strike_lock(author_id: int) -> asyncio.Lock:
    """Returns a per-user asyncio.Lock bound to the current running event loop."""
    loop = asyncio.get_running_loop()
    per_loop = _STRIKE_LOCKS_BY_LOOP.get(loop)
    if per_loop is None:
        per_loop = {}
        _STRIKE_LOCKS_BY_LOOP[loop] = per_loop
    lock = per_loop.get(author_id)
    if lock is None:
        lock = asyncio.Lock()
        per_loop[author_id] = lock
    return lock


def _find_duplicate_strike(
    strikes: List[Dict[str, Any]],
    post_num: int,
    file_id: str,
    now: float,
) -> Optional[Dict[str, Any]]:
    """Finds an existing strike matching post_num (>0) or file_id within the dedup window."""
    for s in strikes:
        if not isinstance(s, dict):
            continue
        if post_num and post_num > 0 and s.get("post_num") == post_num:
            return s
        if file_id and s.get("file_id") == file_id:
            s_ts = float(s.get("ts", 0) or 0)
            if abs(now - s_ts) <= DUPLICATE_STRIKE_WINDOW_SECONDS:
                return s
    return None


async def _persist_user_strikes(db: Any, author_id: int, board_id: str, strikes: List[Dict[str, Any]]) -> None:
    """Persists extreme_strikes into Users.active_items for (author_id, board_id)."""
    async with db_transaction(db):
        async with db.execute(
            "SELECT active_items FROM Users WHERE user_id = ? AND board_id = ?",
            (author_id, board_id),
        ) as cursor:
            row = await cursor.fetchone()

        items: Dict[str, Any] = {}
        if row and row[0]:
            try:
                loaded = json.loads(row[0])
                if isinstance(loaded, dict):
                    items = loaded
            except Exception:
                items = {}

        items["extreme_strikes"] = strikes
        payload = json.dumps(items, ensure_ascii=False)
        cur = await db.execute(
            "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
            (payload, author_id, board_id),
        )
        if cur.rowcount == 0:
            async with db.execute(
                "SELECT board_id FROM Users WHERE user_id = ? LIMIT 1",
                (author_id,),
            ) as fb_cur:
                fb_row = await fb_cur.fetchone()
            if fb_row:
                await db.execute(
                    "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                    (payload, author_id, fb_row[0]),
                )


async def register_extreme_strike(
    author_id: int,
    post_num: int,
    category: str,
    file_id: str,
    board_id: str,
    extra_file_ids: Optional[List[str]] = None,
    offending_ips: Optional[List[str]] = None,
) -> int:
    """
    Регистрирует страйк за экстремальный контент для пользователя (идемпотентно).
    Синхронизирует в памяти и в SQLite (Users.active_items['extreme_strikes']).
    Дедуплицирует по post_num (>0) или file_id в течение 120с.
    Возвращает актуальное количество страйков за последние 48 часов.
    """
    clean_file_ids: List[str] = []
    for raw_fid in ([file_id] if file_id else []) + list(extra_file_ids or []):
        s_fid = str(raw_fid or "").strip()
        if s_fid and s_fid not in clean_file_ids:
            clean_file_ids.append(s_fid)
    clean_ips: List[str] = []
    for raw_ip in (offending_ips or []):
        s_ip = str(raw_ip or "").strip()
        if s_ip and s_ip not in clean_ips:
            clean_ips.append(s_ip)

    async with _get_user_strike_lock(author_id):
        now = time.time()
        min_ts = now - STRIKE_WINDOW_SECONDS

        merged: List[Dict[str, Any]] = []

        def _append_if_unique(entry: Dict[str, Any]) -> None:
            if not isinstance(entry, dict):
                return
            entry_ts = float(entry.get("ts", 0) or 0)
            if entry_ts < min_ts:
                return
            e_post = int(entry.get("post_num", 0) or 0)
            e_file = str(entry.get("file_id", "") or "")
            if _find_duplicate_strike(merged, e_post, e_file, entry_ts) is None:
                merged.append(dict(entry))

        for cached in _EXTREME_STRIKES_CACHE.get(author_id, []):
            _append_if_unique(cached)

        db = None
        try:
            db = await get_pool()
            async with db.execute(
                "SELECT active_items FROM Users WHERE user_id = ?",
                (author_id,),
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                if not row or not row[0]:
                    continue
                try:
                    items = json.loads(row[0])
                except Exception:
                    continue
                if isinstance(items, dict):
                    for s in items.get("extreme_strikes", []):
                        _append_if_unique(s)
        except Exception as e:
            logger.debug(f"Failed to load extreme strikes from DB for {author_id}: {e}")

        dup = _find_duplicate_strike(merged, post_num, file_id, now)
        if dup is not None:
            updated_meta = False
            if post_num and post_num > 0 and not dup.get("post_num"):
                dup["post_num"] = post_num
                updated_meta = True
            existing_fids = list(dup.get("file_ids") or ([dup["file_id"]] if dup.get("file_id") else []))
            for fid_val in clean_file_ids:
                if fid_val not in existing_fids:
                    existing_fids.append(fid_val)
                    updated_meta = True
            if existing_fids:
                dup["file_ids"] = existing_fids
            existing_ips = list(dup.get("ips") or ([dup["ip"]] if dup.get("ip") else []))
            for ip_val in clean_ips:
                if ip_val not in existing_ips:
                    existing_ips.append(ip_val)
                    updated_meta = True
            if existing_ips:
                dup["ips"] = existing_ips
            _EXTREME_STRIKES_CACHE[author_id] = merged
            if updated_meta and db is not None:
                try:
                    await _persist_user_strikes(db, author_id, board_id, merged)
                except Exception as e:
                    logger.warning(f"Failed to update extreme strike metadata for user {author_id}: {e}")
            return len(merged)

        entry_obj: Dict[str, Any] = {
            "post_num": post_num,
            "category": category,
            "file_id": file_id or (clean_file_ids[0] if clean_file_ids else ""),
            "board_id": board_id,
            "ts": now,
        }
        if clean_file_ids:
            entry_obj["file_ids"] = clean_file_ids
        if clean_ips:
            entry_obj["ips"] = clean_ips
        merged.append(entry_obj)
        _EXTREME_STRIKES_CACHE[author_id] = merged

        if db is not None:
            try:
                await _persist_user_strikes(db, author_id, board_id, merged)
            except Exception as e:
                logger.warning(f"Failed to persist extreme strike for user {author_id}: {e}")

        return len(merged)



def get_all_admin_ids(board_id: Optional[str] = None) -> set[int]:
    """Возвращает объединенное множество всех ID глобальных и локальных админов."""
    admins = set(ADMIN_IDS)
    try:
        from shared_state import BOARD_CONFIG
        if board_id and board_id in BOARD_CONFIG:
            admins.update(BOARD_CONFIG[board_id].get('admins', set()))
    except Exception:
        pass
    return admins


def build_snitch_keyboard(user_id: int, board_id: str, post_num: int | None = None) -> InlineKeyboardMarkup:
    """
    Формирует инлайн-клавиатуру для Автостукача с действиями в 1 клик
    (без бана — только шедоумуты разной длительности, запрет медиа и снятие):
    - [👻 Мут 1ч]   -> snitch:mute1h:<user_id>:<board_id>:<post_num>
    - [👻 Мут 24ч]  -> snitch:mute:<user_id>:<board_id>:<post_num>
    - [👻 Мут 7д]   -> snitch:mute7d:<user_id>:<board_id>:<post_num>
    - [🔥 Сжечь + Мут 30д] -> snitch:burn30d:<user_id>:<board_id>:<post_num>
    - [🔇 Запретить медиа]  -> snitch:media:<user_id>:<board_id>:<post_num>
    - [🔓 Ошибка! Размутить] -> snitch:pardon:<user_id>:<board_id>:<post_num>
    """
    p_num = int(post_num or 0)
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(
                text="👻 Мут 1ч",
                callback_data=f"snitch:mute1h:{user_id}:{board_id}:{p_num}"
            ),
            InlineKeyboardButton(
                text="👻 Мут 24ч",
                callback_data=f"snitch:mute:{user_id}:{board_id}:{p_num}"
            ),
            InlineKeyboardButton(
                text="👻 Мут 7д",
                callback_data=f"snitch:mute7d:{user_id}:{board_id}:{p_num}"
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔥 Сжечь + Мут 30д",
                callback_data=f"snitch:burn30d:{user_id}:{board_id}:{p_num}"
            ),
            InlineKeyboardButton(
                text="🔇 Запретить медиа",
                callback_data=f"snitch:media:{user_id}:{board_id}:{p_num}"
            ),
        ],
        [
            InlineKeyboardButton(
                text="🔓 Ошибка! Размутить",
                callback_data=f"snitch:pardon:{user_id}:{board_id}:{p_num}"
            ),
        ],
    ])


_DISABLED_ALERT_ADMINS: set[int] = set()
_PERMANENT_ADMIN_DM_ERRORS = (
    "user is deactivated",
    "bot was blocked by the user",
    "chat not found",
    "user not found",
)


def _is_permanent_admin_dm_error(exc: Exception) -> bool:
    low = str(exc).lower()
    return any(tok in low for tok in _PERMANENT_ADMIN_DM_ERRORS)


def _mark_admin_dm_disabled_if_permanent(adm_id: int, exc: Exception, ctx: str) -> bool:
    if _is_permanent_admin_dm_error(exc):
        if adm_id not in _DISABLED_ALERT_ADMINS:
            _DISABLED_ALERT_ADMINS.add(adm_id)
            logger.warning(f"[{ctx}] Admin {adm_id} permanently unreachable ({exc}); suppressing further alert retries.")
        return True
    return False


async def send_auto_snitch_alert(
    bot: Any,
    user_id: int,
    board_id: str,
    post_num: Optional[int] = None,
    reason: str = "Подозрительная активность / вайп-атака",
    details: str = "",
    extra_info: str = ""
) -> int:
    """
    Формирует карточку инцидента «🚨 АВТОСТУКАЧ» и отправляет в админский чат/канал
    оповещений всем администраторам с инлайн-кнопками действий в 1 клик.
    Возвращает количество успешно отправленных алертов.
    """
    bot = _resolve_interactive_bot(bot)
    if not bot:
        logger.debug("[Auto-Snitch] Bot instance is None, alert suppressed.")
        return 0

    p_num_display = f"#{post_num}" if post_num and post_num > 0 else "—"
    anon_name = ""
    try:
        from common.anon_identity import generate_anon_name
        anon_name = generate_anon_name(user_id)
    except Exception:
        anon_name = f"Анон #{user_id % 10000:04d}"

    escaped_details = html_escape(details[:500]) if details else "Отсутствует"
    escaped_reason = html_escape(reason)

    alert_text = (
        f"🚨 <b>АВТОСТУКАЧ: ОБНАРУЖЕН НАРУШИТЕЛЬ</b>\n\n"
        f"👤 <b>Нарушитель:</b> <code>{user_id}</code> (<b>{anon_name}</b>)\n"
        f"📌 <b>Доска:</b> /{board_id}/\n"
        f"📩 <b>Пост:</b> {p_num_display}\n"
        f"⚠️ <b>Детектор:</b> {escaped_reason}\n"
        f"💬 <b>Контент:</b>\n"
        f"<blockquote>{escaped_details}</blockquote>\n"
    )
    if extra_info:
        alert_text += f"\nℹ️ <i>{html_escape(extra_info)}</i>\n"
    alert_text += "\n<i>Выберите действие одной кнопкой:</i>"

    markup = build_snitch_keyboard(user_id=user_id, board_id=board_id, post_num=post_num)
    target_admins = get_all_admin_ids(board_id)

    sent_count = 0
    for adm_id in target_admins:
        if adm_id in _DISABLED_ALERT_ADMINS:
            continue
        try:
            await bot.send_message(
                adm_id,
                alert_text,
                reply_markup=markup,
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            sent_count += 1
        except Exception as e:
            if not _mark_admin_dm_disabled_if_permanent(adm_id, e, "Auto-Snitch"):
                logger.warning(f"[Auto-Snitch] Failed to notify admin {adm_id}: {e}")

    if target_admins and sent_count == 0:
        logger.error(
            f"[Auto-Snitch] Alert delivery failed for ALL {len(target_admins)} admin(s) "
            f"(user={user_id}, board=/{board_id}/, post=#{post_num or 0}, reason={reason[:120]})"
        )

    return sent_count


async def send_safety_review_to_admins(
    bot: Any,
    image_bytes: Optional[bytes],
    file_id: str,
    reason: str = "Vision API safety_rejected",
    details: str = "",
    post_num: Optional[int] = None,
    author_id: Optional[int] = None,
    board_id: Optional[str] = None,
) -> int:
    """
    Отправляет админам в ЛС само медиа (под спойлером) + подробный разбор (время, юзер, пост, причина)
    и инлайн-кнопки решения в 1 клик (Шедоумут 1ч / 24ч / 7д / Сжечь+30д / Запретить медиа / Размутить).
    Используется при safety_rejected / safety_refusal / borderline teen NSFW.
    """
    bot = _resolve_interactive_bot(bot)
    if not bot:
        return 0

    from datetime import datetime, timezone
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # Разрешаем post_num / author_id / board_id если не переданы
    if not author_id or not post_num:
        try:
            db = await get_pool()
            if post_num:
                async with db.execute(
                    "SELECT post_num, author_id, board_id, timestamp FROM Posts WHERE post_num = ? LIMIT 1",
                    (int(post_num),),
                ) as cursor:
                    row = await cursor.fetchone()
            else:
                row = None
            if not row and file_id:
                async with db.execute(
                    """
                    SELECT p.post_num, p.author_id, p.board_id, p.timestamp
                    FROM Posts p
                    JOIN PostFiles pf ON p.post_num = pf.post_num
                    WHERE pf.original_file_id = ? OR pf.thumbnail_file_id = ?
                    ORDER BY p.post_num DESC LIMIT 1
                    """,
                    (file_id, file_id),
                ) as cursor:
                    row = await cursor.fetchone()
            if row:
                post_num = post_num or row[0]
                author_id = author_id if author_id is not None else row[1]
                board_id = board_id or row[2]
        except Exception as e:
            logger.debug(f"[SafetyReview] DB lookup error for {file_id}: {e}")

    board_id = board_id or "b"
    uid_val = int(author_id or 0)
    p_num_val = int(post_num or 0)
    p_num_display = f"#{p_num_val}" if p_num_val > 0 else "—"

    caption = (
        f"🛡️ <b>SAFETY REVIEW (ТРЕБУЕТСЯ РЕШЕНИЕ АДМИНА)</b>\n\n"
        f"🕒 <b>Время:</b> <code>{now_utc}</code>\n"
        f"👤 <b>Автор:</b> <code>{uid_val}</code>\n"
        f"📌 <b>Доска / Пост:</b> /{html_escape(str(board_id))}/ {p_num_display}\n"
        f"⚠️ <b>Причина:</b> {html_escape(reason[:200])}\n"
        f"📝 <b>Детали:</b> <i>{html_escape((details or 'Нет описания')[:300])}</i>\n"
        f"🖼️ <b>File ID:</b> <code>{html_escape(file_id[:40])}</code>\n\n"
        f"<i>Медиа скрыто под спойлером. Нажми для проверки и выбери действие:</i>"
    )
    markup = build_snitch_keyboard(user_id=uid_val, board_id=str(board_id), post_num=p_num_val)
    target_admins = get_all_admin_ids(str(board_id))

    from common.text_chunker import safe_html_truncate
    safe_caption = safe_html_truncate(caption, 1020)

    sent_count = 0
    for adm_id in target_admins:
        if adm_id in _DISABLED_ALERT_ADMINS:
            continue
        try:
            if image_bytes and len(image_bytes) > 64:
                from aiogram.types import BufferedInputFile
                photo_file = BufferedInputFile(image_bytes, filename="safety_review.jpg")
                await bot.send_photo(
                    adm_id,
                    photo=photo_file,
                    caption=safe_caption,
                    reply_markup=markup,
                    parse_mode="HTML",
                    has_spoiler=True,
                )
            else:
                await bot.send_message(
                    adm_id,
                    caption,
                    reply_markup=markup,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
            sent_count += 1
        except Exception as e:
            if _mark_admin_dm_disabled_if_permanent(adm_id, e, "SafetyReview"):
                continue
            logger.debug(f"[SafetyReview] Photo send failed for admin {adm_id} ({e}), falling back to text.")
            try:
                await bot.send_message(
                    adm_id,
                    caption,
                    reply_markup=markup,
                    parse_mode="HTML",
                    disable_web_page_preview=True,
                )
                sent_count += 1
            except Exception as e2:
                if not _mark_admin_dm_disabled_if_permanent(adm_id, e2, "SafetyReview"):
                    logger.warning(f"[SafetyReview] Text fallback failed for admin {adm_id}: {e2}")

    if target_admins and sent_count == 0:
        logger.error(
            f"[SafetyReview] Review delivery failed for ALL {len(target_admins)} admin(s) "
            f"(file={file_id[:16]}, post=#{p_num_val}, user={uid_val}, reason={reason[:120]})"
        )

    return sent_count


async def clear_user_extreme_strikes(author_id: int, board_id: Optional[str] = 'b') -> None:
    """
    Полностью очищает историю страйков пользователя в RAM и SQLite (при оправдании админом).
    При board_id in (None, 'ALL', 'all') очищает страйки на всех досках пользователя.
    """
    async with _get_user_strike_lock(author_id):
        _EXTREME_STRIKES_CACHE.pop(author_id, None)
        try:
            db = await get_pool()
            async with db_transaction(db):
                if board_id is None or str(board_id).upper() == 'ALL':
                    async with db.execute(
                        "SELECT board_id, active_items FROM Users WHERE user_id = ?",
                        (author_id,),
                    ) as cursor:
                        rows = await cursor.fetchall()
                else:
                    async with db.execute(
                        "SELECT board_id, active_items FROM Users WHERE user_id = ? AND board_id = ?",
                        (author_id, board_id),
                    ) as cursor:
                        rows = await cursor.fetchall()

                for b_id, raw_items in rows:
                    if not raw_items:
                        continue
                    try:
                        items = json.loads(raw_items)
                    except Exception as json_err:
                        logger.debug(
                            f"[clear_user_extreme_strikes] Corrupt active_items JSON for user {author_id} on /{b_id}/: {json_err}"
                        )
                        continue
                    if isinstance(items, dict) and "extreme_strikes" in items:
                        items["extreme_strikes"] = []
                        await db.execute(
                            "UPDATE Users SET active_items = ? WHERE user_id = ? AND board_id = ?",
                            (json.dumps(items, ensure_ascii=False), author_id, b_id),
                        )
        except Exception as e:
            logger.warning(f"[clear_user_extreme_strikes] Error resetting strikes for {author_id}: {e}")


# ==============================================================================
# 3. LOCKDOWN & DEFENSE EXECUTION
# ==============================================================================

def _resolve_bot(bot: Any) -> Any:
    """Returns bot if provided, otherwise falls back to global_bot_pool.get_main_bot()."""
    if bot is not None:
        return bot
    try:
        from common.bot_pool import global_bot_pool
        if global_bot_pool is not None and hasattr(global_bot_pool, "get_main_bot"):
            return global_bot_pool.get_main_bot()
    except Exception as bot_err:
        logger.debug(f"[AUTO-DEFENSE] global_bot_pool.get_main_bot() fallback failed: {bot_err}")
    return None


def _resolve_interactive_bot(bot: Any) -> Any:
    """Возвращает опрашиваемого бота для интерактивных кнопок (заменяет upload-only ботов на main_bot)."""
    resolved = _resolve_bot(bot)
    if resolved is None:
        return None
    try:
        from common.bot_pool import global_bot_pool
        if (
            global_bot_pool is not None
            and hasattr(global_bot_pool, "is_upload_only_bot")
            and global_bot_pool.is_upload_only_bot(resolved)
        ):
            main_bot = global_bot_pool.get_main_bot()
            if main_bot is not None:
                return main_bot
    except Exception as bot_err:
        logger.debug(f"[AUTO-DEFENSE] _resolve_interactive_bot fallback failed: {bot_err}")
    return resolved


async def _ensure_post_shadowed(file_id: str, post_num: int = 0) -> Tuple[bool, List[int]]:
    """
    Гарантирует теневое скрытие (Posts.is_shadow = 1) для file_id и явного post_num.
    Возвращает (shadow_confirmed, affected_post_nums).
    Не врёт об успехе, если PostFiles не сматчился или обновление БД упало.
    """
    affected: List[int] = []
    try:
        raw_affected = await apply_auto_censure(file_id, "shadow")
        if raw_affected:
            affected.extend(int(p) for p in raw_affected if p)
    except Exception as e:
        logger.warning(f"apply_auto_censure(shadow) failed for {file_id[:16]}: {e}")

    target_post_num = int(post_num or 0)
    shadow_ok = bool(affected)

    if target_post_num > 0:
        if target_post_num in affected:
            shadow_ok = True
        else:
            try:
                db = await get_pool()
                async with db_transaction(db):
                    async with db.execute(
                        "SELECT is_shadow FROM Posts WHERE post_num = ? LIMIT 1",
                        (target_post_num,),
                    ) as cur:
                        row = await cur.fetchone()
                    if row is None:
                        logger.error(
                            f"Shadow fallback failed: post #{target_post_num} not found in Posts for {file_id[:16]}"
                        )
                        shadow_ok = False
                    elif row[0]:
                        shadow_ok = True
                    else:
                        async with db.execute(
                            "UPDATE Posts SET is_shadow = 1 WHERE post_num = ?",
                            (target_post_num,),
                        ) as upd:
                            if upd.rowcount and upd.rowcount > 0:
                                affected.append(target_post_num)
                                shadow_ok = True
                                logger.warning(
                                    f"🕶️ [AUTO-DEFENSE] Direct shadow fallback set Posts.is_shadow=1 for #{target_post_num} (file={file_id[:16]})."
                                )
                            else:
                                shadow_ok = False
                                logger.error(
                                    f"Shadow fallback UPDATE affected 0 rows for post #{target_post_num} (file={file_id[:16]})"
                                )
            except Exception as db_err:
                logger.error(
                    f"Shadow fallback DB error for post #{target_post_num} (file={file_id[:16]}): {db_err}"
                )
                shadow_ok = False

    if affected:
        try:
            db = await get_pool()
            now_ts = time.time()
            async with db_transaction(db):
                await db.executemany(
                    "INSERT OR IGNORE INTO BroadcastQueue (post_num, created_at, is_sent_to_tg) VALUES (?, ?, 1)",
                    [(int(pid), now_ts) for pid in sorted(set(affected)) if int(pid) > 0],
                )
        except Exception as bq_err:
            logger.debug(f"[AUTO-DEFENSE] BroadcastQueue shadow sync note: {bq_err}")

    return shadow_ok, affected


async def _ban_file_hash_in_db(file_id: Optional[str], category: str, reason: str) -> None:
    """Добавляет SHA-256 файла в BannedHashes, чтобы твинки не смогли перезалить файл."""
    if not file_id:
        return
    try:
        db = await get_pool()
        async with db.execute(
            "SELECT sha256 FROM FileRegistry WHERE file_id = ? OR thumbnail_id = ? LIMIT 1",
            (file_id, file_id),
        ) as cur:
            row = await cur.fetchone()
        if not row or not row[0]:
            return
        sha_val = str(row[0]).split("_")[0]
        if len(sha_val) < 16:
            return
        async with db_transaction(db):
            await db.execute(
                "INSERT OR IGNORE INTO BannedHashes (hash_value, hash_type, reason) VALUES (?, 'sha256', ?)",
                (sha_val, f"auto_{category.lower()}: {reason[:120]}"),
            )
        clear_media_verdict_cache(file_id=file_id)
        logger.warning(f"🔒 [BannedHashes] Added sha256={sha_val[:12]}... ({category})")
    except Exception as e:
        logger.warning(f"Failed to record BannedHashes for {file_id}: {e}")


async def execute_extreme_lockdown(
    bot: Any,
    author_id: int,
    board_id: str,
    category: str,
    reason: str,
    offending_post_nums: List[int],
    permanent: bool = False,
    file_id: Optional[str] = None,
    strike_threshold: Optional[int] = None,
):
    """
    Применяет полный локдаун к нарушителю (CSAM / Зоофилия / Живодерство / Копро / Гуро):
    1. Авто-тоггл медиа (shadow_ban_media = 1, gif/sticker ban при permanent) в БД и RAM.
    2. Авто-шедоумут на ВСЕХ досках (перманентно до 2100 для ZERO_TOLERANCE, иначе 24ч).
    3. Бан SHA-256 файла в BannedHashes.
    4. Авто-удаление постов спамера за последние 15 минут + точечных offending_post_nums.
    5. Логирование в GlobalLogs и уведомление администраторов.
    """
    # 0. ЗАЩИТА АДМИНОВ И АНОНИМНЫХ ПОСТОВ САЙТА (author_id <= 0):
    # Никогда не применяем массовый вайп/локдаун к author_id=0 (иначе снесёт все анонимные посты сайта).
    if not author_id or author_id <= 0:
        logger.warning(f"🛡️ [AUTO-DEFENSE] Skipping user lockdown for anonymous/invalid author_id={author_id} (category={category}).")
        return
    if author_id in get_all_admin_ids(board_id):
        logger.warning(f"🛡️ [AUTO-DEFENSE] Skipping lockdown for admin user {author_id} (category={category}).")
        return

    bot = _resolve_bot(bot)

    is_perm = permanent or (category in (ZERO_TOLERANCE_CATEGORIES - {'ANIMAL_ABUSE'}))
    eff_threshold = int(strike_threshold) if strike_threshold and strike_threshold > 0 else STANDARD_STRIKE_THRESHOLD
    logger.critical(
        f"🚨 [AUTO-DEFENSE LOCKDOWN] User {author_id} triggered {'ZERO-TOLERANCE' if is_perm else f'>={eff_threshold} strikes'} ({category}). Applying lockdown!"
    )

    candidate_file_ids: List[str] = []
    if file_id:
        candidate_file_ids.append(file_id)
    for s in _EXTREME_STRIKES_CACHE.get(author_id, []):
        if not isinstance(s, dict):
            continue
        s_fids = ([s.get("file_id")] if s.get("file_id") else []) + list(s.get("file_ids") or [])
        for s_fid in s_fids:
            if s_fid and s_fid not in candidate_file_ids:
                candidate_file_ids.append(s_fid)
    candidate_ips: List[str] = []
    clean_post_nums = list(dict.fromkeys(int(p) for p in offending_post_nums if p and int(p) > 0))
    if clean_post_nums:
        try:
            db = await get_pool()
            for idx in range(0, len(clean_post_nums), 500):
                chunk = clean_post_nums[idx:idx + 500]
                placeholders = ",".join("?" for _ in chunk)
                async with db.execute(
                    f"SELECT original_file_id, thumbnail_file_id FROM PostFiles WHERE post_num IN ({placeholders})",
                    chunk,
                ) as cur:
                    for orig_fid, thumb_fid in await cur.fetchall():
                        for fid in (orig_fid, thumb_fid):
                            if fid and fid not in candidate_file_ids:
                                candidate_file_ids.append(fid)
                async with db.execute(
                    f"SELECT ip FROM Posts WHERE post_num IN ({placeholders}) AND ip IS NOT NULL AND ip != ''",
                    chunk,
                ) as ip_cur:
                    for (raw_p_ip,) in await ip_cur.fetchall():
                        clean_p_ip = str(raw_p_ip or "").strip()
                        if clean_p_ip and clean_p_ip not in candidate_ips:
                            candidate_ips.append(clean_p_ip)
        except Exception as pf_err:
            logger.debug(f"[BannedHashes] PostFiles/Posts lookup error during lockdown: {pf_err}")

    for fid in candidate_file_ids:
        await _ban_file_hash_in_db(fid, category, reason)

    # Ensure offender's file_id(s) & IP(s) stay recorded on extreme_strikes so snitch:pardon can unban BannedHashes & IP even after Posts deletion
    try:
        target_pnum = clean_post_nums[-1] if clean_post_nums else 0
        await register_extreme_strike(
            author_id,
            target_pnum,
            category,
            file_id or (candidate_file_ids[0] if candidate_file_ids else ""),
            board_id,
            extra_file_ids=candidate_file_ids,
            offending_ips=candidate_ips,
        )
    except Exception as strike_err:
        logger.warning(
            f"[AUTO-DEFENSE] Failed to persist strike metadata for pardon (user={author_id}, category={category}): {strike_err}"
        )

    # 1. Авто-тоггл медиа (shadow_ban_media = 1; nsfw_spoiler НЕ трогаем, чтобы не палить шедоубан входящими спойлерами!)
    try:
        db = await get_pool()
        async with db_transaction(db):
            if is_perm:
                await db.execute(
                    "UPDATE Users SET shadow_ban_media = 1, shadow_ban_gif = 1, shadow_ban_sticker = 1 WHERE user_id = ?",
                    (author_id,)
                )
            else:
                await db.execute(
                    "UPDATE Users SET shadow_ban_media = 1 WHERE user_id = ?",
                    (author_id,)
                )

        # Синхронизация в RAM для всех досок
        try:
            from shared_state import board_data, BOARDS
            for b in BOARDS:
                if b in board_data:
                    u_set = board_data[b].setdefault('user_settings', {}).setdefault(author_id, {
                        'nsfw': False, 'hide': set(), 'shadow_gif': is_perm, 'shadow_sticker': is_perm, 'shadow_media': True
                    })
                    u_set['shadow_media'] = True
                    if is_perm:
                        u_set['shadow_gif'] = True
                        u_set['shadow_sticker'] = True
        except Exception as e:
            logger.warning(f"RAM media_toggle sync error: {e}")

        media_scope_label = "навсегда ЗАПРЕТИЛА медиа" if is_perm else "временно отключила медиа (до пересмотра / pardon)"
        await log_global_event(
            'bot',
            f"🔇 AUTO-MEDIA_TOGGLE: Система {media_scope_label} юзеру {author_id} (Text-only mode) за {category}"
        )
    except Exception as e:
        logger.error(f"Failed to set shadow_ban_media for {author_id}: {e}")

    # 2. Авто-шедоумут на ВСЕХ досках (перманентно до 2100 для zero-tolerance, 24ч для остальных)
    smute_duration = 86400
    try:
        from shared_state import BOARDS
        from common.spam_filter import apply_shadow_mute_multi_boards
        mute_reason = f'auto_zero_tolerance_{category.lower()}' if is_perm else f'auto_copro_guro_{category.lower()}'
        dur_sec = max(86400.0, PERMANENT_BAN_TIMESTAMP - time.time()) if is_perm else float(smute_duration)
        await apply_shadow_mute_multi_boards(
            user_id=author_id,
            board_ids=list(BOARDS),
            duration_seconds=dur_sec,
            reason=mute_reason
        )
        await log_global_event(
            'bot',
            f"🔇 AUTO-SHADOWMUTE: Юзер {author_id} получил {'ВЕЧНЫЙ шедоумут (до 2100)' if is_perm else f'шедоумут на {smute_duration}с'} на ВСЕХ досках (авто-защита {category}: {reason[:100]})"
        )
    except Exception as e:
        logger.error(f"Failed to shadowmute {author_id}: {e}")

    # 3. Удаление постов спамера
    deleted_count = 0
    try:
        import sys
        main_mod = sys.modules.get('main')
        if main_mod is not None and not (
            hasattr(main_mod, 'delete_user_posts') or hasattr(main_mod, 'delete_single_post')
        ):
            main_mod = None
        if main_mod is None:
            main_entry = sys.modules.get('__main__')
            if main_entry is not None and (
                hasattr(main_entry, 'delete_user_posts') or hasattr(main_entry, 'delete_single_post')
            ):
                main_mod = main_entry
        if main_mod is None:
            # Не импортируем бот-модуль main вслепую внутри процесса/воркера site_tgach
            main_entry = sys.modules.get('__main__')
            main_file = str(getattr(main_entry, '__file__', '') or '').replace('\\', '/')
            is_site_runtime = (
                'site_tgach.main' in sys.modules
                or 'site_tgach.tagging_worker' in sys.modules
                or 'site_tgach.neuro_moderator' in sys.modules
                or 'uvicorn' in sys.modules
                or 'site_tgach/' in main_file
            )
            if not is_site_runtime:
                try:
                    import main as _bot_main
                    if hasattr(_bot_main, 'delete_user_posts') or hasattr(_bot_main, 'delete_single_post'):
                        main_mod = _bot_main
                except Exception:
                    pass

        delete_user_posts = getattr(main_mod, 'delete_user_posts', None) if main_mod is not None else None
        delete_single_post = getattr(main_mod, 'delete_single_post', None) if main_mod is not None else None
        if not delete_user_posts or not delete_single_post:
            try:
                import post_helpers
                delete_user_posts = delete_user_posts or getattr(post_helpers, 'delete_user_posts', None)
                delete_single_post = delete_single_post or getattr(post_helpers, 'delete_single_post', None)
            except Exception:
                pass

        # Сначала удаляем конкретные зафиксированные посты с шок-контентом
        if delete_single_post and bot:
            for p_num in clean_post_nums:
                try:
                    del_res = await delete_single_post(p_num, bot)
                    if del_res:
                        deleted_count += 1
                except Exception as del_err:
                    logger.warning(f"Failed to delete offending post #{p_num}: {del_err}")

        # Сносим посты юзера за последние 15 минут на ВСЕХ досках (старые нормальные посты не трогаем)
        if bot and delete_user_posts:
            wiped = await delete_user_posts(bot, author_id, 15, 'all')
            deleted_count += wiped
    except Exception as e:
        logger.error(f"Failed to wipe posts for {author_id}: {e}")

    await log_global_event(
        'bot',
        f"🚮 AUTO-WIPE: Снесено {deleted_count} постов спамера {author_id} за последние 15 минут на ВСЕХ досках (старые сохранены)"
    )

    # 4. Уведомление админов в Telegram
    if bot:
        trigger_text = (
            "Нейросеть выявила критическое нарушение (Zero-Tolerance, 1 страйк)."
            if is_perm
            else f"Нейросеть выявила повторный сброс шок-контента (>={eff_threshold} страйков за 48ч)."
        )
        safe_cat = html_escape(str(category))
        safe_board = html_escape(str(board_id))
        safe_reason = html_escape(str(reason)[:300])
        alert_text = (
            f"🚨 <b>АВТО-ЗАЩИТА: СПАМЕР {safe_cat} НЕЙТРАЛИЗОВАН</b>\n\n"
            f"{trigger_text}\n\n"
            f"👤 <b>User ID:</b> <code>{author_id}</code>\n"
            f"📌 <b>Доска:</b> /{safe_board}/\n"
            f"🏷️ <b>Категория:</b> {safe_cat} ({safe_reason})\n"
            f"🗑 <b>Удалено постов:</b> {deleted_count} (зачистка за 15 минут)\n\n"
            f"🛡️ <b>Примененные санкции:</b>\n"
            f"• 🔇 <b>Media Toggle:</b> Все медиа запрещены (Text-only mode)\n"
            f"• 👻 <b>Шедоумут:</b> {'ВЕЧНЫЙ (до 2100)' if is_perm else '24 часа'}\n"
            f"• 🔥 <b>Посты:</b> Удалены за последние 15 минут из БД, каналов и ЛС (посты старше 15 минут сохранены)."
        )
        markup = build_snitch_keyboard(
            user_id=author_id,
            board_id=board_id,
            post_num=clean_post_nums[-1] if clean_post_nums else None
        )
        target_admins = get_all_admin_ids(board_id)
        sent_admins = 0
        for adm in target_admins:
            if adm in _DISABLED_ALERT_ADMINS:
                continue
            try:
                await bot.send_message(adm, alert_text, reply_markup=markup, parse_mode="HTML")
                sent_admins += 1
            except Exception as adm_err:
                if not _mark_admin_dm_disabled_if_permanent(adm, adm_err, "AUTO-DEFENSE"):
                    logger.warning(
                        f"[AUTO-DEFENSE] Failed to send lockdown alert to admin {adm} (user={author_id}, category={category}): {adm_err}"
                    )
        if target_admins and sent_admins == 0:
            logger.error(
                f"[AUTO-DEFENSE] Lockdown alert failed for ALL {len(target_admins)} admin(s) "
                f"(user={author_id}, category={category}, board=/{board_id}/)"
            )


# ==============================================================================
# 4. MAIN DISPATCHER ENTRYPOINT
# ==============================================================================

async def process_file_extreme_defense(
    bot: Any,
    file_id: str,
    tags: str,
    description: str = "",
    post_num: Optional[int] = None,
    author_id: Optional[int] = None,
    board_id: Optional[str] = None,
    force_category: Optional[str] = None,
    force_reason: Optional[str] = None,
) -> bool:
    """
    Главная точка входа для проверки контента после теггинга нейросетью.
    Возвращает True если файл определен как экстремальный контент и обработан.
    """
    if force_category and force_category in _KNOWN_EXTREME_CATEGORIES:
        is_ext = True
        category = force_category
        reason = force_reason or f"Cached/banned hash match: {force_category}"
    else:
        is_ext, category, reason = classify_extreme_media(tags, description)
    if not is_ext:
        return False

    logger.warning(
        f"⚠️ [EXTREME MEDIA DETECTED] File: {file_id[:16]}... | Category: {category} | Reason: {reason}"
    )

    # Разрешаем post_num, author_id, board_id если они не переданы.
    # Если post_num передан явно (напр., 0 для pre-post блока в check_spam или анонимный пост author_id=0),
    # НЕ перетираем его чужим более старым постом с тем же file_id из PostFiles.
    explicit_pre_post = (post_num == 0 and author_id is not None)
    if not explicit_pre_post and (not author_id or post_num is None):
        try:
            db = await get_pool()
            row = None
            if post_num and int(post_num) > 0:
                async with db.execute(
                    "SELECT post_num, author_id, board_id FROM Posts WHERE post_num = ? LIMIT 1",
                    (int(post_num),),
                ) as cursor:
                    row = await cursor.fetchone()
            if not row:
                if author_id and int(author_id) > 0:
                    # Scope reverse lookup to the known author so reposts never steal another user's post_num
                    query = """
                        SELECT p.post_num, p.author_id, p.board_id
                        FROM Posts p
                        JOIN PostFiles pf ON p.post_num = pf.post_num
                        WHERE (pf.original_file_id = ? OR pf.thumbnail_file_id = ?)
                          AND p.author_id = ?
                        ORDER BY p.post_num DESC LIMIT 1
                    """
                    params: tuple[Any, ...] = (file_id, file_id, int(author_id))
                else:
                    query = """
                        SELECT p.post_num, p.author_id, p.board_id
                        FROM Posts p
                        JOIN PostFiles pf ON p.post_num = pf.post_num
                        WHERE pf.original_file_id = ? OR pf.thumbnail_file_id = ?
                        ORDER BY p.post_num DESC LIMIT 1
                    """
                    params = (file_id, file_id)
                async with db.execute(query, params) as cursor:
                    row = await cursor.fetchone()
            if row:
                if post_num is None or (post_num == 0 and author_id is None):
                    post_num = row[0]
                if author_id is None:
                    author_id = row[1]
                elif not author_id and int(row[0]) == int(post_num):
                    author_id = row[1]
                board_id = board_id or row[2]
        except Exception as e:
            logger.warning(f"Failed to lookup author for file {file_id}: {e}")

    # Если автор так и не найден (или это анонимный пост сайта author_id=0), скрываем файл, сносим копии и баним SHA-256
    if not author_id:
        shadow_ok, _ = await _ensure_post_shadowed(file_id, post_num or 0)
        try:
            await _ban_file_hash_in_db(file_id, category, reason)
        except Exception as ban_err:
            logger.warning(f"Anon/site hash ban error for {file_id[:16]}: {ban_err}")
        try:
            if bot and post_num and post_num > 0:
                from common.database import get_all_channel_copies
                from post_helpers import _delete_posts_from_channels
                channel_copies = await get_all_channel_copies(post_num)
                if channel_copies:
                    await _delete_posts_from_channels(
                        [(c_id, m_id, board_id or 'b') for c_id, m_id in channel_copies],
                        bot
                    )
        except Exception as ch_err:
            logger.warning(f"Anon/site channel delete error for post #{post_num or 0}: {ch_err}")
        status_note = "скрыт и хэш забанен" if shadow_ok else "НЕ УДАЛОСЬ скрыть в БД (требуется ручная проверка), хэш забанен"
        await log_global_event(
            'bot',
            f"⚠️ AUTO-DEFENSE (anon/site): Пост #{post_num or 0} {status_note} (теги: {category})."
        )
        return True

    board_id = board_id or 'b'
    post_num = post_num or 0

    # Админов автозащита не мутит и не банит (только лог)
    if author_id in get_all_admin_ids(board_id):
        logger.warning(f"🛡️ [EXTREME MEDIA] Skipping auto-punishment for admin {author_id} (post #{post_num}, category={category}).")
        return False

    bot = _resolve_bot(bot)

    is_zero_tolerance = category in ZERO_TOLERANCE_CATEGORIES
    if category == "ANIMAL_ABUSE" and not is_unambiguous_animal_abuse(tags, description):
        # Downgrade single-shot / ambiguous / non-explicit ANIMAL_ABUSE to blur + urgent admin review
        # instead of instant destructive wipe + year-2100 permanent ban.
        logger.warning(
            f"🛡️ [EXTREME MEDIA] Downgrading ambiguous/non-explicit ANIMAL_ABUSE for {file_id[:16]}... "
            f"(post #{post_num}, user {author_id}) to BLUR + admin safety review (no auto-ban)."
        )
        try:
            await apply_auto_censure(file_id, "blur")
        except Exception as e:
            logger.warning(f"Ambiguous ANIMAL_ABUSE blur censure error: {e}")
        await log_global_event(
            'bot',
            f"🛡️ AUTO-DEFENSE REVIEW (ANIMAL_ABUSE downgraded): Пост #{post_num} юзера {author_id} заблюрен и отправлен на проверку админам (без авто-бана)."
        )
        if bot:
            try:
                await send_safety_review_to_admins(
                    bot=bot,
                    image_bytes=None,
                    file_id=file_id,
                    reason="Спорный ANIMAL_ABUSE (без явных признаков пыток/убийства — без авто-бана)",
                    details=f"Теги: {tags[:120]} | Описание: {description[:160]}",
                    post_num=post_num,
                    author_id=author_id,
                    board_id=board_id,
                )
            except Exception as rev_err:
                logger.warning(f"Failed to send ambiguous ANIMAL_ABUSE review DM: {rev_err}")
        return True

    # Регистрируем страйк и выбираем порог (4 для DRAWN_CSAM или ветеранов > 100 постов, иначе 2)
    strike_threshold = (
        STANDARD_STRIKE_THRESHOLD
        if is_zero_tolerance
        else await get_extreme_strike_threshold(author_id, category=category)
    )
    strikes = await register_extreme_strike(author_id, post_num, category, file_id, board_id)
    logger.warning(
        f"⚠️ User {author_id} has {strikes}/{strike_threshold} active extreme strikes ({category}) on /{board_id}/"
    )

    if not is_zero_tolerance and strikes < strike_threshold:
        # До порога (DRAWN_CSAM/COPRO/GURO/REAL_GORE): теневое скрытие поста и очистка архива/каналов
        shadow_ok, _ = await _ensure_post_shadowed(file_id, post_num)
        if bot and post_num > 0:
            try:
                from common.database import get_all_channel_copies
                from post_helpers import _delete_posts_from_channels
                channel_copies = await get_all_channel_copies(post_num)
                if channel_copies:
                    await _delete_posts_from_channels(
                        [(c_id, m_id, board_id) for c_id, m_id in channel_copies],
                        bot
                    )
            except Exception as ch_err:
                logger.warning(f"Strike {strikes} channel delete error for post #{post_num}: {ch_err}")

        is_veteran_silent = (strike_threshold == VETERAN_STRIKE_THRESHOLD) or (category == "DRAWN_CSAM")
        silent_mode_label = "silent drawn_csam shadow" if category == "DRAWN_CSAM" else "silent veteran"
        remaining = strike_threshold - strikes
        if shadow_ok:
            if is_veteran_silent:
                log_msg = (
                    f"⚠️ AUTO-DEFENSE STRIKE {strikes}/{strike_threshold} ({silent_mode_label}): "
                    f"Пост #{post_num} юзера {author_id} молча скрыт в тень "
                    f"(теги: {category}; причина: {reason[:100]}). До локдауна: {remaining}."
                )
            else:
                log_msg = (
                    f"⚠️ AUTO-DEFENSE STRIKE {strikes}: Пост #{post_num} юзера {author_id} скрыт "
                    f"(теги: {category}; причина: {reason[:100]}). При повторе будет локдаун."
                )
            extra_info = (
                f"Пост скрыт в тень. До локдауна осталось страйков: {remaining}."
                if remaining > 1
                else "Пост скрыт в тень. При повторе будет полный локдаун."
            )
        else:
            log_msg = (
                f"⚠️ AUTO-DEFENSE STRIKE {strikes}: НЕ УДАЛОСЬ скрыть пост #{post_num} юзера {author_id} в БД "
                f"(теги: {category}; причина: {reason[:100]}). Требуется ручная проверка! "
                f"({strikes}/{strike_threshold})"
            )
            extra_info = "ВНИМАНИЕ: Не удалось подтвердить скрытие поста в БД (is_shadow). Требуется ручная проверка!"

        await log_global_event('bot', log_msg)
        # Для ветеранов (>100 постов) до 4-го страйка молча удаляем в тени без алертов,
        # кроме случая, когда скрытие в БД НЕ подтвердилось (нужно ручное вмешательство).
        if bot and (not is_veteran_silent or not shadow_ok):
            try:
                await send_auto_snitch_alert(
                    bot=bot,
                    user_id=author_id,
                    board_id=board_id,
                    post_num=post_num,
                    reason=f"Страйк {strikes}/{strike_threshold} [{category}]: {reason}",
                    details=f"Шок-контент (теги: {tags[:120]}, описание: {description[:120]})",
                    extra_info=extra_info,
                )
            except Exception as snitch_err:
                logger.warning(f"Failed to send snitch alert on strike {strikes}: {snitch_err}")
        return True

    # ZERO-TOLERANCE (1-й страйк) или достигнут порог страйков (2 / 4 для ветеранов > 100 постов): ПОЛНЫЙ ЛОКДАУН
    if is_zero_tolerance:
        zt_shadow_ok, _ = await _ensure_post_shadowed(file_id, post_num)
        if not zt_shadow_ok:
            logger.error(
                f"🚨 [AUTO-DEFENSE] Failed to confirm shadow hide before ZERO-TOLERANCE lockdown "
                f"(post=#{post_num}, user={author_id}, file={file_id[:16]}, category={category})"
            )

    user_strikes_data = _EXTREME_STRIKES_CACHE.get(author_id, [])
    offending_posts = [s.get('post_num', 0) for s in user_strikes_data if s.get('post_num', 0) > 0]
    if post_num and post_num not in offending_posts:
        offending_posts.append(post_num)

    await execute_extreme_lockdown(
        bot=bot,
        author_id=author_id,
        board_id=board_id,
        category=category,
        reason=reason,
        offending_post_nums=offending_posts,
        permanent=is_zero_tolerance,
        file_id=file_id,
        strike_threshold=strike_threshold,
    )
    return True
