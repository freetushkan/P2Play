"""Prepare and publish independent full MediaMesh catalog snapshots."""

import argparse
import collections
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


def parser():
    cli = argparse.ArgumentParser(prog='publish-lists.sh', description='Подготовка и публикация списков P2Play.')
    sub = cli.add_subparsers(dest='action', required=True)
    for action, help_text in [('prepare', 'собрать каталоги, ничего не публикуя'),
                              ('publish', 'выпустить готовые каталоги с подтверждением')]:
        cmd = sub.add_parser(action, help=help_text)
        cmd.add_argument('source', nargs='?', choices=[*NAMES, 'rutracker'],
                         help='rutracker: все части RuTracker; без аргумента: все списки')
        cmd.add_argument('--profile', type=Path, default=Path(os.getenv('P2PLAY_PROFILE', str(DEFAULT_PROFILE))),
                         help='JSON-профиль (по умолчанию: встроенный)')
        cmd.add_argument('--work-dir', type=Path, help='папка для подготовленных файлов и ключей')
        if action == 'prepare':
            cmd.add_argument('--local-dir', type=Path, help='папка со снимками; без скачивания')
            fields = cmd.add_mutually_exclusive_group()
            fields.add_argument('--keep', metavar='A,B', help='оставить только эти поля (+ ih,title,shard)')
            fields.add_argument('--drop', metavar='A,B', help='убрать эти поля из белого списка профиля')
            cmd.add_argument('--skip-zero-seeds', action='store_true', help='исключить явные 0 сидов из Rutor/CSV')
            cmd.add_argument('--movie-ids', action='store_true', help='добавить IMDb и Кинопоиск как теги Rutor')
        else:
            cmd.add_argument('--server', default=os.getenv('P2PLAY_SERVER', 'http://127.0.0.1:8660'))
            cmd.add_argument('--username', default=os.getenv('P2PLAY_USER', 'owner'))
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
    if sid == 'rutracker':
        options = sorted(p for p in directory.glob('rutracker*')
                         if p.is_file() and p.name.endswith(('.xml', '.xml.xz')))
        if len(options) != 1:
            raise ValueError('В --local-dir нужен ровно один rutracker*.xml или rutracker*.xml.xz.')
        return options[0]
    path = directory / {'rutor': 'rutor.ls', 'torrents-csv-data': 'torrents.csv'}[sid]
    if not path.is_file():
        raise ValueError(f'Нет локального файла: {path}. Сеть не используется.')
    return path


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
    tags = []
    for key, prefix, pattern in [('IMDBID', 'imdb:tt', r'(?:tt)?([0-9]{7,12})'),
                                 ('KPID', 'kp:', r'([0-9]{1,12})')]:
        value = provenance.get(key)
        match = re.fullmatch(pattern, str(value).strip(), re.IGNORECASE) if type(value) in (int, str) else None
        if match and int(match[1]) > 0:
            number = match[1].zfill(7) if key == 'IMDBID' else str(int(match[1]))
            tags.append(prefix + number)
    return tags


def summary(meta):
    print(f"  {meta['records']:,} записей; {meta['bytes'] / 2**20:.1f} MiB NDJSON", flush=True)
    if meta.get('zero_seeds_filtered') is not None:
        print(f"  Исключено с 0 сидов: {meta['zero_seeds_filtered']:,}", flush=True)
    for shard, count in sorted(meta['shards'].items()):
        print(f'    {shard}: {count:,}', flush=True)


def prepare(sid, folder, profile, args):
    ready = folder / 'ready.json'
    ready.unlink(missing_ok=True)
    cfg = load(profile)
    source_id = 'rutracker' if sid in RUTRACKER_GROUPS else sid
    sources = [s for s in cfg['sources'] if s['id'] == source_id]
    if len(sources) != 1:
        raise ValueError(f'В профиле ожидается один блок {source_id}.')
    source = sources[0]
    if sid in RUTRACKER_GROUPS:
        restrict_rutracker(source, sid)
    source['enabled'] = True
    cfg['sources'] = sources
    pub = cfg.setdefault('publisher', {})
    whitelist = selected_fields(pub, args.keep, args.drop)
    if args.movie_ids and sid == 'rutor' and 'tags' not in whitelist:
        raise ValueError('--movie-ids требует поле tags.')
    if args.local_dir:
        source['path'] = str(local_file(args.local_dir.resolve(), source_id))
    elif source_id == 'rutracker' and not source.get('path'):
        raise ValueError('Для RuTracker задай --local-dir или path в профиле.')
    for key in ('path', 'repo'):
        if source.get(key):
            path = Path(source[key]).expanduser()
            source[key] = str((profile.parent / path).resolve())
    routes = source.get('inventory_shard_map', {})
    policy = pub.setdefault('shard_policy', {})
    if routes and policy.get('default', 'default') == 'default':
        policy['default'] = routes.get('Other', 'other')
    policy.setdefault('default', 'other')
    policy['category_map'] = {**routes, **policy.get('category_map', {})}
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=folder,
                                     prefix='.p2play-', suffix='.json', delete=False) as f:
        config = Path(f.name)
        json.dump(cfg, f, ensure_ascii=False)
    try:
        with tempfile.TemporaryDirectory(prefix='scan-', dir=folder) as work:
            scan = Path(work)
            with (folder / 'grabber.log').open('w', encoding='utf-8') as log:
                code = subprocess.run([sys.executable, '-I', str(TOOLS / 'grabber.py'), 'run',
                                       '--profile', str(config), '--state', str(scan / 'state.sqlite3'),
                                       '--output', str(scan / 'full.ndjson'), '--delta', str(scan / 'delta.ndjson'),
                                       '--report', str(folder / 'run.json')], stdout=log).returncode
            if code:
                raise ValueError('Граббер остановился. Если превышен лимит (1 млн записей / 256 MiB), сузь источник в профиле.')
            report = load(folder / 'run.json')
            result = report.get('sources', {}).get(source_id, {})
            if result.get('status') != 'success' or not report.get('counts', {}).get('full'):
                raise ValueError(f"Нет готового каталога: {result.get('reason') or result.get('status')}. См. run.json.")
            groups = g._compile_inventory_title_groups(source) if sid == 'torrents-csv-data' else {}
            shards = collections.Counter()
            digest = hashlib.sha256()
            size = 0
            draft = scan / 'catalog.ndjson'
            skip_zero = (args.skip_zero_seeds or os.getenv('P2PLAY_SKIP_ZERO_SEEDS') == '1') and sid in seed_fields
            add_ids = args.movie_ids and sid == 'rutor'
            db_context = closing(sqlite3.connect(scan / 'state.sqlite3')) if skip_zero or add_ids else nullcontext()
            excluded = 0
            with db_context as db, (scan / 'full.ndjson').open(encoding='utf-8') as inp, draft.open('wb') as out:
                for line in inp:
                    row = json.loads(line)
                    prov = provenance_for(db, report['run_id'], sid, row['ih']) if db is not None else {}
                    if skip_zero and has_zero_seeds(prov.get(seed_fields[sid])):
                        excluded += 1
                        continue
                    if groups:
                        tags = []
                        for cat, patterns in groups.items():
                            if any(pattern.search(row['title']) for pattern in patterns):
                                tags.append(cat)
                                if source.get('inventory_category_mode', 'all') == 'first':
                                    break
                        if tags:
                            row['tags'] = g._tags_for(tags, pub)
                        row['shard'] = next((policy['category_map'][t] for t in tags
                                             if t in policy['category_map']), policy['default'])
                    if add_ids:
                        ids = movie_tags(prov)
                        if ids:
                            row['tags'] = list(dict.fromkeys([*row.get('tags', []), *ids]))[:64]
                    if not p.SHARD_RE.fullmatch(row['shard']):
                        raise ValueError(f"Некорректный шард: {row['shard']!r}")
                    shards[row['shard']] += 1
                    data = (json.dumps({k: v for k, v in row.items() if k in whitelist},
                                       ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
                    if len(data) - 1 > p.MAX_LINE_BYTES:
                        raise ValueError('Строка каталога длиннее 64 KiB.')
                    size += len(data)
                    if size > p.MAX_IMPORT_BYTES:
                        raise ValueError('Каталог больше 256 MiB после разметки шардов.')
                    digest.update(data)
                    out.write(data)
            if not shards:
                raise ValueError(f'После фильтрации каталог пуст (0 сидов у {excluded:,} записей); публикация заблокирована.')
            draft.replace(folder / 'catalog.ndjson')
            meta = {'sha256': digest.hexdigest(), 'records': sum(shards.values()),
                    'bytes': size, 'shards': dict(shards), 'status': report['status'],
                    'fields': sorted(whitelist),
                    'zero_seeds_filtered': excluded if skip_zero else None,
                    'rejected': result.get('rejected', 0), 'conflicts': result.get('conflicts', 0)}
            save(ready, meta)
            summary(meta)
            if meta['status'] != 'complete':
                print(f"  ВНИМАНИЕ: {meta['status']}, отклонено {meta['rejected']:,}, конфликтов {meta['conflicts']:,}. Проверь {folder / 'run.json'}.")
    finally:
        config.unlink(missing_ok=True)


class Api(p.P2PlayApi):
    def request(self, method, path, *args, **kwargs):
        if path.startswith('/api/') and not path.startswith('/api/v1/'):
            path = '/api/v1/' + path[5:]
        return super().request(method, path, *args, **kwargs)


def publish(sid, folder, api):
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
        key = api.create_list(NAMES[sid], f'Каталог {NAMES[sid]}')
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
    selected = list(RUTRACKER_GROUPS) if args.source == 'rutracker' else (
        [args.source] if args.source else list(NAMES))
    if not profile.is_file():
        raise ValueError(f'Нет профиля: {profile}')
    root = args.work_dir or (Path.cwd() / 'work' / 'publish' if profile == DEFAULT_PROFILE
                             else profile.parent / f'{profile.stem}.publish')
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError('Другой запуск уже работает с этой папкой.') from None
        api = None
        if args.action == 'publish':
            if not any((root / sid / 'ready.json').is_file() for sid in selected):
                raise ValueError('Нет подготовленных каталогов. Сначала запусти prepare.')
            p.P2PlayApi.require_secure_transport(args.server, False)
            api = Api(args.server, timeout=300)
            api.login(args.username, getpass.getpass('Пароль P2Play: '))
        failed = False
        for sid in selected:
            folder = root / sid
            folder.mkdir(exist_ok=True)
            print(f'\n{NAMES[sid]}', flush=True)
            try:
                if args.action == 'prepare':
                    prepare(sid, folder, profile, args)
                else:
                    if not (folder / 'ready.json').is_file():
                        raise ValueError('Нет готового файла. Сначала запусти prepare для этого источника.')
                    publish(sid, folder, api)
            except (ValueError, KeyError, OSError, TypeError, p.PublisherError, g.GrabberError) as exc:
                print(f'  Не получилось: {exc}', file=sys.stderr, flush=True)
                if args.action == 'publish':
                    print('  Если запрос оборвался, проверь список на узле перед повтором.', file=sys.stderr)
                failed = True
        return int(failed)


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (ValueError, OSError, EOFError, p.PublisherError) as exc:
        sys.exit(f'publish-lists: {exc}')
