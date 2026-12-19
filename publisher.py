"""Local export; never uploads or changes original audio."""
from pathlib import Path
import subprocess
import tempfile
import os
import json
import re
import hashlib
import sqlite3
from contextlib import closing

def export_mp3(source, destination, title, album, artist, track, description="", cover=None):
    source, destination = Path(source), Path(destination)
    if source.resolve()==destination.resolve():
        raise ValueError("Source and destination must differ")
    if not source.is_file():raise FileNotFoundError(source)
    destination.parent.mkdir(parents=True,exist_ok=True)
    fd,tmp=tempfile.mkstemp(suffix=".mp3",dir=destination.parent)
    os.close(fd)
    try:
        cmd=["ffmpeg","-hide_banner","-loglevel","error","-y","-i",str(source)]
        if cover:
            cmd+=["-i",str(cover),"-map","0:a:0","-map","1:v:0","-c:v","mjpeg","-disposition:v:0","attached_pic"]
        else:cmd+=["-map","0:a:0"]
        cmd+=["-c:a","copy","-id3v2_version","3","-metadata","title="+title,
              "-metadata","album="+album,"-metadata","artist="+artist,
              "-metadata","track="+str(track),"-metadata","comment="+description,
              tmp]
        subprocess.run(cmd,check=True)
        if destination.exists():raise FileExistsError(destination)
        # Exclusive creation prevents accidental replacement.
        import shutil
        with open(tmp,"rb") as src, destination.open("xb") as dst:
            shutil.copyfileobj(src,dst)
        return destination
    finally:
        Path(tmp).unlink(missing_ok=True)

# Stable positions across partial exports, regardless of which tracks are ready.

def catalog_file(filename, default):
    path = Path(__file__).with_name(filename)
    return json.loads(path.read_text(encoding='utf-8')) if path.is_file() else default


SEASON = catalog_file('season.json', [])
CATALOG = catalog_file('album.json', {})
NUMBERS = {name: n for n, name in enumerate(SEASON, 1)}
ALBUM = CATALOG.get('ALBUM', 'Family Podcast Studio')


def _sequence_key(name):
    # A route precedes its lettered excursions; sort 2 before 10.
    match = re.match(r'^(\d+)([a-z]?)(?:_|$)', name)
    prefix = (0, int(match[1]), match[2]) if match else (1, 0, '')
    return prefix, tuple(int(x) if x.isdigit() else x for x in re.split(r'(\d+)', name)), name


def season_numbers(root, filenames):
    """Allocate once per CSV stem, across all single and batch exports."""
    names = {Path(filename).stem for filename in filenames}
    base = {name.casefold(): number for name, number in NUMBERS.items()}
    keys = {name.casefold() for name in names}
    if not keys.issubset(base):
        folder = Path(root) / 'Publishing'
        folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(folder / 'numbering.sqlite', timeout=10)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS tracks (stem TEXT PRIMARY KEY, number INTEGER UNIQUE NOT NULL)')
            for stem, number in db.execute('SELECT stem, number FROM tracks'):
                if stem in base or number <= len(SEASON):
                    raise ValueError('Конфликт нумерации сезона')
                base[stem] = number
            next_number = max(base.values(), default=0) + 1
            for stem in sorted(keys - base.keys(), key=_sequence_key):
                db.execute('INSERT INTO tracks VALUES (?, ?)', (stem, next_number))
                base[stem] = next_number
                next_number += 1
    return {name: base[name.casefold()] for name in names}


def numbered_title(number, title):
    return f'{number:03d} — ' + re.sub(r'^\d{3,}\s+—\s+', '', title.strip())


def season_title(name, rows):
    routes = CATALOG.get('routes', {})
    prefix = name.split('_')[0]
    if name not in NUMBERS:
        return re.sub(r'_voices$', '', name).replace('_', ' ')
    if prefix in routes:
        return routes[prefix]
    chapter = rows[0].get('chapter') or ''
    return re.sub(r'^(?:\d+[A-Z]\s*[·•]\s*)?\d+\.\d*\s+', '', chapter).strip() or name


def numbered_copy(source, name, rows, number, *, fragment=False):
    """Return a download name and an ID3-tagged copy, preserving the original mix."""
    title = numbered_title(number, season_title(name, rows))
    if fragment:
        title += ' · фрагмент ' + source.stem[-10:]
    filename = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '-', title)[:120]+'.mp3'
    info = source.stat()
    identity = (source.name, info.st_size, info.st_mtime_ns, title, ALBUM)
    cache = hashlib.sha256(repr(identity).encode()).hexdigest()[:20]
    dest = source.parent / 'numbered' / (cache+'.mp3')
    if not dest.exists():
        dest.parent.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=dest.parent) as td:
            copy = export_mp3(source, Path(td)/'track.mp3', title, ALBUM, 'Family Podcast Studio', number)
            copy.replace(dest)
    return filename, dest


def episode_label(group):
    match = re.fullmatch(r'(\d+)([A-I]?)', group.upper())
    if not match:
        raise ValueError('Ожидается номер выпуска с необязательной буквой A–I.')
    base, suffix = match.groups()
    number = int(base)*10 + (ord(suffix)-64 if suffix else 0)
    titles = CATALOG.get('titles', {})
    return number, f'{number:02d} — {titles.get(group, "Выпуск "+group)}'


def combine_episode(sources, destination, group):
    """Stream-copy compatible MP3 tracks in the supplied script order."""
    import shutil
    sources = list(map(Path, sources))
    if not sources or not all(p.is_file() for p in sources):
        raise ValueError('Для сборки нужны все MP3 выпуска.')
    number, title = episode_label(group)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as td:
        folder = Path(td)
        formats = set()
        entries = []
        for i, source in enumerate(sources):
            formats.add(subprocess.check_output([
                'ffprobe', '-v', 'error', '-select_streams', 'a:0', '-show_entries',
                'stream=codec_name,sample_rate,channels', '-of', 'csv', str(source)]).strip())
            # Only generated names enter the concat manifest.
            local = folder / f'{i}.mp3'
            try:
                os.link(source, local)
            except OSError:
                shutil.copyfile(source, local)
            entries.append(f"file '{local.name}'")
        if len(formats) != 1 or not next(iter(formats)).startswith(b'stream,mp3,'):
            raise ValueError('Соберите все треки в одном формате MP3 с одинаковым числом каналов и частотой.')
        manifest = folder / 'parts.txt'
        manifest.write_text('\n'.join(entries), encoding='ascii')
        output = folder / 'episode.mp3'
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'concat', '-safe', '1', '-i', manifest.name,
                        '-map', '0:a:0', '-c:a', 'copy', '-bsf:a', 'setts=pts=N*DURATION',
                        '-map_metadata', '-1', '-id3v2_version', '3',
                        '-metadata', 'title='+title, '-metadata', 'album='+ALBUM,
                        '-metadata', 'artist=Family Podcast Studio', '-metadata', f'track={number}',
                        output.name], cwd=folder, check=True)
        if destination.exists():
            raise FileExistsError(destination)
        output.rename(destination)
    return destination
