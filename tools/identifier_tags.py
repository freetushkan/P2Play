"""Strict typed categories and provider identifiers carried in MediaMesh tags.

Every category uses category:<label>; every provider identifier uses
id:<provider>:<value>. Untyped and legacy tag forms are rejected.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_RECORD_TAGS = 64
MAX_TAG_BYTES = 128
_PROVIDER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,23}$")
_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+-]{1,96}$")
_CATEGORY_PREFIX = "category:"
_IMDB_RE = re.compile(r"^(?:tt)?([0-9]{1,94})$", re.IGNORECASE)
_KP_RE = re.compile(r"^([0-9]{1,12})$")

PROVIDER_ALIASES = {
    "kp": "kinopoisk", "kinopoisk": "kinopoisk", "imdb": "imdb",
    "themoviedb": "tmdb", "tmdb": "tmdb", "thetvdb": "tvdb",
    "tvdb": "tvdb", "tvmaze": "tvmaze", "myanimelist": "mal",
    "mal": "mal", "anilist": "anilist",
}

IDENTIFIER_FIELDS = {
    "IMDBID": "imdb", "IMDB_ID": "imdb",
    "KPID": "kinopoisk", "KP_ID": "kinopoisk",
    "KINOPOISKID": "kinopoisk", "KINOPOISK_ID": "kinopoisk",
    "TMDBID": "tmdb", "TMDB_ID": "tmdb",
    "TVDBID": "tvdb", "TVDB_ID": "tvdb",
    "TVMAZEID": "tvmaze", "TVMAZE_ID": "tvmaze",
    "MALID": "mal", "MAL_ID": "mal",
    "ANILISTID": "anilist", "ANILIST_ID": "anilist",
}


def _provider_name(provider: Any) -> str:
    if not isinstance(provider, str):
        return ""
    name = provider.strip().casefold().replace("-", "_")
    name = PROVIDER_ALIASES.get(name, name)
    return name if _PROVIDER_RE.fullmatch(name) else ""


def canonical_identifier_tag(provider: Any, value: Any) -> str:
    """Return a canonical typed identifier tag, or an empty string if invalid."""
    name = _provider_name(provider)
    if not name or isinstance(value, bool) or not isinstance(value, (str, int)):
        return ""
    text = str(value).strip()
    if name == "imdb":
        match = _IMDB_RE.fullmatch(text)
        if not match:
            return ""
        text = "tt" + match.group(1)
    elif name == "kinopoisk":
        match = _KP_RE.fullmatch(text)
        if not match or int(match.group(1)) <= 0:
            return ""
        text = str(int(match.group(1)))
    elif text.isdigit():
        if int(text) <= 0:
            return ""
        text = str(int(text))
    if not _VALUE_RE.fullmatch(text):
        return ""
    tag = f"id:{name}:{text}"
    return tag if len(tag.encode("utf-8")) <= MAX_TAG_BYTES else ""


def parse_identifier_tag(tag: Any) -> Optional[Tuple[str, str]]:
    """Parse only the canonical id:<provider>:<value> representation."""
    if not isinstance(tag, str) or not tag.startswith("id:"):
        return None
    parts = tag.split(":", 2)
    if len(parts) != 3:
        return None
    canonical = canonical_identifier_tag(parts[1], parts[2])
    if not canonical:
        return None
    _, provider, value = canonical.split(":", 2)
    return provider, value


def canonical_category_tag(value: Any) -> str:
    """Convert a source category label to its canonical category:<label> tag."""
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if text.startswith(_CATEGORY_PREFIX):
        text = text[len(_CATEGORY_PREFIX):].strip()
    if not text or any(ord(char) < 0x20 or ord(char) == 0x7f for char in text):
        return ""
    tag = _CATEGORY_PREFIX + text
    return tag if len(tag.encode("utf-8")) <= MAX_TAG_BYTES else ""


def parse_category_tag(tag: Any) -> Optional[str]:
    """Return a category label only for a valid explicit category:<label> tag."""
    if not isinstance(tag, str) or not tag.startswith(_CATEGORY_PREFIX):
        return None
    label = tag[len(_CATEGORY_PREFIX):]
    if not label or label != label.strip() or any(
        ord(char) < 0x20 or ord(char) == 0x7f for char in label
    ):
        return None
    if len(tag.encode("utf-8")) > MAX_TAG_BYTES:
        return None
    return label


def identifier_tags_from_mapping(values: Any) -> List[str]:
    """Build identifier tags from a provider/value map or provider/value objects."""
    candidates: List[Tuple[Any, Any]] = []
    if isinstance(values, dict):
        candidates.extend(values.items())
    elif isinstance(values, list):
        for item in values:
            if isinstance(item, dict):
                candidates.append((item.get("provider"), item.get("value", item.get("id"))))
    out = set()
    for provider, value in candidates:
        tag = canonical_identifier_tag(provider, value)
        if tag:
            out.add(tag)
    return sorted(out, key=str.casefold)


def identifier_tags_from_fields(raw: Any) -> List[str]:
    """Read known source columns and an optional generic identifiers map."""
    if not isinstance(raw, dict):
        return []
    out = set(identifier_tags_from_mapping(raw.get("identifiers")))
    for key, value in raw.items():
        provider = IDENTIFIER_FIELDS.get(str(key).replace("-", "_").upper())
        if provider and value not in (None, ""):
            tag = canonical_identifier_tag(provider, value)
            if tag:
                out.add(tag)
    return sorted(out, key=str.casefold)


def normalize_tags(tags: Any, identifiers: Any = None, raw_fields: Any = None,
                   maximum: int = MAX_RECORD_TAGS) -> List[str]:
    """Normalize strict category/identifier tags and enforce core limits."""
    if tags is None:
        tags = []
    if not isinstance(tags, list):
        raise ValueError("tags must be an array")
    identifier_values = set(identifier_tags_from_mapping(identifiers))
    identifier_values.update(identifier_tags_from_fields(raw_fields))
    categories: Dict[str, str] = {}
    for value in tags:
        if not isinstance(value, str):
            raise ValueError("tag must be a string")
        if not value:
            continue
        if value != value.strip():
            raise ValueError("tag must not have leading or trailing whitespace")
        text = value
        parsed = parse_identifier_tag(text)
        if parsed:
            canonical = canonical_identifier_tag(*parsed)
            if canonical:
                identifier_values.add(canonical)
            continue
        category = parse_category_tag(text)
        if category is not None:
            categories.setdefault(category.casefold(), _CATEGORY_PREFIX + category)
            continue
        raise ValueError(f"tag must use category:<label> or id:<provider>:<value>: {text!r}")

    if len(identifier_values) + len(categories) > maximum:
        raise ValueError(f"a record may contain at most {maximum} tags including identifiers")
    return (sorted(categories.values(), key=str.casefold) +
            sorted(identifier_values, key=str.casefold))


def without_identifier_tags(tags: Sequence[str]) -> List[str]:
    """Return category:<label> tags; untyped and legacy forms are not categories."""
    return [tag for tag in tags if parse_category_tag(tag) is not None]


@lru_cache(maxsize=64)
def _compiled_identifier_pattern(pattern: str) -> re.Pattern:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid provider ID regex: {exc}") from exc


def identifier_tags_from_text(text: Any, patterns: Any) -> List[str]:
    """Extract typed provider IDs using raw regular expressions from the profile.

    Each regex should provide one capturing group containing the provider value.
    A regex without captures uses the whole match. Multiple distinct IDs per
    provider are retained and normalized through the shared tag contract.
    """
    if not isinstance(text, str) or not text or not isinstance(patterns, dict):
        return []
    found = set()
    for provider, pattern in patterns.items():
        name = _provider_name(provider)
        if not name or not isinstance(pattern, str) or not pattern or len(pattern) > 1024:
            raise ValueError("description_identifier_regexes must map provider names to regex strings up to 1024 chars")
        compiled = _compiled_identifier_pattern(pattern)
        for match in compiled.finditer(text):
            value = match.group(1) if compiled.groups else match.group(0)
            tag = canonical_identifier_tag(name, value)
            if tag:
                found.add(tag)
    return sorted(found, key=str.casefold)
