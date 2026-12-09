#!/usr/bin/env python3
"""Contract tests for typed provider identifiers in MediaMesh tags."""
import unittest
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from identifier_tags import (
    canonical_identifier_tag, canonical_category_tag, identifier_tags_from_fields,
    identifier_tags_from_mapping, normalize_tags, parse_category_tag, parse_identifier_tag,
    identifier_tags_from_text, without_identifier_tags,
)


class IdentifierTagTests(unittest.TestCase):
    def test_canonical_movie_identifiers(self):
        self.assertEqual(canonical_identifier_tag("IMDb", "0133093"), "id:imdb:tt0133093")
        self.assertEqual(canonical_identifier_tag("imdb", "tt0133093"), "id:imdb:tt0133093")
        self.assertEqual(canonical_identifier_tag("imdb", "tt12"), "id:imdb:tt12")
        self.assertEqual(canonical_identifier_tag("kp", "000301"), "id:kinopoisk:301")

    def test_provider_namespace_is_generic(self):
        self.assertEqual(canonical_identifier_tag("TMDb", "movie-42"), "id:tmdb:movie-42")
        self.assertEqual(canonical_identifier_tag("tvdb", 123), "id:tvdb:123")
        self.assertEqual(canonical_identifier_tag("custom_provider", "A.42"), "id:custom_provider:A.42")
        self.assertEqual(canonical_identifier_tag("custom_provider", r"bad\\value"), "")

    def test_invalid_values_are_rejected(self):
        for provider, value in [
            ("", "123"), ("bad provider", "123"), ("imdb", "tt"),
            ("kinopoisk", "0"), ("tmdb", "has spaces"), ("tmdb", "x:y"),
            ("tmdb", True), ("tmdb", "x" * 97),
        ]:
            with self.subTest(provider=provider, value=value):
                self.assertEqual(canonical_identifier_tag(provider, value), "")

    def test_categories_have_an_explicit_namespace(self):
        self.assertEqual(canonical_category_tag("Drama"), "category:Drama")
        self.assertEqual(canonical_category_tag("category:Sci-Fi"), "category:Sci-Fi")
        self.assertEqual(parse_category_tag("category:Drama"), "Drama")
        self.assertIsNone(parse_category_tag("Drama"))
        self.assertIsNone(parse_category_tag("category:"))
        self.assertEqual(normalize_tags(["category:Movie", "id:imdb:tt0133093"]),
                         ["category:Movie", "id:imdb:tt0133093"])

    def test_legacy_and_untyped_tags_are_rejected(self):
        for value in ("Movie", "imdb:tt0133093", "kp:301", "kinopoisk:301",
                      " category:Movie", "category:Movie "):
            self.assertIsNone(parse_identifier_tag(value))
            with self.subTest(value=value), self.assertRaises(ValueError):
                normalize_tags([value])

    def test_source_field_and_template_identifier_maps(self):
        self.assertEqual(
            identifier_tags_from_fields({"IMDBID": "tt0133093", "KPID": "301", "TMDB_ID": "42"}),
            ["id:imdb:tt0133093", "id:kinopoisk:301", "id:tmdb:42"],
        )
        self.assertEqual(
            identifier_tags_from_mapping([
                {"provider": "imdb", "value": "tt7654321"},
                {"provider": "myanimelist", "id": 77},
            ]),
            ["id:imdb:tt7654321", "id:mal:77"],
        )

    def test_identifiers_are_kept_and_categories_remain_first(self):
        tags = normalize_tags(
            ["category:Drama", "category:Sci-Fi", "id:imdb:tt0133093"],
            identifiers={"kinopoisk": 301, "tmdb": "42"},
        )
        self.assertEqual(tags, [
            "category:Drama", "category:Sci-Fi", "id:imdb:tt0133093",
            "id:kinopoisk:301", "id:tmdb:42",
        ])
        self.assertEqual(without_identifier_tags(tags), ["category:Drama", "category:Sci-Fi"])

    def test_description_regex_extracts_html_links_and_plain_tokens(self):
        description = (
            '<p>IMDb: <a href="https://www.imdb.com/title/tt0133093/">The movie</a></p>'
            '<p>Ссылка: https://www.kinopoisk.ru/film/301/</p>'
            '<p>Еще один ID: tt7654321 and KP: 77</p>'
        )
        tags = identifier_tags_from_text(description, {
            "imdb": r"(?i)(?:(?:https?://)?(?:www\.)?imdb\.com/title/)?(tt[0-9]+)",
            "kinopoisk": r"(?i)(?:(?:https?://)?(?:www\.)?kinopoisk\.(?:ru|com)/(?:film|series)/|(?:kinopoisk|кинопоиск|kp)\s*[:#]?\s*)([0-9]{1,12})",
        })
        self.assertIn("id:imdb:tt0133093", tags)
        self.assertIn("id:imdb:tt7654321", tags)
        self.assertIn("id:kinopoisk:301", tags)
        self.assertIn("id:kinopoisk:77", tags)
        with self.assertRaisesRegex(ValueError, "invalid provider ID regex"):
            identifier_tags_from_text("tt0133093", {"imdb": "("})

    def test_core_tag_limit_is_enforced_after_enrichment(self):
        with self.assertRaisesRegex(ValueError, "at most 64"):
            normalize_tags(["category:tag-" + str(i) for i in range(63)],
                          identifiers={"imdb": "tt0133093", "kinopoisk": 301})


if __name__ == "__main__":
    unittest.main()
