"""Session-local workspace and input validation for the hosted edition."""
from pathlib import Path
import os
import tempfile

import streamlit as st


def workspace():
    if '_workspace' not in st.session_state:
        base = os.environ.get('FAMILY_PODCAST_TEMP')
        if base:
            Path(base).mkdir(parents=True, exist_ok=True)
        st.session_state._workspace = tempfile.TemporaryDirectory(prefix='podcast-', dir=base)
    return Path(st.session_state._workspace.name)


def clear_workspace():
    folder = st.session_state.get('_workspace')
    st.session_state.clear()
    if folder:
        folder.cleanup()


def csv_name(name):
    if (not name.lower().endswith('.csv') or not name[:-4].strip(' .')
            or any(c in name for c in '/\\:<>|*?"')
            or any(ord(c) < 32 for c in name) or len(name.encode('utf8')) > 140):
        raise ValueError('Выберите CSV с коротким именем без пути и специальных символов.')
    return name


def check_rows(rows):
    if len(rows) > 500 or sum(len(r['text']) for r in rows) > 80000:
        raise ValueError('Для веб-версии разделите сценарий на части до 500 строк и 80 000 символов.')
    from engine import cue_length
    if sum(cue_length(r['text']) for r in rows if r['type'] == 'cue') > 300000:
        raise ValueError('Суммарная длительность звуковых пометок ограничена пятью минутами.')
