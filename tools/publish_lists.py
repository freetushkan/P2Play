"""Prepare and publish independent full MediaMesh catalog snapshots."""

import argparse
import collections
import copy
from contextlib import closing, nullcontext
import fcntl
import getpass
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
DEFAULT_PROFILE = TOOLS / 'grabber-profile.example.json'
RUTRACKER_GROUPS = {
    'rutracker-video': {'Series', 'CartoonMovie', 'CartoonSeries', 'Anime', 'DocMovie', 'DocSeries', 'TVShow', 'Movie'},
    'rutracker-music-lossless-plus': {'MusicLossless', 'MusicHiResReview', 'MusicMixed', 'MusicUnknown'},
    'rutracker-music-lossy': {'MusicLossy'},
}
NAMES = {'rutor': 'Rutor', 'torrents-csv-data': 'Torrents CSV',
         'rutracker-video': 'RuTracker — Video',
         'rutracker-music-lossless-plus': 'RuTracker — Lossless and other music',
         'rutracker-music-lossy': 'RuTracker — Lossy music'}


def inventory_targets(source):
    """Expand one explicit source into the same signed-list targets as prepare."""
    if source is None:
        return list(NAMES)
    if source == "rutracker":
        return list(RUTRACKER_GROUPS)
    return [source]


def enabled_targets(profile):
    """Select the default prepare/publish targets using inventory's enabled policy."""
    config = load(profile)
    sources = config.get("sources")
    if not isinstance(sources, list):
        raise ValueError("В профиле sources должен быть массивом.")
    enabled = {
        str(source.get("id")) for source in sources
        if isinstance(source, dict) and source.get("enabled", True) is True
    }
    return [
        target for target in NAMES
        if ("rutracker" if target in RUTRACKER_GROUPS else target) in enabled
    ]


def restrict_rutracker(source, target):
    groups = source.get('category_groups', {})
    if not isinstance(groups, dict):
        raise ValueError('RuTracker: category_groups должен быть объектом.')
    configured = source.get('forum_include_ids', [])
    if not isinstance(configured, list) or any(not re.fullmatch(r'[0-9]+', str(value)) for value in configured):
        raise ValueError('RuTracker: forum_include_ids должен быть массивом ID форумов.')
    allowed = {str(value) for value in configured}
    owners = {}
    for name, ids in groups.items():
        if not isinstance(ids, list) or any(not re.fullmatch(r'[0-9]+', str(value)) for value in ids):
            raise ValueError(f'RuTracker: неверные ID форумов в группе {name}.')
        for value in ids:
            forum = str(value)
            if forum in owners and owners[forum] != name:
                raise ValueError(f'RuTracker: форум {forum} входит в несколько групп.')
            owners[forum] = name
    covered = set().union(*RUTRACKER_GROUPS.values())
    unknown = {name for forum, name in owners.items() if (not allowed or forum in allowed) and name not in covered}
    if unknown or allowed - owners.keys():
        raise ValueError('RuTracker: профиль содержит форумы вне групп публикации. Проверь category_groups и forum_include_ids.')
    selected = sorted(forum for forum, name in owners.items()
                      if name in RUTRACKER_GROUPS[target] and (not allowed or forum in allowed))
    if not selected:
        raise ValueError(f'RuTracker: для {target} не осталось форумов в профиле.')
    source['forum_include_ids'] = selected

REQUIRED = {'ih', 'title', 'shard'}
sys.path.insert(0, str(TOOLS))
import grabber_lib as g
import p2play_publisher as p
import grabber_templates as gt
from identifier_tags import identifier_tags_from_fields, normalize_tags, parse_identifier_tag, without_identifier_tags


def parser():
    cli = argparse.ArgumentParser(prog="publish-lists.sh", description="Подготовка, инвентори и публикация списков P2Play.")
    sub = cli.add_subparsers(dest="action", required=True)
    actions = [
        ("prepare", "собрать каталоги, ничего не публикуя"),
        ("inventory", "построить инвентори источников без слияния и публикации"),
        ("publish", "выпустить готовые каталоги с подтверждением"),
    ]
    for action, help_text in actions:
        cmd = sub.add_parser(action, help=help_text)
        choices = None if action == "inventory" else [*NAMES, "rutracker"]
        cmd.add_argument("source", nargs="?", choices=choices,
                         help="источник или часть RuTracker; без аргумента: все включённые источники")
        cmd.add_argument("--profile", type=Path, default=Path(os.getenv("P2PLAY_PROFILE", str(DEFAULT_PROFILE))),
                         help="JSON-профиль (по умолчанию: встроенный)")
        cmd.add_argument("--work-dir", type=Path, help="папка для подготовленных файлов, отчётов и ключей")
        if action in {"prepare", "inventory"}:
            cmd.add_argument("--local-dir", type=Path, help="каталог кэша: локальный файл или загрузка по URL при отсутствии")
            fields = cmd.add_mutually_exclusive_group()
            fields.add_argument("--keep", metavar="A,B", help="оставить только эти поля (+ ih,title,shard)")
            fields.add_argument("--drop", metavar="A,B", help="убрать эти поля из белого списка профиля")
            cmd.add_argument("--skip-zero-seeds", action="store_true",
                             help="исключить записи с 0 сидов из Rutor/CSV; ID из Rutor всё равно обогащают другие листы")
            identifiers = cmd.add_mutually_exclusive_group()
            identifiers.add_argument("--movie-ids", dest="include_unique_ids", action="store_true",
                                     help="(legacy alias) включить ID IMDb/Кинопоиск и других провайдеров")
            identifiers.add_argument("--no-movie-ids", dest="include_unique_ids", action="store_false",
                                     help="не включать уникальные ID-теги")
            cmd.set_defaults(include_unique_ids=True)
            description_ids = cmd.add_mutually_exclusive_group()
            description_ids.add_argument("--rutracker-description-ids", dest="include_rutracker_description_ids",
                                          action="store_true", help="включить извлечение IMDb/Kinopoisk из описаний RuTracker")
            description_ids.add_argument("--no-rutracker-description-ids", dest="include_rutracker_description_ids",
                                          action="store_false", help="отключить извлечение ID из описаний RuTracker")
            cmd.set_defaults(include_rutracker_description_ids=True)
        elif action == "publish":
            cmd.add_argument("--server", default=os.getenv("P2PLAY_SERVER", "http://127.0.0.1:8660"))
            cmd.add_argument("--username", default=os.getenv("P2PLAY_USER", "owner"))
            cmd.add_argument("--description", help="описание нового списка; существующий список изменить нельзя")
    return cli


def selected_fields(pub, keep, drop):
    base = pub.get('field_whitelist', list(p.DEFAULT_WHITELIST))
    if not isinstance(base, list) or not all(isinstance(k, str) for k in base):
        raise ValueError('publisher.field_whitelist должен быть массивом строк.')
    names = {k.strip() for k in (keep if keep is not None else drop or '').split(',')} if keep is not None or drop is not None else set()
    unknown = ((set(base) if keep is None else set()) | names) - p.DEFAULT_WHITELIST
    if unknown:
        raise ValueError('Неизвестные поля: ' + ', '.join(repr(k) for k in sorted(unknown)))
    if drop is not None and names & REQUIRED:
        raise ValueError('Нельзя убрать ih, title или shard.')
    return ((names if keep is not None else set(base) - names) | REQUIRED) - {'del'}


def local_file(directory, sid):
    directory = Path(directory).expanduser().resolve()
    if sid == 'rutracker':
        options = sorted(p for p in directory.glob('rutracker*')
                         if p.is_file() and p.name.endswith(('.xml', '.xml.xz')))
        if len(options) != 1:
            raise ValueError(
                'В --local-dir нужен ровно один rutracker*.xml или rutracker*.xml.xz; '
                'автоматическая загрузка RuTracker не настроена.'
            )
        return options[0]
    names = {'rutor': 'rutor.ls', 'torrents-csv-data': 'torrents.csv'}
    try:
        return directory / names[sid]
    except KeyError as exc:
        raise ValueError(f'Неизвестный локальный источник: {sid}') from exc


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def save(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(path)


seed_fields = {'rutor': 'Seed', 'torrents-csv-data': 'seeders'}


def provenance_for(db, run_id, sid, ih):
    row = db.execute(
        'SELECT provenance_json FROM run_observations WHERE run_id=? AND source_id=? AND ih=?',
        (run_id, sid, ih),
    ).fetchone()
    return json.loads(row[0]) if row else {}


def has_zero_seeds(value):
    return ((type(value) in (int, float) and value == 0)
            or (isinstance(value, str) and re.fullmatch(r'0+', value.strip()) is not None))


def movie_tags(provenance):
    """Backward-compatible name for provider-neutral identifier extraction."""
    return identifier_tags_from_fields(provenance)


def summary(meta):
    print(f"  {meta['records']:,} записей; {meta['bytes'] / 2**20:.1f} MiB NDJSON", flush=True)
    if meta.get('zero_seeds_filtered') is not None:
        print(f"  Исключено с 0 сидов: {meta['zero_seeds_filtered']:,}", flush=True)
    for shard, count in sorted(meta['shards'].items()):
        print(f'    {shard}: {count:,}', flush=True)


def _merge_template_override(target, override):
    if not isinstance(override, dict):
        raise ValueError("template_overrides должен быть объектом.")
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _merge_template_override(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


def build_work_profile(sid, folder, profile, args, local_source_ids=None):
    """Materialize an effective profile and parser templates under ignored work/."""
    cfg = load(profile)
    if not isinstance(cfg.get("sources"), list):
        raise ValueError("В профиле sources должен быть массивом.")
    sources = cfg["sources"]
    if sid is not None:
        source_id = "rutracker" if sid in RUTRACKER_GROUPS else sid
        matches = [source for source in sources if source.get("id") == source_id]
        if len(matches) != 1:
            raise ValueError(f"В профиле ожидается один блок {source_id}.")
        source = matches[0]
        if sid in RUTRACKER_GROUPS:
            restrict_rutracker(source, sid)
        source["enabled"] = True
        cfg["sources"] = [source]
        selected_sources = [source]
    else:
        selected_sources = sources

    pub = cfg.setdefault("publisher", {})
    whitelist = selected_fields(pub, args.keep, args.drop)
    include_unique_ids = bool(getattr(args, "include_unique_ids", True))
    local_source_ids = None if local_source_ids is None else set(local_source_ids)

    # Resolve relative inputs against the original profile before copying it to work.
    for source in selected_sources:
        source_id = str(source.get("id", ""))
        if source_id == "rutracker" and not bool(getattr(args, "include_rutracker_description_ids", True)):
            source["description_identifier_regexes"] = {}
        if (args.local_dir and source_id in {"rutor", "torrents-csv-data", "rutracker"}
                and source.get("enabled", True) is True
                and (local_source_ids is None or source_id in local_source_ids)):
            cache_dir = args.local_dir.expanduser().resolve()
            cache_dir.mkdir(parents=True, exist_ok=True)
            cached_path = local_file(cache_dir, source_id)
            if cached_path.is_file():
                # A cached snapshot always wins over a configured remote URL.
                source["path"] = str(cached_path)
                source.pop("download_path", None)
            else:
                if source_id == "rutracker":
                    # RuTracker snapshots are operator-supplied; this adapter has no remote URL.
                    raise ValueError(
                        f"В --local-dir не найден {cached_path.name}; "
                        "автоматическая загрузка RuTracker не настроена."
                    )
                if not source.get("url") or source.get("remote_enabled") is not True:
                    raise ValueError(
                        f"В --local-dir не найден {cached_path.name}, "
                        f"а удалённая загрузка для {source_id} не включена в профиле."
                    )
                # --local-dir is a persistent source cache: fetch missing snapshots there.
                source.pop("path", None)
                source.pop("repo", None)
                source["download_path"] = str(cached_path)
        for key in ("path", "repo"):
            if source.get(key):
                raw = str(source[key]).strip()
                if raw.startswith(("http://", "https://")):
                    continue
                input_path = Path(raw).expanduser()
                if not input_path.is_absolute():
                    input_path = profile.parent / input_path
                source[key] = str(input_path.resolve())

    routes = {}
    for source in selected_sources:
        value = source.get("inventory_shard_map", {})
        if isinstance(value, dict):
            routes.update(value)
    policy = pub.setdefault("shard_policy", {})
    if routes and policy.get("default", "default") == "default":
        policy["default"] = routes.get("Other", "other")
    policy.setdefault("default", "other")
    policy["category_map"] = {**routes, **policy.get("category_map", {})}

    templates = cfg.get("templates", {}) or {}
    if not isinstance(templates, dict):
        raise ValueError("templates должен быть объектом.")
    template_dir = folder / "templates"
    template_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    os.chmod(template_dir, 0o700)
    materialized = {}
    manifest = {}

    def copy_template(key, spec, source=None):
        value = copy.deepcopy(spec)
        if source is not None:
            overrides = source.get("template_overrides")
            if overrides is not None:
                _merge_template_override(value, overrides)
            identifier_path = source.get("identifiers_path")
            if identifier_path:
                if value.get("format") != "json":
                    raise ValueError("identifiers_path поддерживается только JSON-шаблонами.")
                fields = value.setdefault("fields", {})
                if not isinstance(fields, dict):
                    raise ValueError(f"Шаблон {key}: fields должен быть объектом.")
                fields["identifiers"] = {"path": identifier_path}
        # Generic JSON sources may expose a provider/value map at $.identifiers.
        # This optional field is added to the working copy, not the source profile.
        if value.get("format") == "json":
            fields = value.setdefault("fields", {})
            if isinstance(fields, dict):
                fields.setdefault("identifiers", "$.identifiers")
        gt.validate_template(value, str(key))
        safe_name = re.sub(r"[^A-Za-z0-9_-]+", "_", str(key)).strip("_") or "template"
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()[:10]
        target = template_dir / f"{safe_name}-{digest}.json"
        save(target, value)
        materialized[str(key)] = load(target)
        manifest[str(key)] = str(target.relative_to(folder))

    for source in selected_sources:
        name = source.get("template")
        if not name:
            continue
        if name not in templates:
            raise ValueError(f"Источник {source.get('id')} ссылается на отсутствующий шаблон {name!r}.")
        has_overlay = source.get("template_overrides") is not None or bool(source.get("identifiers_path"))
        work_key = f"{name}__{source.get('id')}" if has_overlay else str(name)
        if work_key not in materialized:
            copy_template(work_key, templates[name], source if has_overlay else None)
        source["template"] = work_key

    # Copy unused template definitions too: the complete template set is reviewable.
    for name, spec in templates.items():
        if str(name) not in materialized:
            copy_template(name, spec)
    cfg["templates"] = materialized
    save(template_dir / "manifest.json", manifest)
    effective = folder / "effective-profile.json"
    save(effective, cfg)
    return effective, cfg, whitelist, include_unique_ids


def _record_identifier_tags(row, provenance=None):
    """Return canonical provider IDs for one infohash, independent of categories."""
    values = set()
    for tag in row.get("tags", []) if isinstance(row, dict) else []:
        if isinstance(tag, str) and parse_identifier_tag(tag):
            values.add(tag)
    if provenance:
        values.update(identifier_tags_from_fields(provenance))
    return sorted(values, key=str.casefold)


def _enrich_with_rutor_ids(row, identifier_index):
    """Copy the matching Rutor IDs into a different source's row, preserving category tags."""
    identifiers = identifier_index.get(str(row.get("ih", "")), [])
    if not identifiers:
        return row
    row["tags"] = normalize_tags(list(row.get("tags", [])) + list(identifiers))
    return row


def prepare(sid, folder, profile, args):
    ready = folder / "ready.json"
    ready.unlink(missing_ok=True)
    config, cfg, whitelist, include_unique_ids = build_work_profile(sid, folder, profile, args)
    source_id = "rutracker" if sid in RUTRACKER_GROUPS else sid
    # prepare runs one source at a time. Share a small, ignored infohash -> IDs
    # index beside the per-list work folders so later sources can reuse Rutor IDs.
    identifier_index_path = folder.parent / "rutor-identifiers.json"
    if source_id == "rutor":
        # A failed or --no-movie-ids Rutor prepare must never leave an old index
        # that could leak stale IDs into another independently prepared list.
        identifier_index_path.unlink(missing_ok=True)
    identifier_index = {}
    if include_unique_ids and source_id != "rutor" and identifier_index_path.is_file():
        saved_index = load(identifier_index_path)
        if isinstance(saved_index, dict) and saved_index.get("version") == 1 and isinstance(saved_index.get("infohashes"), dict):
            for ih, tags in saved_index["infohashes"].items():
                if isinstance(ih, str) and isinstance(tags, list):
                    valid = [tag for tag in tags if isinstance(tag, str) and parse_identifier_tag(tag)]
                    if valid:
                        identifier_index[ih] = sorted(set(valid), key=str.casefold)
    source = next(source for source in cfg["sources"] if source["id"] == source_id)
    pub = cfg.setdefault("publisher", {})
    policy = pub["shard_policy"]

    with tempfile.TemporaryDirectory(prefix="scan-", dir=folder) as work:
        scan = Path(work)
        with (folder / "grabber.log").open("w", encoding="utf-8") as log:
            code = subprocess.run([sys.executable, "-I", str(TOOLS / "grabber.py"), "run",
                                   "--profile", str(config), "--state", str(scan / "state.sqlite3"),
                                   "--output", str(scan / "full.ndjson"), "--delta", str(scan / "delta.ndjson"),
                                   "--report", str(folder / "run.json")], stdout=log).returncode
        if code:
            raise ValueError("Граббер остановился. Если превышен лимит (1 млн записей / 256 MiB), сузь источник в профиле.")
        report = load(folder / "run.json")
        result = report.get("sources", {}).get(source_id, {})
        if result.get("status") != "success" or not report.get("counts", {}).get("full"):
            raise ValueError(f"Нет готового каталога: {result.get('reason') or result.get('status')}. См. run.json.")
        groups = g._compile_inventory_title_groups(source) if sid == "torrents-csv-data" else {}
        shards = collections.Counter()
        digest = hashlib.sha256()
        size = 0
        draft = scan / "catalog.ndjson"
        skip_zero = (args.skip_zero_seeds or os.getenv("P2PLAY_SKIP_ZERO_SEEDS") == "1") and sid in seed_fields
        add_ids = include_unique_ids
        db_context = closing(sqlite3.connect(scan / "state.sqlite3")) if skip_zero or add_ids else nullcontext()
        excluded = 0
        rutor_identifiers = {}
        with db_context as db, (scan / "full.ndjson").open(encoding="utf-8") as inp, draft.open("wb") as out:
            for line in inp:
                row = json.loads(line)
                prov = provenance_for(db, report["run_id"], sid, row["ih"]) if db is not None else {}
                if source_id == "rutor" and add_ids:
                    ids = _record_identifier_tags(row, prov)
                    if ids:
                        rutor_identifiers[row["ih"]] = ids
                if skip_zero and has_zero_seeds(prov.get(seed_fields[sid])):
                    excluded += 1
                    continue
                if source_id != "rutor" and add_ids:
                    _enrich_with_rutor_ids(row, identifier_index)
                if groups:
                    tags = []
                    for cat, patterns in groups.items():
                        if any(pattern.search(row["title"]) for pattern in patterns):
                            tags.append(cat)
                            if source.get("inventory_category_mode", "all") == "first":
                                break
                    if tags:
                        existing_ids = [tag for tag in row.get("tags", [])
                                        if isinstance(tag, str) and parse_identifier_tag(tag)]
                        row["tags"] = normalize_tags(g._tags_for(tags, pub) + existing_ids)
                    row["shard"] = next((policy["category_map"][t] for t in tags
                                         if t in policy["category_map"]), policy["default"])
                if add_ids:
                    try:
                        row["tags"] = normalize_tags(row.get("tags", []), raw_fields=prov)
                    except ValueError as exc:
                        raise ValueError(f"Некорректные теги/ID для {row['ih']}: {exc}") from exc
                else:
                    row["tags"] = without_identifier_tags(row.get("tags", []))
                if not row["tags"]:
                    row.pop("tags", None)
                if not p.SHARD_RE.fullmatch(row["shard"]):
                    raise ValueError(f"Некорректный шард: {row['shard']!r}")
                shards[row["shard"]] += 1
                data = (json.dumps({k: v for k, v in row.items() if k in whitelist},
                                   ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                if len(data) - 1 > p.MAX_LINE_BYTES:
                    raise ValueError("Строка каталога длиннее 64 KiB.")
                size += len(data)
                if size > p.MAX_IMPORT_BYTES:
                    raise ValueError("Каталог больше 256 MiB после разметки шардов.")
                digest.update(data)
                out.write(data)
        if not shards:
            raise ValueError(f"После фильтрации каталог пуст (0 сидов у {excluded:,} записей); публикация заблокирована.")
        draft.replace(folder / "catalog.ndjson")
        if source_id == "rutor" and add_ids:
            save(identifier_index_path, {"version": 1, "infohashes": rutor_identifiers})
            os.chmod(identifier_index_path, 0o600)
        meta = {"sha256": digest.hexdigest(), "records": sum(shards.values()),
                "bytes": size, "shards": dict(shards), "status": report["status"],
                "fields": sorted(whitelist),
                "zero_seeds_filtered": excluded if skip_zero else None,
                "rejected": result.get("rejected", 0), "conflicts": result.get("conflicts", 0)}
        save(ready, meta)
        summary(meta)
        if meta["status"] != "complete":
            print(f"  ВНИМАНИЕ: {meta['status']}, отклонено {meta['rejected']:,}, конфликтов {meta['conflicts']:,}. Проверь {folder / 'run.json'}.", flush=True)


def inventory(sid, folder, profile, args):
    """Run one shared inventory pass so cross-source intersections stay meaningful."""
    report_path = folder / "inventory-report.json"
    targets = list(RUTRACKER_GROUPS) if sid == "rutracker" else ([sid] if sid else None)
    local_ids = None
    if sid in RUTRACKER_GROUPS or sid == "rutracker":
        local_ids = {"rutracker"}
    elif sid:
        local_ids = {sid}
    config, cfg, whitelist, include_unique_ids = build_work_profile(
        None, folder, profile, args, local_source_ids=local_ids
    )

    # Publication emits RuTracker as three independent signed lists. Inventory
    # must preserve the same boundaries while sharing one database for overlap.
    expanded_sources = []
    for source in cfg.get("sources", []):
        if source.get("id") != "rutracker" or source.get("enabled", True) is not True:
            expanded_sources.append(source)
            continue
        for target in RUTRACKER_GROUPS:
            clone = copy.deepcopy(source)
            clone["id"] = target
            restrict_rutracker(clone, target)
            expanded_sources.append(clone)
    cfg["sources"] = expanded_sources
    save(config, cfg)

    command = [sys.executable, "-I", str(TOOLS / "grabber.py"), "inventory",
               "--profile", str(config), "--report", str(report_path),
               "--state", str(folder / "inventory.sqlite3"),
               "--categories-dir", str(folder / "categories"),
               "--fields", ",".join(sorted(whitelist))]
    if targets is not None:
        for target in targets:
            command.extend(["--source", target])
    if "tags" not in whitelist:
        command.append("--no-tags")
    if not include_unique_ids:
        command.append("--no-movie-ids")
    if args.skip_zero_seeds or os.getenv("P2PLAY_SKIP_ZERO_SEEDS") == "1":
        command.append("--skip-zero-seeds")
    with (folder / "inventory.log").open("w", encoding="utf-8") as log:
        code = subprocess.run(command, stdout=log).returncode
    if code:
        raise ValueError(f"Инвентори остановился. См. {folder / 'inventory.log'}.")
    report = load(report_path)
    totals = report.get("visible_totals", report.get("totals", {}))
    print(f"  Отчёт: {report_path}", flush=True)
    print(f"  Источников: {len(report.get('sources', {}))}; активных хешей: "
          f"{totals.get('unique_live_infohashes_across_sources', 0):,}", flush=True)
    for source_id, source in report.get("sources", {}).items():
        if source.get("status") in {"disabled", "not-selected"}:
            continue
        print(f"  {source_id}: {source.get('status')} · {source.get('metrics', {}).get('active_records', 0):,} записей", flush=True)
        print(f"    Категории ({source.get('tag_count', 0)}): {source.get('tags_csv') or '—'}", flush=True)
        ids = source.get("identifier_counts", {})
        provider_summary = ", ".join(
            f"{provider}: {counts.get('distinct', 0):,} unique / {counts.get('records', 0):,} records"
            for provider, counts in sorted(ids.get("by_provider", {}).items())
        )
        print(f"    Provider IDs: {ids.get('distinct', 0):,} unique across "
              f"{ids.get('records', 0):,} records" + (f" ({provider_summary})" if provider_summary else ""), flush=True)
    print(f"  HTML: {report.get('html_report', report_path.with_suffix('.html'))}", flush=True)


class Api(p.P2PlayApi):
    def request(self, method, path, *args, **kwargs):
        if path.startswith('/api/') and not path.startswith('/api/v1/'):
            path = '/api/v1/' + path[5:]
        return super().request(method, path, *args, **kwargs)


def publish(sid, folder, api, description=None):
    meta = load(folder / 'ready.json')
    catalog = folder / 'catalog.ndjson'
    if catalog.stat().st_size > p.MAX_IMPORT_BYTES:
        raise ValueError('Файл больше 256 MiB.')
    body = catalog.read_bytes()
    if not body or hashlib.sha256(body).hexdigest() != meta['sha256']:
        raise ValueError('Файл изменён или пуст. Повтори prepare.')
    summary(meta)
    if meta['status'] != 'complete':
        print(f"  ВНИМАНИЕ: {meta['status']}, отклонено {meta['rejected']:,}, конфликтов {meta['conflicts']:,}. Отчёт: {folder / 'run.json'}")
    keyfile = folder / 'list.json'
    known = load(keyfile) if keyfile.exists() else None
    owned = {row['pubkey']: row for row in api.lists() if row.get('own') and row.get('type', 'catalog') == 'catalog'}
    if known:
        if known['server'] != api.base_url:
            raise ValueError(f"Сохранённый ключ привязан к другому адресу: {known['server']}")
        key = known['pubkey']
        if key not in owned:
            raise ValueError(f'На этом узле нет сохранённого списка {key}.')
    else:
        matches = [key for key, row in owned.items() if row.get('name') == NAMES[sid]]
        if len(matches) > 1:
            raise ValueError('Несколько списков с таким именем; выбери ключ вручную в list.json.')
        key = matches[0] if matches else None
    if key and description is not None:
        raise ValueError('Description можно задать только при создании списка; API публикации не умеет менять описание существующего списка.')
    status = api.status(key) if key else None
    if status and status.get('pending'):
        raise ValueError('В списке уже есть staged-записи. Разберись с ними перед полным замещением.')
    if key:
        print(f"  Цель: {key}; текущая версия {status['seq']}, записей {status['records']:,}. Новый снимок заменит её целиком.")
    else:
        print(f'  Будет создан новый список {NAMES[sid]}.')
    prompt = 'Проверил предупреждения и публикую? Введи ДА: ' if meta['status'] != 'complete' else 'Публикуем? Введи ДА: '
    with open('/dev/tty', encoding='utf-8') as tty:
        print(prompt, end='', flush=True)
        if tty.readline().strip().upper() != 'ДА':
            print('  Пропущено.')
            return
    if not key:
        list_description = description if description is not None else f'Каталог {NAMES[sid]}'
        key = api.create_list(NAMES[sid], list_description)
    if not re.fullmatch(r'[0-9a-f]{64}', key):
        raise ValueError('Узел вернул некорректный ключ списка.')
    save(keyfile, {'server': api.base_url, 'pubkey': key})
    result = api.request('POST', f'/api/v1/publish/{key}/replace', body, 'application/x-ndjson')
    if result.get('input_records') != meta['records']:
        raise ValueError('Узел принял неожиданное число строк. Проверь состояние списка, не повторяй POST вслепую.')
    print(f"  Опубликовано: версия {result['seq']}, ключ для pPlay: {key}", flush=True)


def main():
    args = parser().parse_args()
    os.umask(0o077)
    profile = args.profile.expanduser().resolve()
    if not profile.is_file():
        raise ValueError(f"Нет профиля: {profile}")

    if args.action == "inventory":
        selected = [args.source]
        root = args.work_dir or (Path.cwd() / "work" / "inventory" if profile == DEFAULT_PROFILE
                                 else profile.parent / f"{profile.stem}.inventory")
    else:
        selected = inventory_targets(args.source) if args.source else enabled_targets(profile)
        if not selected:
            raise ValueError("В профиле нет включённых источников для подготовки или публикации.")
        root = args.work_dir or (Path.cwd() / "work" / "publish" if profile == DEFAULT_PROFILE
                                 else profile.parent / f"{profile.stem}.publish")

    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    with (root / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Другой запуск уже работает с этой папкой.") from None
        api = None
        if args.action == "prepare" and args.source is None and "rutor" not in selected:
            # A disabled Rutor source must not silently enrich this batch from an
            # identifier index left by an older profile/run.
            (root / "rutor-identifiers.json").unlink(missing_ok=True)
        if args.action == "publish":
            if not any((root / sid / "ready.json").is_file() for sid in selected):
                raise ValueError("Нет подготовленных каталогов. Сначала запусти prepare.")
            p.P2PlayApi.require_secure_transport(args.server, False)
            api = Api(args.server, timeout=300)
            api.login(args.username, getpass.getpass("Пароль P2Play: "))

        failed = False
        for sid in selected:
            folder_name = sid if sid is not None else "all"
            folder = root if args.action == "inventory" else root / folder_name
            folder.mkdir(parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
            label = NAMES.get(sid, sid) if sid is not None else "Все включённые источники"
            print(f"\n{label}", flush=True)
            try:
                if args.action == "prepare":
                    prepare(sid, folder, profile, args)
                elif args.action == "inventory":
                    inventory(sid, folder, profile, args)
                else:
                    if not (folder / "ready.json").is_file():
                        raise ValueError("Нет готового файла. Сначала запусти prepare для этого источника.")
                    publish(sid, folder, api, args.description)
            except (ValueError, KeyError, OSError, TypeError, p.PublisherError, g.GrabberError) as exc:
                print(f"  Не получилось: {exc}", file=sys.stderr, flush=True)
                if args.action == "publish":
                    print("  Если запрос оборвался, проверь список на узле перед повтором.", file=sys.stderr)
                failed = True
        return int(failed)

if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, EOFError, p.PublisherError) as exc:
        sys.exit(f'publish-lists: {exc}')
