import hosted
import archive_ui
import first_steps


def main(*, public):
    import episode
    import batch_ui
    import stereo_mix
    import script_edits
    import project_settings as settings
    from pathlib import Path
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import hashlib, os, json, tempfile
    from publisher import ALBUM, export_mp3, numbered_copy, numbered_title, season_numbers, season_title
    import streamlit as st
    from contextlib import contextmanager
    from engine import Budget, estimate, retryable, project_lock, ProjectBusy, atomic_output, Studio, parse, fingerprint, assemble, job_state, spoken_text

    HERE=Path(__file__).resolve().parent
    st.set_page_config(page_title='Family Podcast Studio',page_icon='🎙',layout='wide')
    archive_ui.activate(public)
    st.title('Family Podcast Studio')
    first_steps.show()
    if public:
        root = hosted.workspace()
        files = sorted((root/'scripts').glob('*.[cC][sS][vV]'))
        st.info('До обновления страницы сохраните проект в ZIP через боковую панель. '
                'В архиве нет запросов, сделанных после его создания. Проверьте историю RunComfy перед повтором.')
    else:
        st.caption('HeyGen · локальное хранение · монтаж FFmpeg')
        scripts = Path(os.environ.get('FAMILY_PODCAST_SCRIPTS', HERE/'scripts'))
        files = sorted(scripts.glob('*.csv'))

    with st.sidebar:
        if public:
            st.caption('Введите личный ключ только для генерации. Сервер обрабатывает ключ и передаёт '
                       'его и текст озвучки в RunComfy. Ключ не записывается в настройки.')
        key = st.text_input('RunComfy API Key', value='' if public else os.environ.get('RUNCOMFY_API_KEY',''),
                            type='password', key='api_'+root.name if public else 'local_api')
        with st.expander('Где взять ключ и пополнить баланс'):
            first_steps.runcomfy_help()
        if public:
            st.button('Очистить сеанс', on_click=hosted.clear_workspace,
                      help='Удалит временные проекты и ключ из текущего сеанса. Сначала скачайте результаты.')
        else:
            root = st.text_input('Рабочая папка', os.environ.get('FAMILY_PODCAST_PRODUCTION', str(HERE.parent/'Production')), key='local_root')
            if (Path(root)/'scripts').is_dir():
                files = sorted((Path(root)/'scripts').glob('*.[cC][sS][vV]'))
    archive_ui.restore(root, public)

    if st.sidebar.toggle('Пакетная генерация выпуска', key='batch_mode'):
        batch_ui.show(root, files, key, public=public)
        st.stop()
    selection = st.selectbox('Сценарий', files, format_func=lambda p:p.stem) if files else None
    upload = st.file_uploader('Или загрузите другой CSV' if files else 'Загрузите сценарий CSV',
                              type='csv', key='csv_'+root.name if public else 'local_csv')
    if not upload and not selection:
        st.caption('Нет сценария? В инструкции выше откройте «1. Сценарий» для промпта или «2. Загрузка» для готового CSV.')
        st.stop()
    try:
        name = Path(hosted.csv_name(upload.name) if upload else selection.name).stem
        data = upload.getvalue() if upload else selection.read_bytes()
        rows = parse(data)
        if public:
            hosted.check_rows(rows)
    except (ValueError, OSError, TypeError, AttributeError) as exc:
        st.error('Проверьте имя CSV, кодировку UTF-8, формат строк и лимиты сценария.' if public else str(exc))
        st.stop()
    pid=hashlib.sha256(data).hexdigest()[:10]
    studio=Studio(Path(root)/f'{name}_{pid}')
    track = season_numbers(root, [*files, name+'.csv'])[name]
    speakers = list(dict.fromkeys(r['speaker'] for r in rows if r['type'] == 'speech'))
    project_id = hashlib.sha256(str(studio.root.resolve()).encode()).hexdigest()
    if st.session_state.get('saved_audio', {}).get('version') in (1, 2):
        st.session_state.pop('saved_audio')
    if st.session_state.get('active_project') != project_id:
        st.session_state.active_project = project_id
        st.session_state.pop('saved_audio', None)
        st.session_state.pop('last_run', None)
        st.session_state.pop('run_budget', None)

    if 'saved_audio' not in st.session_state:
        try:
            st.session_state.saved_audio = settings.load(studio.root, speakers)
        except (ValueError, OSError, RecursionError):
            st.sidebar.warning('Не удалось прочитать settings.json. Используются исходные настройки. '
                               'Проверьте файл и обновите страницу. Сохранение отключено.')

    saved = st.session_state.get('saved_audio', settings.defaults(speakers))
    with st.sidebar:
        st.subheader('Настройки проекта')
        st.caption(f'№{track:03d} · {name}')
        boost = st.slider('Эмоциональность', 0., 1., saved['boost'], 0.1, key=project_id+'boost')
        workers = st.slider('Одновременные запросы', 1, 5, saved['workers'], key=project_id+'workers')
        modes = list(settings.MODES)
        bg = st.selectbox('Фон выпуска', modes, index=modes.index(saved['bg']),
                          format_func=settings.MODES.get, key=project_id+'background',
                          help='В CSV укажите background: summer, train, snow или none. '
                               'Пустая ячейка продолжает предыдущий фон. Ручной выбор заменяет фон всех глав.')
        if bg == 'script':
            detected = dict.fromkeys(r['background'] for r in rows)
            st.caption('В сценарии · ' + ', '.join(settings.MODES[m] for m in detected))
        elif bg == 'legacy':
            st.caption('Поезд, в зимних главах под речью — ветер.')
        st.caption('Фон синтезируется при монтаже. Менять его можно без повторной озвучки.')
        music = st.checkbox('Синтезированная музыкальная заставка', saved['music'], key=project_id+'music')
        fx = st.checkbox('Эффекты по пометкам сценария', saved['fx'], key=project_id+'fx',
                         help='Отдельные эффекты ветра и метели работают независимо от фона.')
        gap = st.slider('Пауза между репликами, мс', 0, 800, saved['gap'], 50, key=project_id+'gap')
        with st.expander('Звук 2.0 · стереомикс'):
            st.caption('Баланс до нормализации MP3. 0 дБ — исходный уровень дорожки.')
            labels = {'speech': 'Речь, дБ', 'background': 'Фон, дБ', 'music': 'Музыка, дБ',
                      'effects': 'Эффекты, дБ', 'duck': 'Приглушение фона под речью, дБ',
                      'fade': 'Плавность переходов, мс'}
            mix = {}
            for control, (low, high, _, step) in stereo_mix.CONTROLS.items():
                mix[control] = st.slider(labels[control], low, high, saved['mix'][control], step,
                                       key=project_id+'mix_'+control)
            st.caption('Приглушение 0 дБ отключает снижение фона. Переходы 0 мс отключают плавность.')
        voices = {}
        st.markdown('**Голоса персонажей**')
        st.caption('Имена взяты из столбца speaker вашего CSV. Выберите голос для каждой роли.')
        for index, speaker in enumerate(speakers):
            voices[speaker] = st.selectbox(speaker, settings.CHOICES,
                                          index=settings.CHOICES.index(saved['voices'][index]),
                                          key=f'{project_id}_voice_{index}')
        current = dict(version=3, mix=mix, boost=boost, workers=workers, bg=bg, music=music,
                       fx=fx, gap=gap, voices=list(voices.values()))
        if st.button('Сохранить настройки проекта', key='save_'+project_id,
                     disabled='saved_audio' not in st.session_state):
            try:
                settings.save(studio.root, speakers, saved, current)
            except ProjectBusy as exc:
                st.warning(str(exc))
            except (ValueError, OSError, RecursionError):
                st.error('Настройки не сохранены. Проверьте settings.json и обновите страницу.')
            else:
                st.session_state.saved_audio = current
                st.success('Настройки проекта сохранены.')
        elif current != saved:
            st.caption('Есть несохранённые изменения.')
        st.caption('Сохраняются голоса, эмоциональность, параллельность и монтаж. '
                   'Ключ и разрешения на расходы в файл не записываются.')

    source_rows = rows


    def read_edits():
        try:
            return script_edits.load(studio.root, source_rows)
        except (ValueError, OSError, RecursionError):
            st.error('Не удалось прочитать edits.json. Проверьте файл перед продолжением.')
            st.stop()


    edits = read_edits()
    rows = script_edits.apply(source_rows, edits)
    revsfile=studio.root/'revisions.json'
    def read_revisions():
        return json.loads(revsfile.read_text()) if revsfile.exists() else {}


    revs = read_revisions()


    @contextmanager
    def editing_project():
        try:
            with project_lock(studio.root):
                if read_revisions() != revs or read_edits() != edits:
                    st.warning('Реплики или ревизии изменились. Обновите страницу и проверьте выбор.')
                    st.stop()
                yield
        except ProjectBusy as exc:
            st.warning(str(exc))
            st.stop()


    def new_revision(i):
        with editing_project():
            updated = {**revs, str(i): revision(i) + 1}
            with atomic_output(revsfile) as tmp:
                tmp.write_text(json.dumps(updated))
        st.rerun()


    def revision(i):return int(revs.get(str(i),0))
    def path(i):
        k=fingerprint(rows[i],voices,boost);v=revision(i);return studio.path(k+(f'-r{v}' if v else ''))
    speech=[i for i,r in enumerate(rows) if r['type']=='speech']
    chapters = list(dict.fromkeys(r['chapter'] for r in rows))


    def chapter_indices(title):
        return [i for i, row in enumerate(rows) if row['chapter'] == title]


    def line_label(i):
        row = rows[i]
        return f"{i+1} · {row['speaker'] or 'Пометка'} · {row['text'][:75]}"


    mode = st.radio('Объём', ['Тест: первые 6 реплик', 'Весь выпуск', 'Одна глава',
                              'Отдельные реплики', 'Фрагмент'], horizontal=True, key='scope_'+project_id)
    if not speech:
        st.info('В сценарии нет речевых реплик.')
        st.stop()
    if mode.startswith('Тест'):
        indices = list(range(speech[min(5, len(speech)-1)] + 1))
    elif mode == 'Одна глава':
        chapter = st.selectbox('Глава', chapters, key='chapter_'+project_id)
        indices = chapter_indices(chapter)
    elif mode == 'Отдельные реплики':
        indices = sorted(st.multiselect('Номера реплик', speech, format_func=line_label,
                                        key='lines_'+project_id, placeholder='Выберите одну или несколько реплик'))
        st.caption('Озвучиваются только выбранные реплики. Монтаж идёт в порядке сценария без промежуточных пометок.')
    elif mode == 'Фрагмент':
        left, right = st.columns(2)
        first = left.selectbox('С первой строки', range(len(rows)), format_func=line_label,
                               key='first_'+project_id)
        last = right.selectbox('По строку включительно', range(first, len(rows)), format_func=line_label,
                               key=f'last_{project_id}_{first}')
        indices = list(range(first, last+1))
        st.caption('Пометки и паузы внутри диапазона входят в монтаж. Запросы отправляются только для речи.')
    else:
        indices = list(range(len(rows)))
    scope_id = hashlib.sha256(json.dumps([project_id, mode, indices]).encode()).hexdigest()
    selected=[i for i in indices if rows[i]['type']=='speech'];missing=[i for i in selected if not path(i).exists()]
    # Deduplicate identical requests with the same revision.
    unique=list({str(path(i)):i for i in missing}.values())
    states={i:job_state(studio,path(i)) for i in unique}
    attempts = st.number_input('Максимум попыток на реплику, включая первую', 1, 3, 1, key='attempts_'+project_id)
    used = {i: studio.attempts_used(path(i).stem) for i in unique}
    blocked = [i for i in unique if states[i] == 'submitting' or
               (states[i] == 'failed' and
                (used[i] >= attempts or not retryable(studio.job(path(i).stem))))]
    runnable = [i for i in unique if i not in blocked]
    cost = sum(estimate(rows[i]) for i in runnable if states[i] == 'new')
    maximum = sum(estimate(rows[i]) * max(0, attempts-used[i]) for i in runnable)
    limit = st.number_input('Бюджет запуска, USD', min_value=0.0, value=0.0,
                            step=0.01, format='%.7f', key='run_budget')
    st.caption(f'С учётом всех разрешённых повторов до ${maximum:.7f}. '
               'При нехватке бюджета часть реплик останется незавершённой. '
               'При нулевом бюджете доступны только ранее отправленные запросы.')
    st.caption('Повторяем только подтверждённый failed через 2 и 4 секунды. '
               'Попытки считаются с прошлых запусков для той же ревизии. '
               'Новая ревизия начинает отдельный счётчик.')
    for i in runnable:
        if states[i] == 'failed':
            st.write(f'№{i+1} · failed · использовано {used[i]} из {attempts} · запланирован платный повтор')
    c1,c2,c3=st.columns(3);c1.metric('Реплики',len(selected));ready_metric=c2.empty();ready_metric.metric('Готово',len(selected)-len(missing));c3.metric('Первые отправки',f'${cost:.7f}')
    st.caption('Тариф $13,50 / млн символов — оценка, не жёсткий лимит сервиса. Уже скачанные WAV повторно не оплачиваются. Незавершённые запросы могут уже быть оплачены.')
    dirty = False
    with st.expander('Сценарий и контроль реплик'):
        if not selected:
            st.info('В выбранном фрагменте нет реплик.')
        st.dataframe([{'№':i+1,'Ведущий':rows[i]['speaker'],'Текст':rows[i]['text'],'Правка':('Произношение' if rows[i].get('_pronunciation') else 'Текст') if str(i) in edits else '', 'Готово':('Да' if path(i).exists() else 'Нет') if i in speech else 'Пометка'} for i in indices],use_container_width=True)
        if selected:
            pick = st.selectbox('Реплика для редактирования и прослушивания', selected,
                                format_func=lambda i: f'{i+1} · {rows[i]["speaker"]}: {source_rows[i]["text"][:80]}',
                                key='line_'+scope_id)
            row = rows[pick]
            original = source_rows[pick]['text']
            override = row.get('_pronunciation', '')
            token = hashlib.sha256(json.dumps([project_id, pick, row]).encode()).hexdigest()
            if st.session_state.pop('editor_reset', None) == token:
                st.session_state.pop('text_'+token, None)
                st.session_state.pop('pron_'+token, None)
            st.caption(f'Исходный текст CSV · №{pick+1}')
            st.text(original)
            draft = st.text_area('Текст реплики', row['text'], max_chars=5000, key='text_'+token)
            pronunciation = st.text_area('Произношение для озвучки', override, max_chars=5000,
                                         key='pron_'+token, placeholder='Оставьте пустым, чтобы читать текст реплики',
                                         help='Введите реплику целиком так, как она должна звучать. Например, замените аббревиатуру словами.')
            dirty = (draft, pronunciation) != (row['text'], override)
            preview = dict(row, text=draft, _pronunciation=pronunciation)
            st.caption('Текст для синтеза')
            st.text(spoken_text(preview))
            if pronunciation and draft != row['text']:
                st.warning('Приоритет у произношения. Проверьте его после изменения текста.')
            if dirty:
                st.info('Сохраните правку до переключения строки. Сохранение не отправляет запросов.')
            save_col, restore_col = st.columns(2)
            save_line = save_col.button('Сохранить реплику', key='save_line_'+token, disabled=not dirty)
            restore = restore_col.button('Вернуть исходную реплику', key='restore_'+token,
                                         disabled=str(pick) not in edits and not dirty)
            if save_line or restore:
                try:
                    with editing_project():
                        if restore:
                            # Clear draft widgets even when the saved row is already original.
                            st.session_state['editor_reset'] = token
                        script_edits.save(studio.root, source_rows, edits, pick,
                                          original if restore else draft, '' if restore else pronunciation)
                except ValueError as exc:
                    st.error(str(exc))
                except OSError:
                    st.error('Не удалось сохранить edits.json. Проверьте доступ к папке проекта.')
                else:
                    st.rerun()
            if path(pick).exists():
                st.caption("Запись сохранённой версии")
                st.audio(str(path(pick)))
            if st.button(f'Новая платная ревизия №{pick+1} (без отправки)', key='revision_'+token, disabled=dirty):
                new_revision(pick)
    if blocked:
        st.warning(f'Реплик, требующих проверки: {len(blocked)}')
        for i in blocked:
            job=studio.job(path(i).stem) or {}
            with st.expander(f'№{i+1} · {states[i]} · {rows[i]["text"][:100]}'):
                st.text(rows[i]['text'])
                if public:
                    st.text('Проверьте статус в истории RunComfy перед повторной отправкой.')
                else:
                    st.write(str(job.get('error') or 'Результат отправки неизвестен. Проверьте историю сервиса.').replace(key,'[ключ скрыт]') if key else str(job.get('error') or 'Результат отправки неизвестен.'))
                st.caption('Request ID: '+str(job.get('request_id') or 'нет'))
                if states[i]=='failed' and st.button('Подготовить новый платный запрос',key=f'retry_{i}'):
                    new_revision(i)
    archive_ui.download(root, {name+'.csv': data}, current, dirty)
    request_plan = [(i, str(path(i)), states[i], used[i]) for i in unique]
    approval = [scope_id, request_plan, attempts, limit, st.session_state.get('run_number', 0)]
    plan_id = hashlib.sha256(json.dumps(approval).encode()).hexdigest()
    budget = Budget(limit, attempts)
    confirm = st.checkbox(f'Разрешаю отправки и повторы в пределах ${limit:.7f} на этот запуск',
                          key='confirm_' + plan_id)
    eligible = [i for i in runnable if states[i] in ('submitted', 'completed') or estimate(rows[i]) <= budget.limit]
    if st.button('Озвучить / продолжить', type='primary', key='generate',
                 disabled=dirty or not (key and eligible and (confirm or not limit))):
        st.session_state.run_number = approval[-1] + 1
        skipped = len(runnable) - len(eligible)
        runnable = eligible
        bar=st.progress(0);errors=[];done=0
        def run(i):return studio.generate(rows[i],voices,boost,key,revision(i),budget=budget)
        with editing_project(), ThreadPoolExecutor(max_workers=workers) as pool:
            if any(job_state(studio, path(i)) != states[i] or
                   studio.attempts_used(path(i).stem) != used[i] for i in unique):
                st.warning('Состояние запросов изменилось. Обновите страницу.')
                st.stop()
            for offset in range(0,len(runnable),workers):
                batch={pool.submit(run,i):i for i in runnable[offset:offset+workers]}
                for f in as_completed(batch):
                    i=batch[f]
                    try:f.result()
                    except Exception as e:
                        errors.append(f'Строка {i+1}: проверьте статус в RunComfy.' if public else f'Строка {i+1}: {str(e).replace(key,"[ключ скрыт]")}')
                    done+=1;bar.progress(done/max(1,len(runnable)))
                    ready_metric.metric('Готово',sum(path(j).exists() for j in selected))
                # Continue past individual failures; stop on authentication or quota rejection.
                if budget.stopped:
                    break
        st.session_state.last_run = f'Последний запуск · резерв ${budget.reserved:.7f} из ${budget.limit:.7f}'
        if skipped:
            errors.append(f'Вне бюджета запуска осталось запросов: {skipped}.')
        if errors:
            st.error('\n'.join(errors))
            st.info('Готовые реплики сохранены. Обновите страницу для актуального списка ошибок.')
        else:st.success('Доступные запросы обработаны');st.rerun()
    if 'last_run' in st.session_state:
        st.caption(st.session_state.last_run)
    ready=bool(indices) and all(path(i).exists() for i in selected)


    def mix_file(lines):
        changed = {i: path(i).stem for i in lines if str(i) in edits
                   and fingerprint(rows[i], voices, boost) != fingerprint(source_rows[i], voices, boost)}
        return episode.mix_file(studio.root, name, lines, voices, boost, revs, bg, music, fx,
                                gap, mix, speakers, changed)


    def render_mix(lines, target):
        with editing_project(), st.spinner('Монтаж аудио'):
            clips = {j: path(i) for j, i in enumerate(lines) if rows[i]['type'] == 'speech'}
            try:
                assemble([rows[i] for i in lines], clips, target, bg, music, not name.startswith('01'), gap, fx, mix=mix, speakers=speakers)
            except Exception as exc:
                st.error('Не удалось собрать MP3.' if public else str(exc))
                return False
        return True


    st.subheader('Прослушивание глав')
    listen = st.selectbox('Глава для прослушивания', chapters, key='listen_'+project_id,
                          format_func=lambda title: title or 'Без названия')
    lines = chapter_indices(listen)
    clips = [i for i in lines if rows[i]['type'] == 'speech']
    absent = [i+1 for i in clips if not path(i).exists()]
    chapter_file = mix_file(lines)
    preview_file = studio.root / 'previews' / chapter_file.name
    st.caption(f'Готово реплик: {len(clips)-len(absent)} из {len(clips)}. '
               'Прослушивание не меняет объём озвучки и не отправляет запросов.')
    if absent:
        st.info('Для полной главы не хватает строк: ' + ', '.join(map(str, absent)))
    elif not chapter_file.exists() and not preview_file.exists():
        if st.button('Подготовить главу для прослушивания', key='preview_'+chapter_file.stem, disabled=dirty):
            render_mix(lines, preview_file)
    if chapter_file.exists() or preview_file.exists():
        st.audio(str(chapter_file if chapter_file.exists() else preview_file))

    st.subheader('Монтаж выбранного объёма')
    st.caption(f'{mode} · реплик: {len(selected)}')
    out = mix_file(indices)
    if st.button('Собрать MP3',disabled=dirty or not ready):
        if render_mix(indices, out):
            st.success('MP3 готов' if public else str(out))
    if out.exists():
        st.audio(str(out))
        filename, download = numbered_copy(out, name, rows, track, fragment=len(indices) != len(rows))
        st.download_button('Скачать MP3', download.read_bytes(), file_name=filename, mime='audio/mpeg')
    if not public: st.caption(f'Файлы проекта: {studio.root}')
    with st.expander('Публикация · Яндекс Музыка'):
        st.info('Личный экспорт MP3. Ничего не публикуется автоматически.')
        available=sorted(studio.root.glob('*.mp3'))
        if available:
            source=st.selectbox('Готовый MP3',available,format_func=lambda p:p.name)
            title=st.text_input('Название выпуска', season_title(name, rows))
            album=st.text_input('Название сезона', ALBUM)
            artist=st.text_input('Автор','Family Podcast Studio')
            st.caption(f'Сквозной номер трека · {track:03d}')
            description=st.text_area('Описание выпуска')
            cover=None if public else st.file_uploader('Обложка JPG / PNG',type=['jpg','jpeg','png'],key='publisher_cover')
            if st.button('Подготовить MP3 для Яндекс Музыки'):
                destination=Path(root)/'Publishing'/f'{track:03d}_{name}_{source.stem[-10:]}.mp3'
                if public:
                    destination = destination.parent / os.urandom(8).hex() / destination.name
                try:
                    with tempfile.TemporaryDirectory() as td:
                        image=None
                        if cover:
                            image=Path(td)/('cover'+Path(cover.name).suffix.lower())
                            image.write_bytes(cover.getvalue())
                        with editing_project():
                            export_mp3(source,destination,numbered_title(track, title),album,artist,track,description,image)
                    if public:
                        st.download_button('Скачать MP3 с метаданными', destination.read_bytes(),
                                           file_name=destination.name, mime='audio/mpeg', on_click='ignore')
                    else:
                        st.success(str(destination))
                except Exception as e:st.error('Не удалось экспортировать файл.' if public else str(e))
            st.caption('Загрузите подготовленный файл вручную в личную коллекцию каждого аккаунта. Проверьте офлайн-воспроизведение. Персональные выпуски не предназначены для публичного каталога.')
        else:st.info('Сначала соберите MP3.')
