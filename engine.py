import stereo_mix
from decimal import Decimal
from threading import Lock
from contextlib import closing, contextmanager
import csv, hashlib, io, json, os, re, sqlite3, time, math, random, wave, array, subprocess
from pathlib import Path
import requests
from pydub import AudioSegment, effects
from pydub.generators import Sine, WhiteNoise

BASE='https://model-api.runcomfy.net/v1'
VOICES={'Алексей':'Lucian - Conversational & Easygoing','Алиса':'Cecily - Warm & Friendly'}
RATE = Decimal('0.0000135')


def spoken_text(row):
    return row.get('_pronunciation') or {'新年快乐!': 'Синь нянь куай лэ!'}.get(row['text'], row['text'])


def estimate(row):
    return len(spoken_text(row)) * RATE


class Budget:
    """One explicit approval, shared by every worker in a batch."""
    def __init__(self, dollars, attempts=1):
        self.limit = Decimal(str(dollars))
        if not self.limit.is_finite() or self.limit < 0 or attempts not in (1, 2, 3):
            raise ValueError('Недопустимый бюджет или число попыток')
        self.attempts = attempts
        self.reserved = Decimal(0)
        self.lock = Lock()
        self.stopped = False

    def can_afford(self, row):
        with self.lock:
            return not self.stopped and self.reserved + estimate(row) <= self.limit

    def reserve(self, row):
        with self.lock:
            if self.stopped:
                raise RuntimeError('Отправка остановлена из-за ошибки доступа или квоты.')
            amount = estimate(row)
            if self.reserved + amount > self.limit:
                raise RuntimeError('Недостаточно бюджета для следующего запроса.')
            self.reserved += amount

    def stop(self):
        with self.lock:
            self.stopped = True


class ConfirmedFailure(RuntimeError):
    pass


def retryable(job):
    if not job or job['state'] != 'failed' or not job['request_id']:
        return False
    return (job['error'] or '').startswith(('failed:', 'status=failed;'))


BACKGROUNDS = {'none': 'Без фона', 'train': 'Поезд', 'snow': 'Зимний ветер',
               'summer': 'Лето · шелест листвы'}


def parse(data):
    rows=list(csv.DictReader(io.StringIO(data.decode('utf-8-sig'))))
    if not rows or not {'type','speaker','text','chapter'} <= rows[0].keys(): raise ValueError('Нужны столбцы type,speaker,text,chapter')
    background = 'none'
    for number, r in enumerate(rows, 1):
        background = (r.get('background') or '').strip().lower() or background
        if background not in BACKGROUNDS:
            raise ValueError(f'Строка {number}: background должен быть none, train, snow или summer')
        r.pop('_pronunciation', None)
        r['background'] = background
        if r['type'] not in ('speech','cue') or not r['text'].strip(): raise ValueError('Некорректная строка CSV')
        if r['type']=='speech' and (not r['speaker'].strip() or len(r['text'])>5000): raise ValueError('Реплика: нужен ведущий и не более 5000 символов')
    return rows

def fingerprint(row,voices,boost):
    # Preserve the legacy key for the built-in phonetic substitution.
    text = spoken_text(row)
    if text == spoken_text({'text': row['text']}):
        text = row['text']
    elif text == '新年快乐!':
        text = ['literal', text]
    return hashlib.sha256(json.dumps([text,voices[row['speaker']],boost,'auto'],ensure_ascii=False).encode()).hexdigest()

def get_with_retry(url, headers, attempts=3):
    """Retry reads only. A POST may already have incurred a charge."""
    for attempt in range(attempts):
        try:
            response=requests.get(url,headers=headers,timeout=(10,90))
            if response.status_code not in (429,500,502,503,504) or attempt==attempts-1:
                return response
        except (requests.Timeout,requests.ConnectionError):
            if attempt==attempts-1:raise
        time.sleep(2**attempt)
    raise RuntimeError('Read retry exhausted')

def job_state(studio, path):
    if path.exists():return 'ready'
    job=studio.job(path.stem)
    return job['state'] if job else 'new'

class ProjectBusy(RuntimeError):
    pass


@contextmanager
def project_lock(root):
    # Independent database so worker threads can still commit job progress.
    # SQLite releases the reservation even if the owner process crashes.
    with closing(sqlite3.connect(root / 'lock.sqlite', timeout=0)) as db:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                raise
            raise ProjectBusy('Проект занят в другом окне. Дождитесь окончания операции и обновите страницу.') from exc
        yield


@contextmanager
def atomic_output(target):
    partial = target.with_name(target.stem + '.part' + target.suffix)
    try:
        yield partial
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


class Studio:
    def __init__(self,root):
        self.root=Path(root);self.root.mkdir(parents=True,exist_ok=True)
        self.wav=self.root/'voices';self.wav.mkdir(exist_ok=True)
        self.db=self.root/'progress.sqlite'
        with closing(self.connect()) as c, c:c.execute('CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, state TEXT, request_id TEXT, status_url TEXT, result_url TEXT, error TEXT)')
    def connect(self):return sqlite3.connect(self.db,timeout=30)
    def job(self,k):
        with closing(self.connect()) as c, c:
            c.row_factory=sqlite3.Row; r=c.execute('SELECT * FROM jobs WHERE id=?',(k,)).fetchone();return dict(r) if r else None
    def set(self,k,state,request_id=None,status_url=None,result_url=None,error=None):
        with closing(self.connect()) as c, c:c.execute('INSERT OR REPLACE INTO jobs VALUES (?,?,?,?,?,?)',(k,state,request_id,status_url,result_url,error))
    def path(self,k):return self.wav/(k+'.wav')
    def attempts_used(self, k):
        # Archived jobs use a namespace outside all valid WAV fingerprints.
        with closing(self.connect()) as c:
            return c.execute('SELECT count(*) FROM jobs WHERE id IN (?,?,?)',
                             (k, k+':1', k+':2')).fetchone()[0]

    def _claim(self, k, previous, row, budget):
        with closing(self.connect()) as c, c:
            c.execute('BEGIN IMMEDIATE')
            c.row_factory = sqlite3.Row
            current = c.execute('SELECT * FROM jobs WHERE id=?', (k,)).fetchone()
            if (dict(current) if current else None) != previous:
                raise RuntimeError('Состояние запроса изменилось. Обновите страницу.')
            if previous:
                used = self.attempts_used(k)
                if not retryable(previous) or used >= budget.attempts or used >= 3:
                    raise RuntimeError('Повтор не разрешён.')
                c.execute('UPDATE jobs SET id=? WHERE id=?', (f'{k}:{used}', k))
            budget.reserve(row)
            c.execute("INSERT INTO jobs(id,state) VALUES (?, 'submitting')", (k,))

    def generate(self, row, voices, boost, key, revision=0, *, budget=None):
        k=fingerprint(row,voices,boost)+(f'-r{revision}' if revision else '')
        budget = budget or Budget(0)
        while True:
            try:
                return self._attempt(k, row, voices, boost, key, budget)
            except ConfirmedFailure:
                if self.attempts_used(k) >= budget.attempts:
                    raise
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code in (401, 402, 403, 429):
                    budget.stop()
                raise

    def _attempt(self, k, row, voices, boost, key, budget):
        p=self.path(k)
        if p.exists():return p
        j=self.job(k); h={'Authorization':'Bearer '+key}
        if j and j['state']=='submitting':raise RuntimeError('Неясный результат отправки: проверьте историю RunComfy; автоматический повтор заблокирован.')
        if not j or j['state'] == 'failed':
            if j:
                used = self.attempts_used(k)
                if not retryable(j) or used >= budget.attempts:
                    raise RuntimeError('Запрос завершился ошибкой: '+str(j['error']))
                if not budget.can_afford(row):
                    raise RuntimeError('Платный повтор не выполнен. Проверьте бюджет и доступ к сервису.')
                time.sleep(2**used)
            self._claim(k, j, row, budget)
            payload = {'text': spoken_text(row), 'voice_id': voices[row['speaker']],
                       'language': 'auto', 'expressiveness_boost': boost}
            res = requests.post(BASE+'/models/heygen/heygen-voice/text-to-audio',
                                headers=h, json=payload, timeout=60, allow_redirects=False)
            if 400 <= res.status_code < 500 and res.status_code != 408:
                self.set(k, 'failed', error=f'HTTP {res.status_code}')
            res.raise_for_status()
            if not 200 <= res.status_code < 300:
                raise RuntimeError('Неясный результат отправки. Проверьте историю RunComfy.')
            d = res.json()
            if not all(d.get(field) for field in ('request_id', 'status_url', 'result_url')):
                raise RuntimeError('Неполный ответ. Проверьте историю RunComfy.')
            self.set(k,'submitted',d['request_id'],d['status_url'],d['result_url'])
            j = self.job(k)
        start=time.monotonic()
        while time.monotonic()-start<600:
            s=get_with_retry(j['status_url'],h);s.raise_for_status();status_data=s.json();state=status_data['status']
            if state=='completed':break
            if state in ('failed','cancelled','canceled','error'):
                detail=state+': '+str(status_data.get('error','не указана'))[:800]
                self.set(k,'failed',j['request_id'],j['status_url'],j['result_url'],detail)
                if state == 'failed':
                    raise ConfirmedFailure(detail)
                raise RuntimeError(detail)
            time.sleep(2)
        else:raise TimeoutError('Запрос сохранён; повторный запуск продолжит проверку статуса.')
        # Status may become completed before the result is available.
        # Resume the saved request; never submit a new paid request here.
        deadline=time.monotonic()+120
        detail='нет audio в результате'
        while time.monotonic()<deadline:
            r=get_with_retry(j['result_url'],h)
            if r.status_code not in (202,404,429,500,502,503,504):
                r.raise_for_status()
                try:
                    d=r.json()
                except ValueError:
                    d={}
                if not isinstance(d,dict):d={}
                output=d.get('output')
                if not isinstance(output,dict):output={}
                url=output.get('audio')
                if not url:
                    audios=output.get('audios')
                    if isinstance(audios,list) and audios:
                        item=audios[0]
                        url=item if isinstance(item,str) else item.get('url') if isinstance(item,dict) else None
                if isinstance(url,str) and url.startswith(('https://','http://')):break
                detail='status='+str(d.get('status','unknown'))+'; поля ответа: '+', '.join(d.keys())
                if d.get('status') in ('failed','cancelled','canceled','error'):
                    detail += '; ошибка: '+str(d.get('error','не указана'))[:800]
                    self.set(k,'failed',j['request_id'],j['status_url'],j['result_url'],detail)
                    if d['status'] == 'failed':
                        raise ConfirmedFailure(detail)
                    raise RuntimeError('RunComfy: '+detail+'; сохранённый запрос '+str(j['request_id']))
            else:
                detail='HTTP '+str(r.status_code)
            time.sleep(3)
        else:
            raise RuntimeError('Аудио пока недоступно: '+detail+'; запрос '+str(j['request_id'])+' сохранён. Продолжение не создаст новый запрос.')
        for attempt in range(3):
            try:
                with atomic_output(p) as tmp:
                    with requests.get(url, stream=True, timeout=(10, 90)) as response:
                        if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                            time.sleep(2**attempt)
                            continue
                        response.raise_for_status()
                        with tmp.open('wb') as f:
                            for chunk in response.iter_content(65536):
                                f.write(chunk)
                    with tmp.open('rb') as audio:
                        AudioSegment.from_file(audio, format='wav')
                break
            except (requests.Timeout, requests.ConnectionError, requests.exceptions.ChunkedEncodingError):
                if attempt == 2:
                    raise RuntimeError('Скачивание WAV прервано. Продолжите сохранённый запрос.') from None
                time.sleep(2**attempt)
            except requests.RequestException as exc:
                code = exc.response.status_code if exc.response is not None else '—'
                raise RuntimeError(f'Ошибка загрузки WAV (HTTP {code}).') from None
        self.set(k,'completed',j['request_id'],j['status_url'],j['result_url']);return p

def silence(ms):return AudioSegment.silent(duration=ms,frame_rate=44100).set_channels(1).set_sample_width(2)
def standard(a):return a.set_frame_rate(44100).set_channels(1).set_sample_width(2)
def atmosphere(kind,ms):
    if not ms or kind == 'none':
        return silence(ms)
    if kind == 'summer':
        # A soft, slowly varying band of noise to suggest rustling leaves.
        leaves = WhiteNoise().to_audio_segment(duration=ms).high_pass_filter(650).low_pass_filter(3600)
        parts = []
        gain = -42
        for start in range(0, ms, 850):
            part = leaves[start:start+850]
            end_gain = random.uniform(-46, -38)
            parts.append(part.fade(from_gain=gain, to_gain=end_gain, start=0, duration=len(part)).raw_data)
            gain = end_gain
        return standard(AudioSegment(data=b''.join(parts), sample_width=leaves.sample_width,
                                     frame_rate=leaves.frame_rate, channels=leaves.channels))
    n=WhiteNoise().to_audio_segment(duration=ms).low_pass_filter(260 if kind=='train' else 900).high_pass_filter(40).apply_gain(-31 if kind=='train' else -34)
    if kind=='train':n=n.overlay(Sine(57).to_audio_segment(duration=ms).apply_gain(-38))
    return standard(n)
def theme(ms, japan=False):
    notes=[293.66,349.23,392,440,523.25] if japan else [261.63,293.66,329.63,392,440]
    a=silence(ms)
    for i,t in enumerate(range(0,ms,550)):
        f=notes[[0,2,4,3,1,2,0,3][i%8]]
        d=min(950,ms-t)
        tone=Sine(f).to_audio_segment(duration=d).apply_gain(-22).overlay(Sine(f*2).to_audio_segment(duration=d).apply_gain(-34)).fade_in(35).fade_out(min(450,d//2))
        a=a.overlay(standard(tone),position=t)
    return a.fade_in(min(500,ms//3)).fade_out(min(1000,ms//3))
def cue_length(text):
    m=re.search(r'(\d+(?:[.,]\d+)?)\s*(сек|мин)',text.lower())
    if m:return int(float(m[1].replace(',','.'))*(60000 if m[2]=='мин' else 1000))
    return 6500 if any(x in text.lower() for x in ('музык','застав')) else 3000

def background_for(row, mode):
    if mode == 'script':
        return row.get('background', 'none')
    if mode is True or mode == 'legacy':
        winter = any(x in row['chapter'].lower() for x in ('снег','метел','зим'))
        return 'snow' if row['type'] == 'speech' and winter else 'train'
    return mode or 'none'


def assemble(rows, paths, out, background='script', music=True, japan=False,
             gap=250, extra_effects=True, mix=None, speakers=None):
    mixer = stereo_mix.Mixer(stereo_mix.DEFAULTS if mix is None else mix)
    speakers = speakers or list(dict.fromkeys(r['speaker'] for r in rows if r['type'] == 'speech'))
    pans = {name: (0 if len(speakers) == 1 else (-0.12 if i % 2 == 0 else 0.12))
            for i, name in enumerate(speakers)}
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix('.mix.wav')
    with wave.open(str(tmp), 'wb') as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        audible = False

        def write(clip, track, kind, next_speech, final, pan=0):
            nonlocal audible
            front = mixer.foreground(clip, track, pan)
            bed = atmosphere(kind, len(clip) + mixer.values['fade'] + 2)
            pcm = mixer.mix(front, bed, track == 'speech', next_speech, final)
            audible = audible or pcm.count(0) != len(pcm)
            w.writeframes(pcm)

        for i, r in enumerate(rows):
            kind = background_for(r, background)
            final = i == len(rows)-1
            following = not final and rows[i+1]['type'] == 'speech'
            if r['type'] == 'speech':
                if i not in paths:
                    raise ValueError(f'Нет аудио для строки {i+1}')
                with Path(paths[i]).open('rb') as clip:
                    a = standard(AudioSegment.from_file(clip, format='wav'))
                a = effects.normalize(a, headroom=3)
                if a.dBFS != float('-inf'):
                    a = a.apply_gain(min(-18-a.dBFS, 0))
                write(a, 'speech', kind, following and not gap, final and not gap, pans[r['speaker']])
                if gap:
                    pause = 'train' if background is True or background == 'legacy' else kind
                    write(silence(gap), 'effects', pause, following, final)
            else:
                t = r['text'].lower()
                ms = min(cue_length(t), 180000)
                if music and ('музык' in t or 'застав' in t):
                    write(theme(ms, japan), 'music', kind, following, final)
                elif extra_effects and ('метел' in t or 'ветер' in t):
                    write(atmosphere('snow', ms).apply_gain(6), 'effects', kind, following, final)
                else:
                    write(silence(ms), 'effects', kind, following, final)
    # Loudness normalization has no finite gain for a completely silent mix.
    audio_filter = 'loudnorm=I=-16:TP=-1.5:LRA=11' if audible else 'anull'
    with atomic_output(out) as staged:
        subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-y','-i',str(tmp),'-af',audio_filter,'-ar','44100','-ac','2','-codec:a','libmp3lame','-b:a','192k',str(staged)],check=True)
    tmp.unlink();return out
