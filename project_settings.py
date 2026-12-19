"""Local audio settings. Speaker order is fixed by the project's CSV hash."""
import json
import stereo_mix

from engine import BACKGROUNDS, VOICES, atomic_output, project_lock

MODES = {'script': 'Из сценария', **BACKGROUNDS, 'legacy': 'Поезд и зима · старый монтаж'}

CHOICES = ['Lucian - Conversational & Easygoing','Cecily - Warm & Friendly','Nadine - Calm & Gentle','Vincent - Thoughtful & Clear','Jonah - Clear & Professional','Elowen - Warm & Soothing','Hugh - Firm & Measured','Noelle - Warm & Soothing']


def defaults(speakers):
    return dict(version=3, mix=stereo_mix.DEFAULTS.copy(), boost=0.8, workers=2, bg='script', music=True, fx=True,
                gap=250, voices=[VOICES.get(name, CHOICES[0]) for name in speakers])


def validate(data, speakers):
    if not isinstance(data, dict) or data.keys() != defaults(speakers).keys():
        raise ValueError('Неверные поля настроек')
    if not (type(data['version']) is int and data['version'] == 3 and stereo_mix.validate(data['mix'])
            and type(data['boost']) is float and 0 <= data['boost'] <= 1
            and abs(data['boost'] - round(data['boost'], 1)) < 1e-10
            and type(data['workers']) is int and 1 <= data['workers'] <= 5
            and type(data['gap']) is int and data['gap'] in range(0, 801, 50)
            and isinstance(data['bg'], str) and data['bg'] in MODES
            and all(type(data[k]) is bool for k in ('music', 'fx'))
            and isinstance(data['voices'], list)
            and len(data['voices']) == len(speakers)
            and all(v in CHOICES for v in data['voices'])):
        raise ValueError('Недопустимые значения настроек')
    return data


def load(root, speakers):
    try:
        raw = (root / 'settings.json').read_text(encoding='utf-8')
    except FileNotFoundError:
        return defaults(speakers)
    data = json.loads(raw)
    if (isinstance(data, dict) and type(data.get('version')) is int
            and data['version'] == 1 and type(data.get('bg')) is bool):
        data.update(version=2, bg='legacy' if data['bg'] else 'none')
    if (isinstance(data, dict) and type(data.get('version')) is int
            and data['version'] == 2 and 'mix' not in data):
        data.update(version=3, mix=stereo_mix.DEFAULTS.copy())
    return validate(data, speakers)


def save(root, speakers, previous, current):
    validate(current, speakers)
    with project_lock(root):
        if load(root, speakers) != previous:
            raise ValueError('Настройки изменились в другом окне')
        with atomic_output(root / 'settings.json') as tmp:
            tmp.write_text(json.dumps(current, indent=2), encoding='utf-8')
