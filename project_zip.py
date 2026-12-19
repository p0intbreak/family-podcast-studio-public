"""Portable snapshots. Never extract paths or open a database from an upload."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import wave
import zipfile

from engine import BASE, Studio, project_lock, retryable, parse
from episode import Track
import hosted
import script_edits

MB = 1024**2
LIMIT = 200
CLIP = r'[0-9a-f]{64}(?:-r[1-9][0-9]{0,8})?'


def require(ok):
    if not ok:
        raise ValueError('Некорректный архив проекта или превышен лимит.')


def jobs(studio):
    with closing(studio.connect()) as db:
        rows = db.execute('SELECT id,state,request_id,error FROM jobs')
        return [[k, state, rid, retryable(dict(state=state, request_id=rid, error=error))]
                for k, state, rid, error in rows]


def restore_jobs(studio, records):
    seen = set()
    with closing(studio.connect()) as db, db:
        for k, state, rid, failed in records:
            require(re.fullmatch(CLIP + r'(?::[12])?', k) and k not in seen)
            seen.add(k)
            require(state in ('failed', 'submitted', 'completed', 'submitting'))
            require(rid is None or re.fullmatch(r'[A-Za-z0-9_-]{1,128}', rid))
            require(rid or state in ('failed', 'submitting'))
            require(type(failed) is bool and (not failed or (rid and state == 'failed')))
            base = f'{BASE}/requests/{rid}'
            db.execute('INSERT INTO jobs VALUES (?,?,?,?,?,?)',
                       (k, state, rid, base+'/status' if rid else None,
                        base+'/result' if rid else None, 'failed:' if failed else None))
        for k in seen:
            if ':' in k:
                require(k.split(':')[0] in seen and (not k.endswith(':2') or k[:-1]+'1' in seen))


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).encode()


def pack(root, files, current=None):
    require(1 <= len(files) <= 24)
    out = BytesIO()
    index = []
    total = 0
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for i, (filename, data) in enumerate(files.items()):
            name = hosted.csv_name(filename)
            folder = Path(root) / f'{Path(name).stem}_{sha256(data).hexdigest()[:10]}'
            with project_lock(folder):
                track = Track(Path(root), name, data)
                meta = dict(name=name, settings=current or track.settings,
                            edits=script_edits.load(folder, track.source), revisions=track.revs,
                            jobs=jobs(track.studio), hashes={})
                index.append(meta)
                for path in [None, *sorted(track.studio.wav.glob('*.wav'))]:
                    key = 'source.csv' if path is None else path.name
                    if path is not None and not re.fullmatch(CLIP+r'\.wav', key):
                        continue
                    size = len(data) if path is None else path.stat().st_size
                    total += size
                    require(total <= 512*MB and size <= (4 if path is None else 64)*MB)
                    raw = data if path is None else path.read_bytes()
                    meta['hashes'][key] = sha256(raw).hexdigest()
                    z.writestr(f'{i}/{key}', raw)
                    require(out.tell() <= LIMIT*MB)
                # MP3s are downloadable exports only. Never feed uploaded mixes to FFmpeg.
                for path in folder.glob('*.mp3'):
                    if re.fullmatch(re.escape(track.name)+r'_[0-9a-f]{10}\.mp3', path.name):
                        total += path.stat().st_size
                        require(total <= 512*MB)
                        z.write(path, f'{i}/exports/{path.name}', compress_type=zipfile.ZIP_STORED)
                        require(out.tell() <= LIMIT*MB)
        manifest = encode(dict(version=1, tracks=index))
        require(len(manifest) <= 16*MB and len(z.filelist) < 5000)
        z.writestr('project.json', manifest)
    require(out.tell() <= LIMIT*MB)
    return out.getvalue()


def check_audio(raw):
    with wave.open(BytesIO(raw)) as w:
        rate, frames = w.getframerate(), w.getnframes()
        width = w.getsampwidth()*w.getnchannels()
        require(w.getnchannels() <= 2 and 8000 <= rate <= 96000 and 0 < frames <= rate*600)
        require(len(w.readframes(frames)) == frames*width)


def unpack(stream, root, public):
    """Caller owns an empty staging directory and only activates it on success."""
    scripts = root/'scripts'
    scripts.mkdir()
    with zipfile.ZipFile(stream) as z:
        names = set(z.namelist())
        require(len(names) == len(z.filelist) <= 5000)
        require(sum(p.file_size for p in z.filelist) <= 528*MB)
        require(all(p.compress_type in (0, 8) and not p.flag_bits & 1 for p in z.filelist))
        require(z.getinfo('project.json').file_size <= 16*MB)
        manifest = json.loads(z.read('project.json'))
        names.remove('project.json')
        tracks = manifest['tracks']
        require(manifest['version'] == 1 and 1 <= len(tracks) <= 24)
        used = set()
        for i, meta in enumerate(tracks):
            name = hosted.csv_name(meta['name'])
            require(name.casefold() not in used and not re.match(
                r'(?i)^(con|prn|aux|nul|com\d|lpt\d) *\.', name))
            used.add(name.casefold())

            def read(key, limit):
                member = f'{i}/{key}'
                names.remove(member)
                require(z.getinfo(member).file_size <= limit*MB)
                raw = z.read(member)
                require(sha256(raw).hexdigest() == meta['hashes'][key])
                return raw

            data = read('source.csv', 4)
            if public:
                hosted.check_rows(parse(data))
            (scripts/name).write_bytes(data)
            folder = root/f'{Path(name).stem}_{sha256(data).hexdigest()[:10]}'
            studio = Studio(folder)
            for field in ('settings', 'edits', 'revisions'):
                (folder/(field+'.json')).write_bytes(encode(meta[field]))
            track = Track(root, name, data)
            require(all(k in {str(j) for j in track.paths} and v < 10**9
                        for k, v in track.revs.items()))
            if public:
                hosted.check_rows(track.rows)
            restore_jobs(studio, meta['jobs'])
            for key in meta['hashes']:
                if key != 'source.csv':
                    require(re.fullmatch(CLIP+r'\.wav', key))
                    raw = read(key, 64)
                    check_audio(raw)
                    (studio.wav/key).write_bytes(raw)
            for member in list(names):
                if re.fullmatch(f'{i}/exports/'+re.escape(track.name)+r'_[0-9a-f]{10}\.mp3', member):
                    names.remove(member)
        require(not names)
    return len(tracks)
