import hosted
import archive_ui
from pathlib import Path
import streamlit as st

from publisher import season_numbers, episode_label, combine_episode
from episode import digest
import subprocess
from engine import Budget, ProjectBusy, estimate
from episode import Plan, group_name, track_order, track_parts


def show(root, scripts, key, *, public=False):
    st.header('Пакетная генерация выпуска')
    if public:
        st.caption('Загрузите до 24 CSV. Например, 01A_01.csv и 01A_02.csv относятся к одному выпуску.')
    else:
        st.caption('CSV из scripts доступны автоматически. В имени 03A_01_Letter_voices.csv выпуск — 03A, трек — 01. '
               'Используются сохранённые настройки и правки каждого трека.')
    uploads = st.file_uploader('Добавить треки CSV', type='csv', accept_multiple_files=True,
                               key='multi_'+root.name if public else 'local_multi')
    if public and (len(uploads) > 24 or sum(u.size for u in uploads) > 4*1024*1024):
        st.error('Выберите до 24 CSV общим размером до 4 МБ.')
        return
    files = {p.name: p.read_bytes() for p in scripts}
    names = {name.casefold(): name for name in files}
    for upload in uploads:
        try:
            name = hosted.csv_name(upload.name)
        except ValueError as exc:
            st.error(str(exc))
            return
        old = names.get(name.casefold())
        if old and files[old] != upload.getvalue():
            st.error(f'Два разных CSV с именем {name}. Переименуйте один из них.')
            return
        if not old:
            files[name] = upload.getvalue()
            names[name.casefold()] = name
    groups = sorted(set(map(group_name, files)))
    if not groups:
        return
    group = st.selectbox('Выпуск', groups)
    options = sorted((n for n in files if group_name(n) == group), key=track_order)
    st.caption(f'Файлов в группе: {len(options)}')
    widget = 'tracks_'+group
    if widget in st.session_state:
        st.session_state[widget] = [n for n in st.session_state[widget] if n in options]
    if st.button('Выбрать все треки'):
        st.session_state[widget] = options
    selected = st.multiselect('Треки выпуска', options, key=widget)
    if not selected:
        st.info('Выберите треки для расчёта стоимости.')
        return
    try:
        plan = Plan(Path(root), {name: files[name] for name in selected})
        if public:
            hosted.check_rows([row for track in plan.tracks for row in track.rows])
    except Exception:
        st.error('Не удалось открыть пакет. Проверьте CSV, настройки, ревизии и доступ к рабочей папке.')
        return
    archive_ui.download(root, plan.files)
    numbers = season_numbers(root, files)
    table = [{'№ в сезоне': f'{numbers[t.name]:03d}', '№ в выпуске': track_parts(t.name)[1] or '—', 'Трек': t.name, 'Реплик': len(t.paths),
                 'Готово': sum(p.exists() for p in t.paths.values()),
                 'Новые запросы, USD': f"{sum(estimate(c.row) for c in plan.owners.values() if c.track is t and c.state == 'new' and not c.path.exists()):.7f}",
                 'MP3': 'Готов' if t.out.exists() else 'Ожидает'} for t in plan.tracks]
    st.dataframe(table, hide_index=True)
    st.metric('Оценка новых запросов за выпуск', f'${plan.cost:.7f}')
    st.caption('Оценка по $13,50 за миллион символов. Это не гарантия фактического списания. '
               'Одинаковые реплики без ручных ревизий учитываются один раз. '
               'Сохранённые запросы продолжаются без нового POST. Неоднозначные отправки не повторяются.')
    attempts = st.selectbox('Попыток на реплику, включая первую', [1, 2, 3],
                            help='Повторы только для подтверждённого failed. Учитываются прошлые запуски.')
    maximum = plan.maximum(attempts)
    st.caption(f'Максимум с разрешёнными повторами: ${maximum:.7f}')
    for c in plan.owners.values():
        if c.state in ('failed', 'submitting') and not c.remaining(attempts):
            st.warning(f'{c.track.name} · №{c.index+1} · {c.state}. Автоматический повтор заблокирован.')
    limit = st.number_input('Бюджет пакета, USD', min_value=0., value=0., step=.01,
                            format='%.7f', key='batch_limit_'+group)
    budget = Budget(limit, attempts)
    paid = maximum > 0 and limit > 0
    if paid and budget.limit < maximum:
        st.warning('Бюджет меньше оценки. Часть треков может остаться незавершённой.')
    if not key and maximum:
        st.info('Для отправки новых запросов введите ключ RunComfy в боковой панели.')
    if not limit:
        st.caption('При нулевом бюджете доступны сборка из готовых WAV и получение отправленных запросов с ключом.')
    nonce = st.session_state.get('batch_run', 0)
    approved = not paid or st.checkbox(f'Разрешаю новые запросы на сумму до ${limit:.7f} за этот запуск',
                                       key=f'approve_{plan.token}_{attempts}_{limit}_{nonce}')
    if st.button('Запустить / продолжить пакет', type='primary',
                 disabled=not approved or (paid and not key), key='batch_start'):
        st.session_state.batch_run = nonce+1
        bar = st.progress(0, text='Подготовка выпуска')
        try:
            errors = plan.run(key, budget, lambda fraction, text: bar.progress(fraction, text=text))
        except ProjectBusy as exc:
            st.warning(str(exc))
            return
        except (ValueError, OSError):
            st.error('Не удалось проверить план. Обновите страницу и проверьте доступ к проектам.')
            return
        st.session_state.batch_report = (str(plan.root), sorted(selected), errors, str(budget.reserved), budget.stopped)
        st.rerun()
    report = st.session_state.get('batch_report')
    if report and report[:2] == (str(plan.root), sorted(selected)):
        _, _, errors, reserved, stopped = report
        st.caption(f'Последний запуск · резерв ${reserved}')
        if stopped:
            st.error('Отправки остановлены. Проверьте доступ и квоту.')
        for error in errors:
            st.warning(error)
    count = sum(t.out.is_file() for t in plan.tracks)
    st.write(f'Готово MP3 · {count} из {len(selected)}')
    if count:
        st.download_button('Скачать выпуск ZIP' if count == len(selected) else 'Скачать готовые треки ZIP',
                           plan.archive(files), file_name=f'episode_{group}.zip', mime='application/zip')

    if group == 'Без префикса':
        return
    st.subheader('Единый MP3 выпуска')
    if len(selected) != len(options) or count != len(options):
        st.caption('Выберите все треки выпуска и завершите их сборку.')
        return
    try:
        _, title = episode_label(group)
    except ValueError as exc:
        st.warning(str(exc))
        return
    sources = [t.out for t in plan.tracks]
    identity = digest([(str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in sources])
    target = Path(root) / 'Publishing' / 'Episodes' / identity[:16] / (title+'.mp3')
    if not target.is_file() and st.button('Объединить треки в один MP3'):
        try:
            with st.spinner('Сборка без повторной озвучки'):
                combine_episode(sources, target, group)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            st.error('Не удалось объединить треки.' if public else f'Не удалось объединить треки: {exc}')
    if target.is_file():
        st.download_button('Скачать ' + title, target.read_bytes(), file_name=target.name, mime='audio/mpeg')
