#!/usr/bin/env python3
"""Fill missing music tags and artwork without replacing existing identities."""
import argparse
import base64
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import unicodedata
from urllib.parse import urlparse
from urllib.request import urlopen

import mutagen
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3
from mutagen.mp4 import MP4, MP4Cover

BASE = Path(os.getenv('MUSIC_METADATA_STATE', str(Path(__file__).parent / 'state')))
BACKUP = BASE / 'tag-backups'
AUDIO = {'.mp3', '.flac', '.m4a', '.ogg', '.opus', '.wav', '.wma', '.aac'}
UNKNOWN = {'', '[unknown artist]', 'unknown artist', 'unknown', '[unknown album]'}


def normalized(text):
    return ' '.join(re.sub(r'[^\w]+', ' ', unicodedata.normalize('NFKC', text).casefold()).split())


def exact_match(candidate, artist, title, duration):
    return bool(artist and title and duration and candidate.get('duration')
                and normalized(candidate.get('artist', '')) == normalized(artist)
                and normalized(candidate.get('title', '')) == normalized(title)
                and abs(candidate['duration'] - duration) <= 3)


def cover_key(artist, title, duration):
    return hashlib.sha256(f'{artist}\0{title}\0{duration:.6f}'.encode()).hexdigest()


def unique_match(candidates, artist, title, duration):
    matches = {candidate.get('id'): candidate for candidate in candidates
               if candidate.get('id') and exact_match(candidate, artist, title, duration)}
    return next(iter(matches.values())) if len(matches) == 1 else None


def lookup_cover(artist, title, duration):
    cache = BASE / 'artwork-lookups'
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = cover_key(artist, title, duration)
    image = cache / (key + '.jpg')
    marker = cache / (key + '.json')
    if image.exists():
        return image
    if marker.exists() and time.time() - marker.stat().st_mtime < 86400:
        return None
    query = artist + ' ' + title
    code = 'import json,sys;from matcher import search_ytmusic;print(json.dumps(search_ytmusic(sys.argv[1])))'
    result = subprocess.run([sys.executable, '-c', code, query], cwd=Path(__file__).parent,
                            capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError('Artwork provider search failed')
    candidates = json.loads(result.stdout.strip().splitlines()[-1])
    candidate = unique_match(candidates, artist, title, duration)
    for candidate in [candidate] if candidate else []:
        url = candidate.get('thumbnail', '')
        host = urlparse(url).hostname or ''
        if not url.startswith('https://') or not any(host == h or host.endswith('.' + h) for h in ['googleusercontent.com', 'ytimg.com', 'ggpht.com']):
            continue
        with urlopen(url, timeout=15) as response:
            final_host = urlparse(response.url).hostname or ''
            if not any(final_host == h or final_host.endswith('.' + h) for h in ['googleusercontent.com', 'ytimg.com', 'ggpht.com']):
                continue
            data = response.read(5_000_001)
        if len(data) <= 5_000_000 and (data.startswith(b'\xff\xd8\xff') or data.startswith(b'\x89PNG\r\n\x1a\n')):
            image.write_bytes(data)
            marker.write_text(json.dumps({'matched': True, 'provider': 'YouTube Music', 'id': candidate.get('id')}))
            return image
    marker.write_text(json.dumps({'matched': False}))
    return None


def repair_library_covers(root, database):
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    counts = {'checked': 0, 'added': 0, 'unmatched': 0, 'deferred': 0}
    with sqlite3.connect(Path(database).as_uri() + '?mode=ro', uri=True) as db:
        rows = db.execute("SELECT path FROM media_file WHERE has_cover_art=0 AND missing=0").fetchall()
    root = Path(root).resolve()
    for (name,) in rows:
        file = (root / name).resolve()
        if not file.is_relative_to(root) or not file.is_file():
            continue
        try:
            raw = mutagen.File(file)
            if raw is None or has_cover(raw):
                continue
            easy = mutagen.File(file, easy=True)
            artist = (easy.get('artist') or [''])[0]
            title = (easy.get('title') or [''])[0]
            if artist.casefold() in UNKNOWN or not title:
                counts['unmatched'] += 1
                continue
            counts['checked'] += 1
            image = lookup_cover(artist, title, raw.info.length)
            if image:
                counts['added'] += bool(enrich(file, cover=image))
            else:
                counts['unmatched'] += 1
        except Exception as exc:
            counts['deferred'] += 1
            print(json.dumps({'artwork_error': type(exc).__name__}), flush=True)
    (BASE / 'artwork-last-run.json').write_text(json.dumps({**counts, 'completed_at': time.time()}))
    print(json.dumps({'artwork': counts}), flush=True)


def name_identity(name):
    text = Path(name).stem
    text = re.sub(r'\s*\(MP3[_ ]\d+K\)\s*$', '', text, flags=re.I)
    text = re.sub(r'\s*\[(?:tg-\d+|[\w-]{11})\]\s*$', '', text)
    text = re.sub(r'^\d{1,3}\s*[-.]\s*', '', text)
    if ' - ' not in text:
        return '', ''
    artist, title = (x.strip() for x in text.split(' - ', 1))
    if not artist or not title or len(artist) > 160 or artist.isdigit():
        return '', ''
    return artist, title


def has_cover(raw):
    tags = raw.tags
    if isinstance(tags, ID3):
        return bool(tags.getall('APIC'))
    if isinstance(raw, FLAC):
        return bool(raw.pictures)
    return bool(tags and (tags.get('covr') or tags.get('metadata_block_picture') or tags.get('coverart')))


def add_cover(raw, data):
    if not data or len(data) > 5_000_000:
        return False
    mime = 'image/jpeg' if data.startswith(b'\xff\xd8\xff') else 'image/png' if data.startswith(b'\x89PNG\r\n\x1a\n') else None
    if not mime or has_cover(raw):
        return False
    if raw.tags is None:
        raw.add_tags()
    if isinstance(raw.tags, ID3):
        raw.tags.add(APIC(encoding=3, mime=mime, type=3, desc='Source artwork', data=data))
    elif isinstance(raw, MP4):
        raw['covr'] = [MP4Cover(data, imageformat=MP4Cover.FORMAT_JPEG if mime == 'image/jpeg' else MP4Cover.FORMAT_PNG)]
    elif isinstance(raw, FLAC):
        picture = Picture(); picture.type = 3; picture.mime = mime; picture.data = data
        raw.add_picture(picture)
    elif raw.__class__.__name__ in {'OggOpus', 'OggVorbis', 'OggFLAC'}:
        picture = Picture(); picture.type = 3; picture.mime = mime; picture.data = data
        raw['metadata_block_picture'] = [base64.b64encode(picture.write()).decode('ascii')]
    else:
        return False
    raw.save()
    return True


def enrich(file, title='', artist='', cover=None):
    locks = BASE / 'locks'
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(str(Path(file).resolve()).encode()).hexdigest()
    with (locks / key).open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _enrich(file, title, artist, cover)


def _enrich(file, title='', artist='', cover=None):
    file = Path(file)
    easy = mutagen.File(file, easy=True)
    raw = mutagen.File(file)
    if easy is None or raw is None:
        raise ValueError('Unrecognized audio format')
    if easy.tags is None:
        easy.add_tags()
    old_artist = (easy.get('artist') or [''])[0]
    old_title = (easy.get('title') or [''])[0]
    named_artist, named_title = name_identity(file.name)
    changes = {}
    if old_artist.strip().lower() in UNKNOWN and (artist or named_artist):
        changes['artist'] = [artist or named_artist]
    if not old_title.strip():
        if title or named_title:
            changes['title'] = [title or named_title]
    elif named_artist and named_title and old_title.strip() in {file.stem, f'{named_artist} - {named_title}'}:
        if (changes.get('artist') or [old_artist])[0].casefold() == named_artist.casefold():
            changes['title'] = [named_title]
    image = Path(cover).read_bytes() if cover and not has_cover(raw) else None
    if not changes and not image:
        return False
    BACKUP.mkdir(parents=True, exist_ok=True, mode=0o700)
    key = hashlib.sha256(str(file.resolve()).encode()).hexdigest()
    backup = BACKUP / (key + '.json')
    if not backup.exists():
        snapshot = {'file': str(file), 'tags': {k: list(v) for k,v in easy.tags.items()}, 'had_cover': has_cover(raw), 'time': time.time()}
        with backup.open('x') as stream:
            os.chmod(backup, 0o600)
            json.dump(snapshot, stream, ensure_ascii=False)
    if changes:
        for key, value in changes.items():
            easy[key] = value
        easy.save()
    added = add_cover(mutagen.File(file), image) if image else False
    return bool(changes or added)


def library(root):
    BASE.mkdir(parents=True, exist_ok=True, mode=0o700)
    state_file = BASE / 'processed.json'
    state = json.loads(state_file.read_text()) if state_file.exists() else {}
    counts = {'checked': 0, 'changed': 0, 'failed': 0, 'cached': 0}
    for file in sorted(Path(root).rglob('*')):
        if not file.is_file() or file.suffix.lower() not in AUDIO:
            continue
        stat = file.stat()
        if time.time() - stat.st_mtime < 60:
            continue
        stamp = [stat.st_size, stat.st_mtime_ns]
        key = str(file.relative_to(root))
        if state.get(key) == stamp:
            counts['cached'] += 1
            continue
        counts['checked'] += 1
        try:
            counts['changed'] += bool(enrich(file))
            stat = file.stat(); state[key] = [stat.st_size, stat.st_mtime_ns]
        except Exception as exc:
            counts['failed'] += 1
            print(json.dumps({'file': key, 'error': type(exc).__name__}), flush=True)
    temp = state_file.with_suffix('.tmp')
    temp.write_text(json.dumps(state)); temp.replace(state_file)
    status = {**counts, 'completed_at': time.time()}
    (BASE / 'last-run.json').write_text(json.dumps(status))
    print(json.dumps(status), flush=True)
    return int(bool(counts['failed']))


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--file', type=Path)
    group.add_argument('--library', type=Path)
    group.add_argument('--repair-covers', type=Path, metavar='MUSIC_ROOT')
    parser.add_argument('--title', default='')
    parser.add_argument('--artist', default='')
    parser.add_argument('--cover', type=Path)
    parser.add_argument('--database', type=Path)
    args = parser.parse_args()
    if args.library:
        result = library(args.library)
        if args.database:
            repair_library_covers(args.library, args.database)
        return result
    if args.repair_covers:
        if not args.database:
            parser.error('--repair-covers requires --database')
        repair_library_covers(args.repair_covers, args.database)
        return 0
    print(json.dumps({'changed': enrich(args.file, args.title, args.artist, args.cover)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
