"""Sparse project edits. Indices include cues, just like revisions.json."""
import json

from engine import atomic_output


def validate(source, index, text, pronunciation):
    if not 0 <= index < len(source) or source[index]['type'] != 'speech':
        raise ValueError('Выберите строку с речью.')
    for value in (text, pronunciation):
        if not isinstance(value, str) or len(value) > 5000 or (value and not value.strip()):
            raise ValueError('Введите от 1 до 5000 символов или очистите поле произношения.')
    if not text:
        raise ValueError('Текст реплики не может быть пустым.')


def load(root, source):
    try:
        data = json.loads((root / 'edits.json').read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError
    for key, entry in data.items():
        if (str(int(key)) != key or not isinstance(entry, dict)
                or set(entry) != {'text', 'pronunciation'}):
            raise ValueError
        validate(source, int(key), entry['text'], entry['pronunciation'])
    return data


def apply(source, edits):
    rows = [dict(row) for row in source]
    for key, entry in edits.items():
        row = rows[int(key)]
        row['text'] = entry['text']
        row['_pronunciation'] = entry['pronunciation']
    return rows


def save(root, source, edits, index, text, pronunciation):
    """Caller holds project_lock and has verified the current snapshot."""
    validate(source, index, text, pronunciation)
    updated = edits.copy()
    if text == source[index]['text'] and not pronunciation:
        updated.pop(str(index), None)
    else:
        updated[str(index)] = dict(text=text, pronunciation=pronunciation)
    with atomic_output(root / 'edits.json') as tmp:
        tmp.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding='utf-8')
