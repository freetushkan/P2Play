#!/usr/bin/env python3
"""Independent source inventory for P2Play's catalog grabber.

This module deliberately stores per-source observations and category inventories
without merging or exporting a publisher catalog.
"""
from __future__ import annotations

import html
import json
from contextlib import contextmanager
from pathlib import Path
import re
import sqlite3
import time
import uuid
import zlib
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import grabber_lib as g
import grabber_progress as gp
from identifier_tags import (canonical_identifier_tag, identifier_tags_from_fields,
                              normalize_tags, parse_identifier_tag, parse_category_tag)


SNAPSHOT_SOURCE_TYPES = {"csv", "torrents-csv-data", "rutor", "rutracker", "template"}
FEED_SOURCE_TYPES = {"rss", "torznab", "jackett-torznab"}


def _field_summary(source: Dict[str, Any], source_type: str) -> List[Dict[str, str]]:
    # Describe extraction rules, not observed columns (cached rows may use older rules).
    if source_type in {"csv", "torrents-csv-data"}:
        rows = [
            ("infohash, name, size_bytes, files", "ih, title, size, files", "record"),
            (str(source.get("date_field", "created_unix")), "date", "record"),
            ("published, scraped_date, seeders, leechers, completed, IMDBID, KPID, TMDBID, TVDBID, TVMazeID, MALID, AniListID",
             "same names (valid integers/IDs only)", "local provenance / typed ID tags"),
        ]
    elif source_type == "rutor":
        rows = [
            ("Hash / Magnet xt", "ih", "record"),
            ("Title, CreateDate, Size", "title, date, size", "record"),
            ("Categories, Magnet tr", "tags, trackers", "record"),
            ("Name, Names, Year, Link, IMDBID, KPID, TMDBID, TVDBID, TVMazeID, MALID, AniListID, VideoQuality, AudioQuality, Seed, Peer",
             "same names (non-empty; 8 KiB combined limit; known provider IDs become tags)", "local provenance / typed ID tags"),
        ]
    elif source_type == "rutracker":
        rows = [
            ("torrent@hash, title, topic@size", "ih, title, size", "record"),
            ("topic@unixts / topic@registred_at", "date", "record"),
            ("file elements, forum, torrent@tracker_id", "files (count), tags, trackers", "record"),
            ("topic@id, forum@id, forum, topic@registred_at, topic@unixts, torrent@tracker_id",
             "topic_id, forum_id, forum, registred_at, unixts, tracker_id", "local provenance"),
        ]
        extras = source.get("extra_fields", {})
        for option, field, output in (("description", "content", "content_text"),
                                      ("history", "old", "old"),
                                      ("duplicate_hints", "dup", "dup_hints")):
            enabled = extras.get(option, True)
            rows.append((field, output if enabled else "—", "local provenance" if enabled
                         else f"dropped (extra_fields.{option}=false)"))
    elif source_type in FEED_SOURCE_TYPES:
        rows = [
            ("Torznab attrs: imdbid, kpid, tmdbid, tvdbid, tvmazeid",
             "id:imdb, id:kinopoisk, id:tmdb, id:tvdb, id:tvmaze", "typed ID tags"),
        ]
    elif source_type == "template":
        rows = [
            ("template fields.identifiers (provider/value map)", "id:<provider>:<value>", "typed ID tags"),
        ]
    else:
        return []
    rows.append(("Other unlisted fields", "—", "not extracted"))
    return [{"input": field, "output": output, "destination": destination}
            for field, output, destination in rows]


def _field_summary_html(rows: List[Dict[str, str]], esc) -> str:
    if not rows:
        return ""
    return (
        "<details><summary>Field mapping and extra fields</summary>"
        "<p class='muted'>Current profile rules for live records, not a scan of input keys. "
        "Local provenance is never published. Cached rows may reflect older rules.</p>"
        "<div class='table-wrap'><table><thead><tr><th>Source field(s)</th>"
        "<th>Output field(s)</th><th>Destination</th></tr></thead><tbody>"
        + "".join("<tr>" + "".join(f"<td>{esc(row[key])}</td>"
                                   for key in ("input", "output", "destination")) + "</tr>"
                  for row in rows)
        + "</tbody></table></div></details>"
    )


def _safe_name(value: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", value).strip("_") or "source"


def _scope(source_type: str) -> str:
    if source_type in FEED_SOURCE_TYPES:
        return "bounded-feed-window"
    return "configured-snapshot"


def _category_model(source_type: str, source: Optional[Dict[str, Any]] = None) -> str:
    if source_type in {"csv", "torrents-csv-data"} and source and source.get("inventory_categories"):
        return "Heuristic title-pattern groups configured under inventory_categories; not native CSV taxonomy."
    return {
        "csv": "The torrents-csv-data CSV schema has no explicit category column.",
        "torrents-csv-data": "The torrents-csv-data CSV schema has no explicit category column.",
        "rutor": "Original Rutor Categories values.",
        "rutracker": "RuTracker forum IDs and names.",
        "torznab": "Torznab capabilities plus categories attached to returned items.",
        "jackett-torznab": "Torznab capabilities plus categories attached to returned items.",
        "rss": "Category labels present in RSS items; the feed may omit categories.",
        "template": "Categories selected by the configured source template.",
    }.get(source_type, "No category extractor is defined for this source type.")


def _resolve_sources(profile_path: Path, config: Dict[str, Any]) -> List[Dict[str, Any]]:
    resolved = []
    for item in config.get("sources", []):
        source = dict(item)
        for key in ("repo", "path"):
            if source.get(key):
                path = Path(str(source[key])).expanduser()
                if not path.is_absolute():
                    path = profile_path.expanduser().resolve().parent / path
                source[key] = str(path.resolve())
        resolved.append(source)
    return resolved


def _persist_source(
    db: sqlite3.Connection,
    run_id: str,
    source_id: str,
    snapshot: bool,
    replace_snapshot: bool,
    checkpoint: Optional[Dict[str, Any]],
    checkpoint_deferred: bool,
) -> None:
    """Commit this source independently; no other source's rows are touched."""
    with db:
        if snapshot and replace_snapshot:
            db.execute("DELETE FROM observations WHERE source_id=?", (source_id,))
            db.execute("DELETE FROM inventory_categories WHERE source_id=?", (source_id,))

        db.execute(
            """
            INSERT OR REPLACE INTO observations
              (source_id,ih,priority,record_json,categories_json,source_ref,revision,provenance_json)
            SELECT source_id,ih,priority,record_json,categories_json,source_ref,revision,provenance_json
            FROM run_observations
            WHERE run_id=? AND source_id=?
            """,
            (run_id, source_id),
        )
        db.execute(
            """
            INSERT OR IGNORE INTO inventory_categories(source_id,category_key,label)
            SELECT source_id,category_key,label
            FROM run_categories
            WHERE run_id=? AND source_id=?
            """,
            (run_id, source_id),
        )

        if checkpoint is not None and not checkpoint_deferred:
            db.execute(
                "INSERT OR REPLACE INTO source_checkpoints VALUES(?,?,?)",
                (source_id, g._json(checkpoint), int(time.time())),
            )

        db.execute("DELETE FROM run_observations WHERE run_id=? AND source_id=?", (run_id, source_id))
        db.execute("DELETE FROM run_conflicts WHERE run_id=? AND source_id=?", (run_id, source_id))
        db.execute("DELETE FROM run_categories WHERE run_id=? AND source_id=?", (run_id, source_id))


def _empty_category(name: str) -> Dict[str, Any]:
    return {
        "name": name,
        "category_ids": [],
        "records": 0,
        "deleted_topics": 0,
        "records_with_size": 0,
        "records_without_size": 0,
        "torrent_size_bytes": 0,
    }


class _CatalogSize:
    """Bounded 8 MiB NDJSON segments; zlib estimate, not publisher codec identity."""
    def __init__(self):
        self.raw = 0
        self.compressed = 0
        self.segment_bytes = 0
        self.encoder = None

    def add(self, record):
        data = (g._json(record) + "\n").encode("utf-8")
        if self.segment_bytes and self.segment_bytes + len(data) > 8 * 1024 * 1024:
            self.flush()
        if self.encoder is None:
            self.encoder = zlib.compressobj(level=6)
        self.compressed += len(self.encoder.compress(data))
        self.segment_bytes += len(data)
        self.raw += len(data)

    def flush(self):
        if self.encoder is not None:
            self.compressed += len(self.encoder.flush())
            self.encoder = None
            self.segment_bytes = 0

    def result(self):
        self.flush()
        return {"catalog_ndjson_bytes": self.raw,
                "catalog_zlib_estimate_bytes": self.compressed}


class _ExtraSizes:
    """Compare the same catalog rows with and without stored local provenance."""
    def __init__(self):
        self.base = _CatalogSize()
        self.enriched = _CatalogSize()
        self.keys = {}

    def add(self, record, provenance):
        self.base.add(record)
        self.enriched.add({**record, "provenance": provenance} if provenance else record)
        for key in provenance:
            self.keys[key] = self.keys.get(key, 0) + 1

    def result(self):
        return {**self.base.result(), "extra_field_counts": self.keys,
                "with_local_provenance": self.enriched.result()}


def _plan_entry(entries, shard):
    if shard not in entries:
        entries[shard] = ({**_empty_category(shard), "categories": set()}, _ExtraSizes())
    return entries[shard]


def _add_shard(entries, mapping, names, record, provenance):
    # Assign each hash once. For multiple labels prefer the first mapped label.
    category = next((name for name in names if name in mapping), None)
    entry, sizes = _plan_entry(entries, mapping.get(category, "other"))
    entry["categories"].add(category or "Other")
    if "del" in record:
        entry["deleted_topics"] += 1
    else:
        entry["records"] += 1
        sizes.add(record, provenance)
        value = record.get("size")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            entry["records_with_size"] += 1
            entry["torrent_size_bytes"] += value
        else:
            entry["records_without_size"] += 1


def _shard_summary(entries):
    return [{**entry, "categories": sorted(entry["categories"]), **sizes.result()}
            for _, (entry, sizes) in sorted(entries.items())]


def _zero_seed(value: Any) -> bool:
    return ((type(value) in (int, float) and value == 0)
            or (isinstance(value, str) and re.fullmatch(r"0+", value.strip()) is not None))


def _prepare_rutor_identifier_index(state: g.State, include_ids: bool, skip_zero_seeds: bool = False) -> None:
    """Build a bounded temporary infohash -> provider ID index in SQLite."""
    state.db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS inventory_rutor_ids ("
        "ih TEXT NOT NULL, provider TEXT NOT NULL, value TEXT NOT NULL, "
        "PRIMARY KEY(ih, provider, value)) WITHOUT ROWID"
    )
    state.db.execute("DELETE FROM inventory_rutor_ids")
    if not include_ids:
        return
    cursor = state.db.execute(
        "SELECT ih,record_json,provenance_json FROM observations "
        "WHERE source_id='rutor' ORDER BY ih"
    )
    for row in cursor:
        record = json.loads(row["record_json"])
        if "del" in record:
            continue
        provenance = json.loads(row["provenance_json"] or "{}")
        if skip_zero_seeds and _zero_seed(provenance.get("Seed")):
            continue
        values = set()
        tags = record.get("tags", [])
        if isinstance(tags, list):
            for tag in tags:
                parsed = parse_identifier_tag(tag)
                if parsed:
                    values.add(parsed)
        for tag in identifier_tags_from_fields(provenance):
            parsed = parse_identifier_tag(tag)
            if parsed:
                values.add(parsed)
        if values:
            state.db.executemany(
                "INSERT OR IGNORE INTO inventory_rutor_ids(ih,provider,value) VALUES(?,?,?)",
                ((row["ih"], provider, value) for provider, value in values),
            )


def _source_tag_summary(
    state: g.State,
    source: Dict[str, Any],
    publisher: Dict[str, Any],
    options: Optional[Dict[str, Any]] = None,
    total=None,
) -> Dict[str, Any]:
    """Summarize publishable categories and provider-ID counts without exposing ID values."""
    options = options or {}
    source_id = str(source["id"])
    source_type = str(source.get("type") or source_id)
    export_fields = options.get("export_fields")
    include_tags = options.get("include_tags", True) and (export_fields is None or "tags" in export_fields)
    include_ids = include_tags and options.get("include_unique_ids", True) is not False
    empty_ids = {"records": 0, "distinct": 0, "by_provider": {}}
    if not include_tags:
        return {"tags": [], "identifier_counts": empty_ids}

    skip_zero = bool(options.get("skip_zero_seeds", False))
    seed_field = ("Seed" if source_type == "rutor" else
                  "seeders" if source_type in {"csv", "torrents-csv-data"} else None)
    tag_counts: Dict[str, int] = {}
    provider_record_counts: Dict[str, int] = {}
    records_with_ids = 0

    state.db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS inventory_identifier_values ("
        "source_id TEXT NOT NULL, provider TEXT NOT NULL, value TEXT NOT NULL, "
        "PRIMARY KEY(source_id, provider, value)) WITHOUT ROWID"
    )
    state.db.execute("DELETE FROM inventory_identifier_values WHERE source_id=?", (source_id,))

    cursor = state.db.execute(
        "SELECT ih,record_json,categories_json,provenance_json "
        "FROM observations WHERE source_id=? ORDER BY ih",
        (source_id,),
    )
    for row in gp.track(cursor, total):
        record = json.loads(row["record_json"])
        if "del" in record:
            continue
        provenance = json.loads(row["provenance_json"] or "{}")
        if skip_zero and seed_field and _zero_seed(provenance.get(seed_field)):
            continue

        record_tags = record.get("tags", [])
        record_tags = record_tags if isinstance(record_tags, list) else []
        ordinary = [
            label for tag in record_tags
            if (label := parse_category_tag(tag)) is not None
        ]

        # CSV prepare substitutes publication categories for source-specific labels.
        categories = json.loads(row["categories_json"] or "[]")
        if source_type in {"csv", "torrents-csv-data"} and categories:
            ordinary = [label for tag in g._tags_for(categories, publisher)
                        if (label := parse_category_tag(tag)) is not None]
        for tag in sorted({str(value).strip() for value in ordinary
                           if isinstance(value, str) and str(value).strip()},
                          key=str.casefold):
            tag_counts[tag] = tag_counts.get(tag, 0) + 1

        if include_ids:
            identifiers = set()
            for tag in record_tags:
                parsed = parse_identifier_tag(tag)
                if parsed:
                    identifiers.add(parsed)
            for tag in identifier_tags_from_fields(provenance):
                parsed = parse_identifier_tag(tag)
                if parsed:
                    identifiers.add(parsed)

            # Match prepare: copy Rutor IDs to other publication sources by infohash.
            if source_id != "rutor":
                for id_row in state.db.execute(
                    "SELECT provider,value FROM inventory_rutor_ids WHERE ih=?",
                    (row["ih"],),
                ):
                    identifiers.add((id_row["provider"], id_row["value"]))

            if identifiers:
                records_with_ids += 1
                providers = set()
                state.db.executemany(
                    "INSERT OR IGNORE INTO inventory_identifier_values(source_id,provider,value) "
                    "VALUES(?,?,?)",
                    ((source_id, provider, value) for provider, value in identifiers),
                )
                providers.update(provider for provider, _value in identifiers)
                for provider in providers:
                    provider_record_counts[provider] = provider_record_counts.get(provider, 0) + 1

    by_provider = {}
    if include_ids:
        for id_row in state.db.execute(
            "SELECT provider,COUNT(*) AS distinct_ids FROM inventory_identifier_values "
            "WHERE source_id=? GROUP BY provider ORDER BY provider",
            (source_id,),
        ):
            provider = id_row["provider"]
            by_provider[provider] = {
                "distinct": int(id_row["distinct_ids"]),
                "records": int(provider_record_counts.get(provider, 0)),
            }
    identifier_counts = {
        "records": records_with_ids,
        "distinct": sum(item["distinct"] for item in by_provider.values()),
        "by_provider": by_provider,
    }
    tags = [{"tag": tag, "records": tag_counts[tag]}
            for tag in sorted(tag_counts, key=str.casefold)]
    return {"tags": tags, "identifier_counts": identifier_counts}


def _publish_projection(
    state: g.State,
    record: Dict[str, Any],
    categories: Sequence[str],
    provenance: Dict[str, Any],
    source: Dict[str, Any],
    publisher: Dict[str, Any],
    export_fields=None,
    include_ids: bool = True,
) -> Dict[str, Any]:
    """Mirror prepare's tags and field whitelist for published-size estimates."""
    source_id = str(source.get("id") or "")
    source_type = str(source.get("type") or source_id)
    row = dict(record)

    if export_fields is not None and "tags" not in export_fields:
        row.pop("tags", None)
    else:
        raw_tags = record.get("tags", [])
        raw_tags = raw_tags if isinstance(raw_tags, list) else []
        ordinary = [
            tag for tag in raw_tags
            if parse_category_tag(tag) is not None
        ]
        if source_type in {"csv", "torrents-csv-data"}:
            mapped = g._tags_for(categories, publisher) if categories else []
            if mapped:
                ordinary = mapped
            policy = publisher.get("shard_policy", {}) or {}
            category_map = policy.get("category_map", {}) or {}
            row["shard"] = next(
                (category_map[name] for name in categories if name in category_map),
                policy.get("default", "other"),
            )

        identifiers = set()
        if include_ids:
            for tag in raw_tags:
                parsed = parse_identifier_tag(tag)
                if parsed:
                    identifiers.add(parsed)
            for tag in identifier_tags_from_fields(provenance):
                parsed = parse_identifier_tag(tag)
                if parsed:
                    identifiers.add(parsed)
            if source_id != "rutor":
                for id_row in state.db.execute(
                    "SELECT provider,value FROM inventory_rutor_ids WHERE ih=?",
                    (record.get("ih", ""),),
                ):
                    identifiers.add((id_row["provider"], id_row["value"]))

        typed = [
            canonical_identifier_tag(provider, value)
            for provider, value in identifiers
        ]
        tags = normalize_tags(
            ordinary + [tag for tag in typed if tag],
            maximum=64,
        )
        if tags:
            row["tags"] = tags
        else:
            row.pop("tags", None)

    if export_fields is not None:
        row = {key: value for key, value in row.items() if key in export_fields}
    return row


def _source_metrics(state: g.State, source: Dict[str, Any], publisher: Dict[str, Any], total=None, export_fields=None, include_ids=True, skip_zero_seeds=False) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    source_id = str(source["id"])
    source_type = str(source.get("type") or source_id)
    metrics: Dict[str, Any] = {
        "unique_infohashes": 0,
        "active_records": 0,
        "deleted_topics": 0,
        "records_with_size": 0,
        "records_without_size": 0,
        "records_with_categories": 0,
        "records_without_categories": 0,
        "records_matching_multiple_categories": 0,
        "torrent_size_bytes": 0,
        "normalized_record_bytes": 0,
        "category_count": 0,
    }
    catalog_size = _CatalogSize()
    categories: Dict[str, Dict[str, Any]] = {}

    taxonomy = state.db.execute(
        "SELECT category_key,label FROM inventory_categories WHERE source_id=? ORDER BY label COLLATE NOCASE",
        (source_id,),
    )
    for row in taxonomy:
        key, label = str(row["category_key"]), str(row["label"])
        category_id = None
        name = label
        if "\t" in label:
            prefix, suffix = label.split("\t", 1)
            if prefix == key:
                category_id, name = prefix, suffix
        norm = name.casefold()
        entry = categories.setdefault(norm, _empty_category(name))
        if category_id and category_id not in entry["category_ids"]:
            entry["category_ids"].append(category_id)

    cursor = state.db.execute(
        "SELECT ih,record_json,categories_json,provenance_json FROM observations WHERE source_id=? ORDER BY ih",
        (source_id,),
    )
    for row in gp.track(cursor, total):
        record = json.loads(row["record_json"])
        record_categories = json.loads(row["categories_json"] or "[]")
        provenance = json.loads(row["provenance_json"] or "{}")
        seed_field = ("Seed" if source_type == "rutor" else
                      "seeders" if source_type in {"csv", "torrents-csv-data"} else None)
        if skip_zero_seeds and seed_field and _zero_seed(provenance.get(seed_field)):
            continue
        metrics["unique_infohashes"] += 1
        is_deleted = "del" in record
        if is_deleted:
            metrics["deleted_topics"] += 1
        else:
            metrics["active_records"] += 1
            projected = _publish_projection(
                state, record, record_categories, provenance, source, publisher,
                export_fields, include_ids,
            )
            catalog_size.add(projected)
            metrics["normalized_record_bytes"] += len(g._json(projected).encode("utf-8"))
            size = record.get("size")
            if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                metrics["records_with_size"] += 1
                metrics["torrent_size_bytes"] += size
            else:
                metrics["records_without_size"] += 1

        names = []
        seen = set()
        for value in record_categories if isinstance(record_categories, list) else []:
            if not isinstance(value, str) or not value.strip():
                continue
            name = value.strip()
            norm = name.casefold()
            if norm in seen:
                continue
            seen.add(norm)
            names.append((norm, name))
        if not is_deleted:
            if names:
                metrics["records_with_categories"] += 1
                if len(names) > 1:
                    metrics["records_matching_multiple_categories"] += 1
            else:
                metrics["records_without_categories"] += 1

        for norm, name in names:
            entry = categories.setdefault(norm, _empty_category(name))
            if is_deleted:
                entry["deleted_topics"] += 1
            else:
                entry["records"] += 1
                size = record.get("size")
                if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
                    entry["records_with_size"] += 1
                    entry["torrent_size_bytes"] += size
                else:
                    entry["records_without_size"] += 1

    ordered = sorted(categories.values(), key=lambda item: item["name"].casefold())
    for item in ordered:
        item["category_ids"].sort()
    metrics.update(catalog_size.result())
    metrics["category_count"] = len(ordered)
    return metrics, ordered


def _rutracker_group_summary(state: g.State, source: Dict[str, Any], publisher: Dict[str, Any], total=None, export_fields=None, include_ids=True, skip_zero_seeds=False) -> Dict[str, Any]:
    """Derive groups from stored forum IDs, never from potentially ambiguous labels."""
    configured = source.get("category_groups", {})
    groups = {name: {**_empty_category(name), "category_ids": [str(i) for i in ids]}
              for name, ids in configured.items()}
    by_id = {str(i): name for name, ids in configured.items() for i in ids}
    ungrouped = _empty_category("Other")
    sizes = {name: _ExtraSizes() for name in groups}
    other_size = _ExtraSizes()
    mapping = source.get("inventory_shard_map", {})
    shards = {shard: ({**_empty_category(shard), "categories": set()}, _ExtraSizes())
              for shard in set(mapping.values())}
    observed_ids = set()
    for row in gp.track(state.db.execute(
        "SELECT ih,record_json,provenance_json FROM observations WHERE source_id=? ORDER BY ih",
        (str(source["id"]),),
    ), total):
        record = json.loads(row["record_json"])
        provenance = json.loads(row["provenance_json"] or "{}")
        projected = _publish_projection(
            state, record, [], provenance, source, publisher, export_fields, include_ids,
        )
        group = by_id.get(str(provenance.get("forum_id", "")))
        entry = groups[group] if group is not None else ungrouped
        if group is None and provenance.get("forum_id"):
            observed_ids.add(str(provenance["forum_id"]))
        if mapping:
            _add_shard(shards, mapping, [group or "Other"], projected, provenance)
        if "del" in record:
            entry["deleted_topics"] += 1
            continue
        entry["records"] += 1
        (sizes[group] if group is not None else other_size).add(projected, provenance)
        size = record.get("size")
        if isinstance(size, int) and not isinstance(size, bool) and size >= 0:
            entry["records_with_size"] += 1
            entry["torrent_size_bytes"] += size
        else:
            entry["records_without_size"] += 1
    for name, entry in groups.items():
        entry.update(sizes[name].result())
        entry["forum_count"] = len(entry["category_ids"])
    ungrouped.update(other_size.result())
    ungrouped["forum_count"] = len(observed_ids)
    return {"groups": list(groups.values()), "ungrouped": ungrouped,
            "shards": _shard_summary(shards),
            "basis": "current profile category_groups applied to stored provenance forum_id"}


def _category_summary(state: g.State, source: Dict[str, Any], categories, publisher: Dict[str, Any], total=None, export_fields=None, include_ids=True, skip_zero_seeds=False) -> Dict[str, Any]:
    """Native/heuristic categories for all non-forum sources; labels may overlap."""
    entries = {c["name"]: {**_empty_category(c["name"]), "forum_count": None}
               for c in categories if c["name"] != "Other"}
    sizes = {name: _ExtraSizes() for name in entries}
    other = {**_empty_category("Other"), "forum_count": None}
    other_size = _ExtraSizes()
    mapping = source.get("inventory_shard_map", {})
    shards = {shard: ({**_empty_category(shard), "categories": set()}, _ExtraSizes())
              for shard in set(mapping.values())}
    for row in gp.track(state.db.execute(
        "SELECT ih,record_json,categories_json,provenance_json FROM observations WHERE source_id=? ORDER BY ih",
        (source["id"],),
    ), total):
        record = json.loads(row["record_json"])
        names = list(dict.fromkeys(json.loads(row["categories_json"] or "[]")))
        provenance = json.loads(row["provenance_json"] or "{}")
        source_type = str(source.get("type") or source.get("id") or "")
        seed_field = ("Seed" if source_type == "rutor" else
                      "seeders" if source_type in {"csv", "torrents-csv-data"} else None)
        if skip_zero_seeds and seed_field and _zero_seed(provenance.get(seed_field)):
            continue
        projected = _publish_projection(
            state, record, names, provenance, source, publisher, export_fields, include_ids,
        )
        if mapping:
            _add_shard(shards, mapping, names or ["Other"], projected, provenance)
        for name in names or [None]:
            if name is None or name == "Other":
                entry, size = other, other_size
            else:
                if name not in entries:
                    entries[name] = {**_empty_category(name), "forum_count": None}
                    sizes[name] = _ExtraSizes()
                entry, size = entries[name], sizes[name]
            if "del" in record:
                entry["deleted_topics"] += 1
                continue
            entry["records"] += 1
            size.add(projected, provenance)
            value = record.get("size")
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                entry["records_with_size"] += 1
                entry["torrent_size_bytes"] += value
            else:
                entry["records_without_size"] += 1
    for name, entry in entries.items():
        entry.update(sizes[name].result())
    other.update(other_size.result())
    return {"groups": list(entries.values()), "ungrouped": other,
            "shards": _shard_summary(shards),
            "basis": "stored native/heuristic categories; multiple labels may overlap"}


def _visible_source(source):
    return (source.get("status") != "disabled"
            and source.get("metrics", {}).get("unique_infohashes", 0) > 0)


@contextmanager
def _sqlite_progress(db: sqlite3.Connection, label: str, low: float, high: float):
    """Keep long SQLite work visible in the CLI heartbeat without touching stdout."""
    gp.stage(label, low, high)
    progress = gp.active()
    if progress is None:
        yield
        return
    operations = 0

    def heartbeat():
        nonlocal operations
        operations += 10000
        progress.update(operations, None, "SQLite VM instructions")
        return 0

    db.set_progress_handler(heartbeat, 10000)
    try:
        yield
    finally:
        db.set_progress_handler(None, 0)


def _ensure_publishable_hash_index(db: sqlite3.Connection) -> None:
    # The table's WITHOUT ROWID primary key is (source_id, ih). Pairwise
    # intersection and coverage queries probe by ih only, so they need this
    # reverse covering index to avoid a full scan for every outer row.
    db.execute(
        "CREATE INDEX IF NOT EXISTS inventory_publishable_hashes_by_hash "
        "ON inventory_publishable_hashes(ih, source_id)"
    )


def _ensure_publishable_hash_table(db: sqlite3.Connection) -> None:
    exists = db.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE type='table' AND name='inventory_publishable_hashes'"
    ).fetchone()
    if exists:
        _ensure_publishable_hash_index(db)
        return
    db.execute(
        "CREATE TEMP TABLE inventory_publishable_hashes ("
        "source_id TEXT NOT NULL, ih TEXT NOT NULL, PRIMARY KEY(source_id, ih)) WITHOUT ROWID"
    )
    for row in db.execute("SELECT source_id,ih,record_json FROM observations ORDER BY source_id,ih"):
        if "del" not in json.loads(row["record_json"]):
            db.execute(
                "INSERT OR IGNORE INTO inventory_publishable_hashes(source_id,ih) VALUES(?,?)",
                (row["source_id"], row["ih"]),
            )
    _ensure_publishable_hash_index(db)


def _build_publishable_hashes(state: g.State, skip_zero_seeds: bool = False) -> None:
    """Materialize live rows that survive prepare's seed filter, disk-backed."""
    state.db.execute(
        "CREATE TEMP TABLE IF NOT EXISTS inventory_publishable_hashes ("
        "source_id TEXT NOT NULL, ih TEXT NOT NULL, PRIMARY KEY(source_id, ih)) WITHOUT ROWID"
    )
    state.db.execute("DELETE FROM inventory_publishable_hashes")
    for row in state.db.execute(
        "SELECT source_id,ih,record_json,provenance_json FROM observations ORDER BY source_id,ih"
    ):
        record = json.loads(row["record_json"])
        if "del" in record:
            continue
        if skip_zero_seeds:
            seed_field = ("Seed" if row["source_id"] == "rutor" else
                          "seeders" if row["source_id"] in {"csv", "torrents-csv-data"} else None)
            if seed_field:
                provenance = json.loads(row["provenance_json"] or "{}")
                if _zero_seed(provenance.get(seed_field)):
                    continue
        state.db.execute(
            "INSERT OR IGNORE INTO inventory_publishable_hashes(source_id,ih) VALUES(?,?)",
            (row["source_id"], row["ih"]),
        )
    with _sqlite_progress(state.db, "indexing live hashes for cross-source lookup", 64, 65):
        _ensure_publishable_hash_index(state.db)


def _intersections(db: sqlite3.Connection) -> List[Dict[str, Any]]:
    _ensure_publishable_hash_table(db)
    with _sqlite_progress(db, "calculating pairwise source intersections", 96.25, 97):
        rows = db.execute(
            """
            SELECT a.source_id AS source_a, b.source_id AS source_b, COUNT(*) AS shared_infohashes
            FROM inventory_publishable_hashes a
            JOIN inventory_publishable_hashes b ON a.ih=b.ih AND a.source_id < b.source_id
            GROUP BY a.source_id,b.source_id
            ORDER BY a.source_id,b.source_id
            """
        ).fetchall()
    return [
        {"source_a": row["source_a"], "source_b": row["source_b"],
         "shared_infohashes": int(row["shared_infohashes"])}
        for row in rows
    ]


def _source_coverage(db: sqlite3.Connection, source_ids: Sequence[str]) -> List[Dict[str, Any]]:
    """Coverage by the UNION of other stored live inventories, not pairwise sums."""
    _ensure_publishable_hash_table(db)
    counts = {}
    with _sqlite_progress(db, "calculating per-source coverage", 97, 97.7):
        rows = db.execute(
            """SELECT a.source_id, COUNT(*) AS active,
                      SUM(CASE WHEN EXISTS (
                          SELECT 1 FROM inventory_publishable_hashes b
                          WHERE b.ih=a.ih AND b.source_id!=a.source_id
                      ) THEN 1 ELSE 0 END) AS covered
               FROM inventory_publishable_hashes a
               GROUP BY a.source_id ORDER BY a.source_id"""
        ).fetchall()
    for row in rows:
        counts[row["source_id"]] = (int(row["active"]), int(row["covered"]))
    result = []
    for source_id in sorted(set(source_ids) | set(counts)):
        active, covered = counts.get(source_id, (0, 0))
        result.append({
            "source_id": source_id,
            "active_infohashes": active,
            "covered_by_other_sources": covered,
            "coverage_percent": round(100 * covered / active, 4) if active else None,
            "exclusive_infohashes": active - covered,
        })
    return result


def _coverage_matrix(source_reports, intersections):
    ids = sorted(source_id for source_id, report in source_reports.items()
                 if _visible_source(report))
    pairs = {frozenset((r["source_a"], r["source_b"])): r["shared_infohashes"]
             for r in intersections}
    rows = []
    for source_id in ids:
        active = source_reports[source_id]["metrics"].get("active_records", 0)
        rows.append({"source_id": source_id, "active_infohashes": active,
                     "percent_by_source": {
                         other: (round(100 * (active if other == source_id else
                                  pairs.get(frozenset((source_id, other)), 0)) / active, 4)
                                 if active else None) for other in ids}})
    return {"sources": ids, "rows": rows,
            "basis": "row live hashes found in column source / row live hashes * 100"}


def _write_reports(
    state: g.State,
    report_path: Path,
    categories_dir: Path,
    run_id: str,
    source_configs: Sequence[Dict[str, Any]],
    source_results: Dict[str, Dict[str, Any]],
    selected_ids: Sequence[str],
    publisher: Optional[Dict[str, Any]] = None,
    tag_options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    source_reports: Dict[str, Any] = {}
    category_files: Dict[str, str] = {}
    export_fields = (tag_options or {}).get("export_fields")
    include_tags = (tag_options or {}).get("include_tags", True) and (export_fields is None or "tags" in export_fields)
    include_ids = include_tags and (tag_options or {}).get("include_unique_ids", True) is not False
    rutor_config = next((item for item in source_configs if str(item.get("id")) == "rutor"), None)
    rutor_status = (source_results.get("rutor") or {}).get("status")
    rutor_available = (
        rutor_config is not None
        and rutor_config.get("enabled", True) is True
        and rutor_status not in {"failed", "skipped", "unsupported", "disabled"}
    )
    skip_zero_seeds = bool((tag_options or {}).get("skip_zero_seeds", False))
    _prepare_rutor_identifier_index(state, include_ids and rutor_available, skip_zero_seeds)
    _build_publishable_hashes(state, skip_zero_seeds)

    for index, source in enumerate(source_configs):
        source_id = str(source["id"])
        source_type = str(source.get("type") or source_id)
        result = dict(source_results.get(source_id, {}))
        if not result:
            result = {
                "status": "not-selected" if selected_ids else "disabled",
                "reason": "source was not selected for this inventory pass",
            }
        gp.source(source_id, index, len(source_configs), 65, 94)
        gp.substage(f"{source_id}: counting stored observations", 0, .05)
        total = (state.db.execute("SELECT COUNT(*) FROM observations WHERE source_id=?",
                                  (source_id,)).fetchone()[0] if gp.active() else None)
        gp.substage(f"{source_id}: calculating inventory metrics and sizes", .05, .45)
        export_fields = (tag_options or {}).get("export_fields")
        include_projected_ids = include_ids and source_results.get(source_id, {}).get("status") not in {"failed", "skipped", "unsupported", "disabled"}
        metrics, categories = _source_metrics(
            state, source, publisher or {}, total, export_fields, include_projected_ids,
            bool((tag_options or {}).get("skip_zero_seeds", False)),
        )
        tag_result = _source_tag_summary(state, source, publisher or {}, tag_options, total)
        tag_summary = tag_result["tags"]
        identifier_counts = tag_result["identifier_counts"]
        tag_names = [item["tag"] for item in tag_summary]
        warnings = []
        if source_type in {"csv", "torrents-csv-data"} and source.get("filters"):
            warnings.append("CSV title filters are enabled; this inventory covers only matching rows.")
        if source_type in {"csv", "torrents-csv-data"} and source.get("inventory_categories"):
            warnings.append(
                "CSV groups are heuristic title matches, not source-native categories; "
                + ("first matching group wins." if source.get("inventory_category_mode") == "first"
                   else "a record can match multiple groups.")
            )
        if source_type in FEED_SOURCE_TYPES:
            warnings.append("This is a bounded feed/indexer window, not a complete historical snapshot.")
            if source.get("max_items"):
                warnings.append(f"Configured max_items={source['max_items']}.")
        if source_type == "rutracker" and not source.get("forum_include_ids"):
            warnings.append("Empty forum_include_ids means all RuTracker forums.")
        if source_type == "rutor":
            warnings.append("Native Rutor categories are reported as-is; Anime remains separate and is not merged into Movie/Series.")
        source_report = {
            "source_id": source_id,
            "type": source_type,
            "scope": _scope(source_type),
            "category_model": _category_model(source_type, source),
            "status": result.get("status", "not-selected"),
            "reason": result.get("reason"),
            "warnings": warnings,
            "fetched": int(result.get("fetched", 0) or 0),
            "parsed": int(result.get("parsed", 0) or 0),
            "accepted": int(result.get("accepted", 0) or 0),
            "filtered": int(result.get("filtered", 0) or 0),
            "rejected": int(result.get("rejected", 0) or 0),
            "duplicates": int(result.get("duplicates", 0) or 0),
            "conflicts": int(result.get("conflicts", 0) or 0),
            "filter_reasons": dict(result.get("filter_reasons", {}) or {}),
            "stale_cache_used": bool(result.get("stale_cache_used", False)),
            "checkpoint_before": result.get("checkpoint_before"),
            "checkpoint_after": (
                result.get("checkpoint")
                if result.get("status") in {"success", "unchanged"}
                and not result.get("checkpoint_deferred") else None
            ),
            "checkpoint_deferred": bool(result.get("checkpoint_deferred")),
            "snapshot_replaced": result.get("inventory_snapshot_replaced"),
            "quarantined": int(result.get("quarantined", 0) or 0),
            "quarantine_truncated": bool(result.get("quarantine_truncated", False)),
            "adapter_warnings": list(result.get("warnings", [])),
            "max_topics": result.get("topic_limit"),
            "metrics": metrics,
            "categories": categories,
            "tags": tag_summary,
            "tags_csv": ", ".join(tag_names),
            "tag_count": len(tag_names),
            "identifier_counts": identifier_counts,
        }
        field_summary = _field_summary(source, source_type)
        if field_summary:
            source_report["field_summary"] = field_summary
        gp.substage(f"{source_id}: calculating category sizes", .45, .9)
        if source_type != "rutracker":
            source_report["category_group_summary"] = _category_summary(
                state, source, categories, publisher or {}, total, export_fields, include_projected_ids,
                bool((tag_options or {}).get("skip_zero_seeds", False)),
            )
        if source_type == "rutracker":
            source_report["category_group_summary"] = _rutracker_group_summary(
                state, source, publisher or {}, total, export_fields, include_projected_ids,
            )
            gp.substage(f"{source_id}: exporting deleted topics and category report", .9, 1)
            categories_dir.mkdir(parents=True, exist_ok=True)
            deleted_path = categories_dir / f"{_safe_name(source_id)}-deleted.ndjson"
            temporary = deleted_path.with_suffix(".tmp")
            try:
                with temporary.open("w", encoding="utf-8") as stream:
                    for row in state.db.execute(
                        "SELECT ih,record_json,provenance_json FROM observations WHERE source_id=? ORDER BY ih",
                        (source_id,),
                    ):
                        if "del" in json.loads(row["record_json"]):
                            stream.write(g._json({"ih": row["ih"],
                                **json.loads(row["provenance_json"])}) + "\n")
                temporary.replace(deleted_path)
            finally:
                temporary.unlink(missing_ok=True)
            source_report["deleted_file"] = str(deleted_path)
        source_reports[source_id] = source_report
        categories_dir.mkdir(parents=True, exist_ok=True)
        category_path = categories_dir / f"{_safe_name(source_id)}.json"
        g._atomic_write(
            category_path,
            (g._json({
                "version": 1,
                "source_id": source_id,
                "type": source_type,
                "category_model": source_report["category_model"],
                "scope": source_report["scope"],
                "status": source_report["status"],
                "metrics": metrics,
                "categories": categories,
                "tags": tag_summary,
                "tags_csv": ", ".join(tag_names),
                "tag_count": len(tag_names),
                "identifier_counts": identifier_counts,
                **({"category_group_summary": source_report["category_group_summary"]}
                   if "category_group_summary" in source_report else {}),
            }) + "\n").encode("utf-8"),
        )
        category_files[source_id] = str(category_path)

    gp.stage("calculating cross-source totals", 94, 96)
    totals = state.db.execute(
        """
        SELECT COUNT(*) AS source_observations,
               COUNT(DISTINCT ih) AS unique_across_sources
        FROM observations
        """
    ).fetchone()
    live_unique = state.db.execute(
        """SELECT COUNT(DISTINCT ih) FROM observations
           WHERE substr(record_json,1,7)!='{"del":'"""
    ).fetchone()[0]
    result = {
        "version": 1,
        "run_id": run_id,
        "created_at": int(time.time()),
        "status": "complete",
        "database": str(state.path),
        "sources_selected": list(selected_ids),
        "totals": {
            "source_observations": int(totals["source_observations"]),
            "unique_infohashes_across_sources_including_deletions": int(totals["unique_across_sources"]),
            "unique_live_infohashes_across_sources": int(live_unique),
        },
        "sources": source_reports,
        "source_intersections": _intersections(state.db),
        "source_coverage": _source_coverage(state.db, list(source_reports)),
        "source_coverage_scope": "all stored live inventories, including cached/unselected/disabled sources",
        "category_files": category_files,
        "next_step": "review source reports and intersections; no merged catalog was created",
    }

    visible_ids = [key for key, value in source_reports.items() if _visible_source(value)]
    if visible_ids:
        placeholders = ",".join("?" for _ in visible_ids)
        row = state.db.execute(
            f"SELECT COUNT(*), COUNT(DISTINCT ih) FROM observations "
            f"WHERE source_id IN ({placeholders})", visible_ids).fetchone()
        live_row = state.db.execute(
            f"SELECT COUNT(DISTINCT ih) FROM inventory_publishable_hashes "
            f"WHERE source_id IN ({placeholders})", visible_ids).fetchone()
        result["visible_totals"] = {
            "source_observations": int(row[0]),
            "unique_infohashes_across_sources_including_deletions": int(row[1]),
            "unique_live_infohashes_across_sources": int(live_row[0]),
        }
    else:
        result["visible_totals"] = {key: 0 for key in result["totals"]}
    gp.stage("building directional coverage matrix", 97.7, 98)
    result["source_coverage_matrix"] = _coverage_matrix(source_reports, result["source_intersections"])
    result["catalog_size_basis"] = "live NDJSON projected through the selected publish field whitelist and provider IDs; zlib level 6, independent <=8 MiB segments; estimate, not final publisher/SQLite size"

    failing = any(
        item["status"] in {"failed", "unsupported", "skipped"}
        or item["rejected"] or item["conflicts"]
        for item in source_reports.values()
        if item["status"] not in {"disabled", "not-selected"}
    )
    selected_count = sum(item.get("status") not in {"disabled", "not-selected"}
                         for item in source_reports.values())
    if selected_count == 0:
        result["status"] = "no-op"
    elif failing:
        result["status"] = "degraded"

    gp.stage("writing JSON and HTML reports", 98, 99)
    html_path = report_path.with_suffix(".html")
    result["html_report"] = str(html_path)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    g._atomic_write(report_path, (g._json(result) + "\n").encode("utf-8"))
    g._atomic_write(html_path, _render_html(result).encode("utf-8"))
    return result


def _format_bytes(value: Any) -> str:
    try:
        number = max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return "—"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(number)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:,.1f} {unit}" if unit != "B" else f"{number:,} B"
        amount /= 1024
    return f"{number:,} B"


def _extra_html_row(entry, esc):
    enriched = entry.get("with_local_provenance", {})
    keys = ", ".join(f"{key}: {count:,}" for key, count in sorted(entry.get("extra_field_counts", {}).items()))
    return (f"<td>{_format_bytes(enriched.get('catalog_ndjson_bytes'))}</td>"
            f"<td>{_format_bytes(enriched.get('catalog_zlib_estimate_bytes'))}</td><td>{esc(keys or '—')}</td>")


def _group_html_row(entry: Dict[str, Any], esc, label: Optional[str] = None) -> str:
    details = ", ".join(entry["categories"]) or "—" if "categories" in entry else entry.get("forum_count")
    return (
        f"<tr><td>{esc(label if label is not None else entry.get('name'))}</td>"
        f"<td class='num'>{esc(details)}</td>"
        f"<td class='num'>{int(entry.get('records', 0)):,}</td>"
        f"<td class='num'>{int(entry.get('deleted_topics', 0)):,}</td>"
        f"<td class='num'>{int(entry.get('records_with_size', 0)):,}</td>"
        f"<td class='num'>{int(entry.get('records_without_size', 0)):,}</td>"
        f"<td class='num'>{_format_bytes(entry.get('torrent_size_bytes'))}</td>"
        f"<td class='num'>{_format_bytes(entry.get('catalog_ndjson_bytes'))}</td>"
        f"<td class='num'>{_format_bytes(entry.get('catalog_zlib_estimate_bytes'))}</td>"
        + _extra_html_row(entry, esc) + "</tr>"
    )


def _identifier_counts_label(summary: Dict[str, Any]) -> str:
    if not summary or not summary.get("distinct"):
        return "Provider IDs: none"
    labels = {"imdb": "IMDb", "kinopoisk": "Kinopoisk", "tmdb": "TMDb",
              "tvdb": "TVDB", "tvmaze": "TVmaze", "mal": "MyAnimeList",
              "anilist": "AniList"}
    values = []
    for provider, counts in sorted(summary.get("by_provider", {}).items()):
        label = labels.get(provider, provider.upper())
        values.append(f"{label}: {counts.get('distinct', 0):,} unique / {counts.get('records', 0):,} records")
    return (f"Provider IDs: {summary.get('distinct', 0):,} unique across "
            f"{summary.get('records', 0):,} records; " + ", ".join(values))


def _render_html(report: Dict[str, Any]) -> str:
    esc = lambda value: html.escape(str(value if value is not None else "—"), quote=True)
    created = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(int(report.get("created_at", 0))))
    sources = {key: value for key, value in report.get("sources", {}).items()
               if _visible_source(value) or value.get("status") == "failed"}
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        "<title>P2Play source inventory</title><style>",
        ":root{color-scheme:light dark;font:15px/1.5 system-ui,sans-serif}",
        "body{max-width:1500px;margin:0 auto;padding:24px;color:CanvasText;background:Canvas}",
        "h1{margin-bottom:4px}h2{margin-top:0}small,.muted{color:GrayText;font-weight:400}",
        "section{border:1px solid color-mix(in srgb,CanvasText 18%,transparent);border-radius:12px;padding:18px;margin:24px 0}",
        ".summary,.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}",
        ".summary div,.metrics div{background:color-mix(in srgb,CanvasText 6%,Canvas);border-radius:8px;padding:12px}",
        ".summary b,.metrics b{display:block;font-size:1.25rem;font-variant-numeric:tabular-nums}",
        ".summary span,.metrics span{color:GrayText;font-size:.85rem}",
        ".table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:.92rem}",
        "th,td{text-align:right;padding:9px 10px;border-bottom:1px solid color-mix(in srgb,CanvasText 14%,transparent);white-space:nowrap}",
        "th:first-child,td:first-child{text-align:left}",
        ".num{text-align:right;font-variant-numeric:tabular-nums}",
        ".status{display:inline-block;border-radius:20px;padding:2px 9px;background:color-mix(in srgb,CanvasText 12%,Canvas);font-size:.8rem}",
        ".status.success,.status.complete{background:#176b3a;color:white}.status.degraded,.status.failed{background:#97530b;color:white}",
        ".bar{width:140px;height:8px;background:color-mix(in srgb,CanvasText 12%,Canvas);border-radius:20px;overflow:hidden}",
        ".bar span{display:block;height:100%;background:#4285d4;border-radius:20px}",
        ".warnings{padding-left:22px;color:#c58b32}.foot{margin-top:32px;color:GrayText;font-size:.85rem}",
        "@media(max-width:650px){body{padding:12px}section{padding:12px}.summary,.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}}",
        "</style></head><body>",
        "<h1>P2Play source inventory</h1>",
        f"<p class='muted'>Generated {esc(created)} · run {esc(report.get('run_id'))} · status <span class='status {esc(report.get('status'))}'>{esc(report.get('status'))}</span></p>",
    ]

    totals = report.get("visible_totals", report.get("totals", {}))
    parts.append(
        "<div class='summary'>"
        f"<div><b>{int(totals.get('source_observations', 0)):,}</b><span>source observations</span></div>"
        f"<div><b>{int(totals.get('unique_live_infohashes_across_sources', 0)):,}</b><span>unique live hashes across sources</span></div>"
        f"<div><b>{int(totals.get('unique_infohashes_across_sources_including_deletions', 0)):,}</b><span>unique hashes incl. deletions</span></div>"
        f"<div><b>{len(sources):,}</b><span>visible sources in report</span></div>"
        "</div>"
    )

    overview_rows = []
    for source_id, source in sources.items():
        metrics = source.get("metrics", {})
        status = source.get("status", "unknown")
        overview_rows.append(
            "<tr>"
            f"<td>{esc(source_id)}</td><td><span class='status {esc(status)}'>{esc(status)}</span></td>"
            f"<td class='num'>{int(metrics.get('active_records', 0)):,}</td>"
            f"<td class='num'>{int(metrics.get('deleted_topics', 0)):,}</td>"
            f"<td class='num'>{int(metrics.get('category_count', 0)):,}</td>"
            f"<td class='num'>{_format_bytes(metrics.get('torrent_size_bytes'))}</td>"
            f"<td class='num'>{_format_bytes(metrics.get('normalized_record_bytes'))}</td>"
            "</tr>"
        )
    parts.append(
        "<section><h2>Source overview</h2><div class='table-wrap'><table><thead><tr>"
        "<th>Source</th><th>Status</th><th>Active</th><th>Deleted</th><th>Categories</th>"
        "<th>Payload sum</th><th>Normalized JSON</th></tr></thead><tbody>"
        + "".join(overview_rows)
        + "</tbody></table></div><p class='muted'>Category totals can overlap when one item belongs to multiple categories. Source taxonomies are not merged.</p></section>"
    )

    for source_id, source in sources.items():
        metrics = source.get("metrics", {})
        categories = source.get("categories", [])
        category_rows = []
        for category in categories:
            count = int(category.get("records", 0))
            ids = ", ".join(category.get("category_ids", []) or [])
            category_rows.append(
                "<tr>"
                f"<td>{esc(category.get('name'))}</td><td>{esc(ids or '—')}</td>"
                f"<td class='num'>{count:,}</td>"
                f"<td class='num'>{int(category.get('deleted_topics', 0)):,}</td>"
                f"<td class='num'>{int(category.get('records_with_size', 0)):,}</td>"
                f"<td class='num'>{int(category.get('records_without_size', 0)):,}</td>"
                f"<td class='num'>{_format_bytes(category.get('torrent_size_bytes'))}</td>"
                "</tr>"
            )
        if not category_rows:
            category_rows.append("<tr><td colspan='7' class='muted'>No category observations in this source.</td></tr>")

        warnings = list(source.get("warnings", [])) + list(source.get("adapter_warnings", []))
        if source.get("reason"):
            warnings.append(str(source["reason"]))
        if source.get("stale_cache_used"):
            warnings.append("Showing last successful source inventory; latest refresh failed or was skipped.")
        if source.get("filter_reasons"):
            warnings.append("Title filter counters: " + ", ".join(
                f"{key}={value}" for key, value in sorted(source["filter_reasons"].items())
            ))
        warning_html = (
            "<ul class='warnings'>" + "".join(f"<li>{esc(item)}</li>" for item in warnings) + "</ul>"
            if warnings else ""
        )
        group_html = ""
        summary = source.get("category_group_summary")
        if summary is not None:
            group_rows = []
            for entry in summary.get("groups", []):
                group_rows.append(_group_html_row(entry, esc))
            ungrouped = summary.get("ungrouped", {})
            group_rows.append(_group_html_row(ungrouped, esc, "Other"))
            group_html = (
                "<h3>Category summary</h3><div class='table-wrap'><table><thead><tr>"
                "<th>Category</th><th>Included forums</th><th>Active</th><th>Deleted</th>"
                "<th>With size</th><th>Without size</th><th>Payload size sum</th>"
                "<th>Without extras: NDJSON</th><th>Without extras: zlib</th>"
                "<th>With extras: NDJSON</th><th>With extras: zlib</th><th>Observed extra fields (rows)</th>"
                "</tr></thead><tbody>" + "".join(group_rows) + "</tbody></table></div>"
                "<p class='muted'>Categories from current forum rules (RuTracker) or stored labels. "
                "Other is last. Included forums applies only to forum sources; — means not applicable. "
                "Multiple native/heuristic labels may overlap; source totals deduplicate hashes. "
                "Deleted entries contribute no catalog or payload bytes. Cached data retains its scan scope.</p>"
            )
        if summary and summary.get("shards"):
            shard_rows = "".join(_group_html_row(entry, esc) for entry in summary["shards"])
            group_html += (
                "<h3>Planned shards (inventory only)</h3><div class='table-wrap'><table><thead><tr>"
                "<th>Shard</th><th>Assigned categories</th><th>Active</th><th>Deleted</th>"
                "<th>With size</th><th>Without size</th><th>Payload size sum</th>"
                "<th>Without extras: NDJSON</th><th>Without extras: zlib</th>"
                "<th>With extras: NDJSON</th><th>With extras: zlib</th><th>Observed extra fields (rows)</th>"
                "</tr></thead><tbody>" + shard_rows + "</tbody></table></div>"
            )
        parts.append(
            f"<section><h2>{esc(source_id)} <small>({esc(source.get('type'))})</small></h2>"
            f"<p class='muted'>{esc(source.get('category_model', ''))} · scope: {esc(source.get('scope'))} · status: {esc(source.get('status'))}</p>"
            "<div class='metrics'>"
            f"<div><b>{int(metrics.get('active_records', 0)):,}</b><span>active records</span></div>"
            f"<div><b>{int(metrics.get('unique_infohashes', 0)):,}</b><span>unique hashes incl. deletions</span></div>"
            f"<div><b>{_format_bytes(metrics.get('torrent_size_bytes'))}</b><span>torrent payload size sum</span></div>"
            f"<div><b>{_format_bytes(metrics.get('normalized_record_bytes'))}</b><span>normalized record JSON</span></div>"
            f"<div><b>{_format_bytes(metrics.get('catalog_ndjson_bytes'))}</b><span>Catalog NDJSON</span></div>"
            f"<div><b>{_format_bytes(metrics.get('catalog_zlib_estimate_bytes'))}</b><span>Catalog zlib estimate</span></div>"
            f"</div><h3>Tags in the resulting list ({len(source.get('tags', []))})</h3>"
            f"<p class='tag-list'>{esc(source.get('tags_csv') or '—')}</p>"
            f"<p class='muted'>{esc(_identifier_counts_label(source.get('identifier_counts', {})))}</p>"
            f"{warning_html}{group_html}"
            + _field_summary_html(source.get("field_summary", []), esc)
            + ("<details><summary>Native category / forum details</summary>" if summary is not None else "") +
            "<div class='table-wrap'><table><thead><tr>"
            "<th>Category / forum</th><th>Native ID(s)</th><th>Records</th><th>Deleted topics</th>"
            "<th>With size</th><th>Without size</th><th>Payload size sum</th>"
            "</tr></thead><tbody>" + "".join(category_rows) + "</tbody></table></div>"
            f"<p class='muted'>With categories: {int(metrics.get('records_with_categories', 0)):,}; "
            f"without categories: {int(metrics.get('records_without_categories', 0)):,}; "
            f"matching multiple categories: {int(metrics.get('records_matching_multiple_categories', 0)):,}; "
            f"without size: {int(metrics.get('records_without_size', 0)):,}; "
            f"rejected: {int(source.get('rejected', 0)):,}; quarantined: {int(source.get('quarantined', 0)):,}.</p>"
            + ("</details>" if summary is not None else "") +
            "<p class='muted'>Catalog NDJSON includes live normalized records and newlines only. "
            "Zlib level-6 estimate uses independent 8 MiB segments; not actual publisher codec output, "
            "SQLite size, manifest, torrent or media packs. With extras adds stored local provenance "
            "under a hypothetical provenance key; it is not part of published records. "
            "Disabled or never collected extras cannot be estimated from this scan.</p></section>"
        )

    intersections = [r for r in report.get("source_intersections", [])
                     if r["source_a"] in sources and r["source_b"] in sources]
    intersection_rows = [
        f"<tr><td>{esc(row.get('source_a'))}</td><td>{esc(row.get('source_b'))}</td>"
        f"<td class='num'>{int(row.get('shared_infohashes', 0)):,}</td></tr>"
        for row in intersections
    ] or ["<tr><td colspan='3' class='muted'>No shared live infohashes found so far.</td></tr>"]
    parts.append(
        "<section><h2>Cross-source intersections</h2><div class='table-wrap'><table><thead><tr>"
        "<th>Source A</th><th>Source B</th><th>Shared live infohashes</th></tr></thead><tbody>"
        + "".join(intersection_rows)
        + "</tbody></table></div><p class='muted'>Counts only: no source precedence, winner selection or cross-source merge is performed.</p></section>"
    )
    matrix = _coverage_matrix(sources, intersections)
    coverage_rows = []
    for row in matrix["rows"]:
        cells = []
        for other in matrix["sources"]:
            value = row["percent_by_source"][other]
            cells.append("<td class='num'>" + (f"{value:.2f}%" if value is not None else "—") + "</td>")
        coverage_rows.append(f"<tr><th>{esc(row['source_id'])}</th>" + "".join(cells) + "</tr>")
    parts.append(
        "<section><h2>Source coverage matrix</h2><div class='table-wrap'><table>"
        "<thead><tr><th>Row source / covered by column</th>"
        + "".join(f"<th>{esc(i)}</th>" for i in matrix["sources"])
        + "</tr></thead><tbody>" + "".join(coverage_rows) + "</tbody></table></div>"
        "<p class='muted'>Cell A,B = shared live hashes / live hashes in A * 100. "
        "Directional: A,B need not equal B,A. Diagonal is 100% for nonempty sources; "
        "empty live rows show —. Deleted hashes excluded. Disabled and absent sources are hidden. "
        "Enabled unselected sources with stored data remain visible. "
        "Consult source statuses for freshness.</p></section>"
    )
    parts.append("<p class='foot'>Inventory only. No list, shard, publishing or subscription decision is implied.</p></body></html>")
    return "".join(parts)


def run_inventory(
    profile_path: Path,
    report_path: Path,
    state_path: Path,
    categories_dir: Optional[Path] = None,
    source_ids: Optional[Sequence[str]] = None,
    tag_options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Inventory enabled sources independently, without a merged publisher export."""
    profile_path = profile_path.expanduser().resolve()
    report_path = report_path.expanduser().resolve()
    state_path = state_path.expanduser().resolve()
    categories_dir = (categories_dir or (report_path.parent / "categories")).expanduser().resolve()

    config = g._load_config(profile_path)
    sources = _resolve_sources(profile_path, config)
    by_id = {str(item["id"]): item for item in sources}
    requested = list(dict.fromkeys(str(item) for item in (source_ids or [])))
    unknown = sorted(set(requested) - set(by_id))
    if unknown:
        raise g.GrabberError("unknown inventory source ID(s): " + ", ".join(unknown))
    disabled = [source_id for source_id in requested if by_id[source_id].get("enabled", True) is not True]
    if disabled:
        raise g.GrabberError("requested inventory source(s) are disabled in profile: " + ", ".join(disabled))

    selected = set(requested) if requested else {
        str(item["id"]) for item in sources if item.get("enabled", True) is True
    }
    publisher = config.get("publisher", {}) or {}
    state = g.State(state_path)
    state.inventory_mode = True
    run_id = str(uuid.uuid4())
    quarantine_dir = report_path.parent / "quarantine" / run_id
    source_results: Dict[str, Dict[str, Any]] = {}

    try:
        # Inventory uses its own DB. Recover any interrupted inventory staging rows;
        # committed observations/checkpoints are already source-transactional.
        state.db.execute("DELETE FROM runs WHERE status='inventory'")
        state.db.execute(
            "INSERT INTO runs(id,status,created_at) VALUES(?,?,?)",
            (run_id, "inventory", int(time.time())),
        )
        state.db.commit()

        selected_index = 0
        for index, source in enumerate(sources):
            source_id = str(source["id"])
            if source_id not in selected:
                if source.get("enabled", True) is not True:
                    source_results[source_id] = {"status": "disabled", "reason": "source disabled in profile"}
                else:
                    source_results[source_id] = {"status": "not-selected", "reason": "use --source to inventory this source separately"}
                continue

            gp.source(source_id, selected_index, len(selected), 2, 65)
            selected_index += 1
            source_type = str(source.get("type") or source_id)
            before = state.checkpoint(source_id)
            adapter = __import__("grabber_adapters").SOURCE_ADAPTERS.get(source_type)
            if adapter is None:
                source_results[source_id] = {"status": "unsupported", "reason": f"adapter {source_type!r} is not registered"}
                continue

            savepoint = f"inventory_source_{index}"
            state.db.execute(f"SAVEPOINT {savepoint}")
            try:
                result = adapter(
                    source, config.get("templates", {}), state, run_id,
                    publisher, quarantine_dir,
                )
                gp.substage(f"{source_id}: saving inventory observations", .9, 1)
                state.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                result["checkpoint_before"] = before
                result["priority"] = int(source.get("priority", 0))

                if result.get("status") == "success":
                    snapshot = source_type in SNAPSHOT_SOURCE_TYPES
                    complete_snapshot = snapshot and not (
                        result.get("rejected", 0) or result.get("conflicts", 0)
                        or result.get("quarantine_truncated")
                    )
                    checkpoint = result.get("checkpoint")
                    checkpoint_deferred = bool(
                        result.get("quarantine_truncated") or (snapshot and not complete_snapshot)
                    )
                    _persist_source(
                        state.db, run_id, source_id, snapshot,
                        complete_snapshot, checkpoint, checkpoint_deferred,
                    )
                    result["inventory_snapshot_replaced"] = bool(complete_snapshot)
                    result["checkpoint_deferred"] = checkpoint_deferred
                    if snapshot and not complete_snapshot:
                        result["status"] = "degraded"
                        result.setdefault("warnings", []).append(
                            "Some source rows were rejected/conflicted; retained prior observations and added valid rows instead of replacing the snapshot. The source checkpoint was not advanced, so the same snapshot can be retried after correcting the cause."
                        )
                elif result.get("status") == "unchanged":
                    # The prior source snapshot/categories are already in this inventory DB.
                    pass

                cached = state.db.execute(
                    "SELECT COUNT(*) FROM observations WHERE source_id=?", (source_id,)
                ).fetchone()[0]
                if result.get("status") in {"failed", "skipped"} and cached:
                    result["stale_cache_used"] = True
                source_results[source_id] = result
            except (g.SourceError, g.GrabberError, OSError, ValueError, TypeError) as exc:
                state.db.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                state.db.execute(f"RELEASE SAVEPOINT {savepoint}")
                cached = state.db.execute(
                    "SELECT COUNT(*) FROM observations WHERE source_id=?", (source_id,)
                ).fetchone()[0]
                source_results[source_id] = {
                    "status": "failed",
                    "reason": str(exc),
                    "checkpoint_before": before,
                    "priority": int(source.get("priority", 0)),
                    "stale_cache_used": bool(cached),
                    "fetched": 0,
                    "parsed": 0,
                    "accepted": 0,
                    "filtered": 0,
                    "rejected": 0,
                    "duplicates": 0,
                    "errors": [],
                }

        report = _write_reports(
            state, report_path, categories_dir, run_id, sources,
            source_results, sorted(selected), publisher, tag_options,
        )
        gp.stage("cleaning up inventory staging", 99, 99)
        state.db.execute("DELETE FROM runs WHERE id=?", (run_id,))
        state.db.commit()
        return report
    finally:
        try:
            state.db.execute("DELETE FROM runs WHERE id=?", (run_id,))
            state.db.commit()
        except sqlite3.Error:
            pass
        state.close()
