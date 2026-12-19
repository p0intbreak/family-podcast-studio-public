"""Sequential episode production using the same project files as the single-track UI."""
from contextlib import ExitStack
from dataclasses import dataclass
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import zipfile

from publisher import numbered_copy, season_numbers
import project_settings
import script_edits
from engine import (Studio, assemble, atomic_output, estimate, fingerprint, job_state,
                    parse, project_lock, retryable)


def track_parts(filename):
    """Keep the episode letter and the track number's leading zeroes."""
    match = re.match(r'^(\d+[A-Za-z])(?=_|$)(?:_(\d+)(?=_|$))?', Path(filename).stem)
    return (match[1].upper(), match[2]) if match else ('Без префикса', None)


def group_name(filename):
    return track_parts(filename)[0]


def track_order(filename):
    group, number = track_parts(filename)
    return group, number is None, int(number or 0), filename.casefold()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


def mix_file(root, name, lines, voices, boost, revs, bg, music, fx, gap, mix, speakers, changed):
    mode = {'legacy': True, 'none': False}.get(bg, bg)
    plan = [lines, voices, boost, revs, mode, music, fx, gap, 'stereo-v1', mix, speakers]
    if changed:
        plan.append(changed)
    return root / f'{name}_{digest(plan)[:10]}.mp3'


class Track:
    def __init__(self, root, filename, data):
        self.name = Path(filename).stem
        if not self.name or any(c in self.name for c in '/\\:'):
            raise ValueError('Недопустимое имя файла')
        self.source = parse(data)
        folder = root / f'{self.name}_{hashlib.sha256(data).hexdigest()[:10]}'
        self.studio = Studio(folder)
        self.speakers = list(dict.fromkeys(r['speaker'] for r in self.source if r['type'] == 'speech'))
        self.settings = s = project_settings.load(folder, self.speakers)
        self.voices = dict(zip(self.speakers, s['voices']))
        self.rows = script_edits.apply(self.source, script_edits.load(folder, self.source))
        revfile = folder / 'revisions.json'
        self.revs = json.loads(revfile.read_text()) if revfile.exists() else {}
        if not isinstance(self.revs, dict) or any(type(v) != int or v < 0 for v in self.revs.values()):
            raise ValueError('Некорректные ревизии')
        self.paths = {}
        changed = {}
        for i, row in enumerate(self.rows):
            if row['type'] != 'speech':
                continue
            rev = self.revs.get(str(i), 0)
            k = fingerprint(row, self.voices, s['boost'])
            self.paths[i] = self.studio.path(k + (f'-r{rev}' if rev else ''))
            if k != fingerprint(self.source[i], self.voices, s['boost']):
                changed[i] = self.paths[i].stem
        self.out = mix_file(folder, self.name, list(range(len(self.rows))), self.voices,
                            s['boost'], self.revs, s['bg'], s['music'], s['fx'], s['gap'],
                            s['mix'], self.speakers, changed)

    def render(self):
        s = self.settings
        assemble(self.rows, self.paths, self.out, s['bg'], s['music'], not self.name.startswith('01'),
                 s['gap'], s['fx'], mix=s['mix'], speakers=self.speakers)


@dataclass
class Clip:
    track: Track
    index: int
    path: Path
    state: str
    used: int
    confirmed: bool

    def remaining(self, attempts):
        if self.state in ('new', 'submitted', 'completed') or self.confirmed:
            return max(0, attempts - self.used)
        return 0

    @property
    def row(self):
        return self.track.rows[self.index]


class Plan:
    def __init__(self, root, files):
        self.root, self.files = root, files
        self.tracks = [Track(root, name, data) for name, data in
                       sorted(files.items(), key=lambda pair: track_order(pair[0]))]
        self.owners = {}
        self.ids = {}
        snapshot = []
        priority = {'ready': 0, 'completed': 1, 'submitted': 2, 'submitting': 3,
                    'failed': 4, 'new': 5}
        for t in self.tracks:
            snapshot.append((str(t.out.resolve()), t.out.exists()))
            for i, path in t.paths.items():
                if t.out.is_file() and not path.exists():
                    continue
                # Explicit revisions remain private to their original project.
                identity = str(path) if t.revs.get(str(i)) else path.stem
                self.ids[path] = identity
                state = job_state(t.studio, path)
                used = t.studio.attempts_used(path.stem) if state not in ('ready','new') else 0
                confirmed = state == 'failed' and retryable(t.studio.job(path.stem))
                snapshot.append((str(path), state, used, confirmed))
                old = self.owners.get(identity)
                if old is None or priority[state] < priority[old.state]:
                    self.owners[identity] = Clip(t, i, path, state, used, confirmed)
        self.token = digest(snapshot)
        self.cost = sum((estimate(c.row) for c in self.owners.values() if c.state == 'new'), Decimal(0))

    def maximum(self, attempts):
        return sum((estimate(c.row)*c.remaining(attempts) for c in self.owners.values()), Decimal(0))

    def run(self, key, budget, progress):
        errors = []
        attempted = set()
        total = sum(len(t.paths)+1 for t in self.tracks)
        done = 0
        with ExitStack() as locks:
            for t in self.tracks:
                locks.enter_context(project_lock(t.studio.root))
            if Plan(self.root, self.files).token != self.token:
                raise ValueError('План изменился')
            for number, t in enumerate(self.tracks, 1):
                if t.out.is_file():
                    done += len(t.paths)+1
                    progress(done/total, f'{t.name} · MP3 готов')
                    continue
                for i, path in t.paths.items():
                    identity = self.ids[path]
                    c = self.owners[identity]
                    try:
                        if not path.exists() and not c.path.exists() and identity not in attempted:
                            attempted.add(identity)
                            resume = c.state in ('submitted', 'completed')
                            allowed = c.remaining(budget.attempts) and budget.can_afford(c.row)
                            if key and not budget.stopped and (resume or allowed):
                                c.track.studio.generate(c.row, c.track.voices, c.track.settings['boost'],
                                                        key, c.track.revs.get(str(c.index), 0), budget=budget)
                        if not path.exists() and c.path.exists():
                            with atomic_output(path) as tmp:
                                shutil.copyfile(c.path, tmp)
                    except Exception:
                        # Provider errors can contain signed URLs. Report only local state.
                        errors.append(f'{t.name} · №{i+1}: ошибка получения аудио')
                    done += 1
                    progress(done/total, f'{t.name} · строка {i+1}')
                missing = [str(i+1) for i, p in t.paths.items() if not p.exists()]
                if missing:
                    errors.append(f'{t.name} · нет WAV: ' + ', '.join(missing))
                elif not t.out.exists():
                    try:
                        t.render()
                    except Exception:
                        errors.append(f'{t.name} · сбой монтажа. Проверьте WAV и FFmpeg.')
                done += 1
                progress(done/total, f'{t.name} · обработано треков {number}/{len(self.tracks)}')
        return errors

    def archive(self, catalog=()):
        numbers = season_numbers(self.root, [*catalog, *self.files])
        result = io.BytesIO()
        with zipfile.ZipFile(result, 'w') as archive:
            for t in sorted(self.tracks, key=lambda track: numbers[track.name]):
                if t.out.is_file():
                    filename, tagged = numbered_copy(t.out, t.name, t.rows, numbers[t.name])
                    archive.write(tagged, filename)
        return result.getvalue()
