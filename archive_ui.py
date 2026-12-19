from pathlib import Path
import tempfile

import streamlit as st

import hosted
import project_zip


def activate(public):
    pending = st.session_state.pop('_pending_restore', None)
    if pending is None:
        return
    folder, count = pending
    if public:
        hosted.clear_workspace()
        st.session_state._workspace = folder
    else:
        st.session_state.clear()
        st.session_state.local_root = str(folder)
    st.session_state.batch_mode = count > 1
    st.success(f'Проект восстановлен · треков: {count}. Проверьте готовность и бюджет перед запуском.')


def restore(root, public):
    with st.sidebar.expander('Восстановить проект из ZIP'):
        st.caption('Только архив студии до 200 МБ. Откроется отдельная копия. '
                   'Сначала скачайте текущий проект. Ключ и разрешения на расходы не переносятся.')
        upload = st.file_uploader('Архив проекта ZIP', type='zip', key='restore_zip',
                                  max_upload_size=project_zip.LIMIT)
        if upload is None:
            return
        if not st.button('Открыть ZIP и заменить сеанс' if public else 'Открыть ZIP в новой папке'):
            return
        try:
            base = Path(root).parent if public else Path(root)
            base.mkdir(parents=True, exist_ok=True)
            folder = tempfile.TemporaryDirectory(prefix='podcast-', dir=base)
            try:
                count = project_zip.unpack(upload, Path(folder.name), public)
                if public:
                    target = folder
                else:
                    target = Path(folder.name+'-restored')
                    Path(folder.name).rename(target)
            except Exception:
                folder.cleanup()
                raise
        except Exception:
            st.error('Не удалось восстановить проект. Проверьте формат, целостность ZIP и лимиты. '
                     'Текущий проект сохранён.')
            return
        st.session_state._pending_restore = (target, count)
        st.rerun()


def download(root, files, current=None, dirty=False):
    with st.sidebar.expander('Сохранить проект в ZIP'):
        st.caption('Сценарии, настройки, сохранённые правки, история попыток и готовые WAV. '
                   'MP3 для прослушивания находятся в exports. Ключ не включается. '
                   'Лимит ZIP 200 МБ. После новой озвучки создайте свежий архив.')
        if dirty:
            st.warning('Сначала сохраните изменения реплики.')
        if st.button('Подготовить ZIP проекта', disabled=dirty):
            try:
                with st.spinner('Упаковываем проект'):
                    data = project_zip.pack(root, files, current)
            except Exception:
                st.error('Не удалось создать ZIP. Проверьте размер проекта и занятость файлов. '
                         'Для большого выпуска выберите меньше треков.')
                return
            st.download_button('Скачать проект ZIP', data, file_name='podcast-project.zip',
                               mime='application/zip', on_click='ignore')
