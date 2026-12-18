# Autonomous addressing and request economy Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Исправить присвоение общих обращений Чундой и уменьшить оплачиваемый повторный отбор при сохранении редких приветствий и полезного участия.

**Architecture:** Чистый локальный отбор выделяет действительно новые поводы до HTTP; controller атомарно ограничивает попытки общих приветствий. Компактный селектор использует локально подтверждённые роли, а генератор получает явный режим участия и последнюю относящуюся к нему мысль. Сохраняются существующие границы отмены, приватности и публикации.

**Tech Stack:** Python 3.10+, unittest/mock, Windows/PySide6, существующий совместимый Chat Completions API; новых зависимостей нет.

**Spec:** [Согласованный дизайн](../specs/2026-11-08-autonomous-addressing-design.md).

## Global Constraints

- Python 3.10+; Python/PySide6 на Windows.
- Не менять модель/провайдера, роли наград, UI, форматы профилей/памяти/истории SQLite, смысл предпросмотра и публикации.
- Обратно совместимо расширить только файл счётчиков.
- Сохранить пользовательские незакоммиченные файлы; не коммитить, не пушить, не публиковать сборку без соответствующей команды пользователя.
- В рамках реализации не запускать реальный бот, Twitch или платные запросы.
- Не считать длину строки точным числом токенов; смысловое качество AI нельзя доказать подставленным ответом.
- Общие приветствия: не более одной оплачиваемой попытки рассмотрения за 600 секунд на канал; прямые обращения сохраняют прежние квоты и ограничения.
- Работы Sol/Terra начинаются после просмотра и одобрения этого конкретного плана пользователем. Уже согласованный дизайн повторно не утверждать.

## Checkout, владение файлами и исходное состояние

Интеграционный checkout: `C:/Users/Andrei Scherbakov/Documents/ChatGPT/AI-Twitch-Bot/twitch-ai-bot`.
Task base: `73cbdb1b8ac216339009e09e7c9ad53f6588de11`; HEAD detached. Не переключать ветку и не трогать соседние checkout ради этой задачи.

До задачи уже существовали: изменённый `AGENTS.md`, неотслеживаемые `.codex/`, `design_lab/`, `docs/agent-workflow.md`, `launch_design_lab.bat`, `launch_design_lab.py`. Это не файлы задачи.

Файлы задачи: два настоящих документа; `conversation_roles.py`, новый `participation_gate.py`, `participation.py`, `autonomous.py`, `ai_client.py` только для безопасных метаданных RequestTrace, `README.md`, тесты ниже. Внешний пользовательский `prompt.txt` меняется отдельно с резервной копией, не попадает в Git.

Terra 6.1 High получает ограниченную задачу 1 с явными инструкциями `.codex/agents/implementer.toml`, свежим контекстом и назначенным checkout. Sol выполняет связанные изменения отбора, протокола и атомарной квоты. Код пишется последовательно в одном checkout; параллельных авторов здесь нет. Независимое итоговое ревью — Sol 6.1 High с инструкциями reviewer. Максимум два активных дочерних агента; дочерние агенты не делегируют дальше. Не подменять недоступную модель.

## Task 1: Явное имя бота и регрессии адресатов — Terra

**Files:** Modify `conversation_roles.py:identity_context`; Test `tests/test_conversation_roles.py:SourceRoleTests`.

**Interfaces:** Сохранить `identity_context(cfg, messages, profiles=(), memory_data=None)` и `source_hint(row, identities) -> SourceRole`. Новые формы объявления имени дают записи aliases существующего bot-person; произвольные имена из чата не добавляются.

- [x] Добавить падающий тест к существующему `SourceRoleTests`:

```python
def test_bot_name_after_you_before_dash_is_a_direct_recipient(self):
    self.cfg['AI_PROMPT'] = 'Ты Чунда — виртуальная собеседница чата.'
    self.assertEqual(self.hint('Чунда, как дела?').kind, 'bot')
    self.assertEqual(self.hint('Вы видели Чунду в чате?').kind, 'unknown')
```

- [x] Выполнить `python -B -m unittest discover -s tests -p test_conversation_roles.py -v`; зафиксировать ожидаемое падение первого assert, не зависимостей или сети.
- [x] Дополнить распознавание явной начальной декларации; ограничить одно имя, исключить обычные описания роли:

```python
pattern = r'^\s*Ты\s+([А-ЯЁA-Z][\w-]{1,63})\s*[—–-]\s*'
declared = re.findall(pattern, cfg.get('AI_PROMPT', ''), re.MULTILINE)
```

Сохранить существующие формы «Тебя зовут…», «Ты — Имя,…», ID-first сопоставление и политику unknown. Добавить регрессии для обращения по @логину, другого зрителя, стримера, упоминания имени как предмета разговора и неверного user_id.
- [x] Повторить целевой набор и `python -B -m unittest discover -s tests -p test_viewer_recognition.py -v`. Вернуть результаты и diff; не коммитить.

## Task 2: Чистый локальный отбор и актуальный повод — Sol

**Files:** Create `participation_gate.py`, `tests/test_participation_gate.py`; Modify `participation.py:request_decision`; Test `tests/test_participation.py`.

**Depends on:** Task 1. **Consumes:** сообщения ChatBuffer, реальные new_ids и локальные `SourceRole`. **Produces:** следующий чистый интерфейс; его типы импортируются задачами 3–4:

```python
from dataclasses import dataclass

@dataclass(frozen=True)
class GateResult:
    candidate_ids: frozenset[int]
    greeting_ids: frozenset[int]
    direct_bot_ids: frozenset[int]
    reason: str = 'no_reason'
```

Точные функции модуля: `message_kind(text: str) -> str` возвращает greeting, wellbeing, acknowledgement либо content; `gate_candidates(messages, new_ids, hints, *, greeting_ready: bool) -> GateResult` не читает часы/сеть/файлы и не изменяет входные сообщения. Нормализация приводит регистр, ё/е и пробелы, убирает только внешнюю пунктуацию. Начальные полные формы: greeting — ку, куку, привет, приветик, здравствуйте, добрый день, добрый вечер, hi, hello; wellbeing — как дела, как ты, как вы, как жизнь; acknowledgement — ага, угу, ок, окей, понятно, ясно, спасибо. Другие сообщения относятся к content. Явное обращение к боту по hints сохраняется независимо от категории. Расширять эти узкие списки допустимо только вместе с конкретными регрессиями; не превращать их в широкий поиск отдельных слов.

- [x] Добавить тесты с явными таблицами входов и ожидаемых ID. Базовая регрессия:

```python
rows = [dict(sequence=1, author='viewer', text='ку', time=100),
        dict(sequence=2, author='viewer', text='как дела?', time=101),
        dict(sequence=3, author='viewer', text='устал немного', time=102)]
hints = tuple(SourceRole(row['sequence']) for row in rows)
gate = gate_candidates(rows, {1, 2, 3}, hints, greeting_ready=True)
self.assertEqual(gate.candidate_ids, frozenset({3}))
self.assertEqual(gate.greeting_ids, frozenset())
```

Дополнительные случаи: «ага» отдельно не повод; «ага, а почему щит не работает?» — content; «Выбил редкий скин!» — content; прямая реплика к боту сохраняется при greeting_ready=False; чужое явное обращение не становится bot. Не использовать поиск слова «привет» внутри содержательного рассказа как основание для пропуска.
- [x] Запустить `python -B -m unittest discover -s tests -p test_participation_gate.py -v` и записать ожидаемые падения.
- [x] Реализовать нормализацию и полное совпадение узких коротких форм. Приоритет: прямой bot → содержательное сообщение → разрешённое общее приветствие. Старый smalltalk не повод при более позднем content того же автора; это не правило объединения тем.

```python
usable_new_ids = frozenset(new_ids) & {row['sequence'] for row in messages}
if not gate.candidate_ids:
    return observed(Decision('silent', reason=gate.reason))
new_ids = gate.candidate_ids
```

Гейт располагается после существующего исключения приватного содержимого и до любого вызова request_completion. Сохранить старый контекст для понимания новых содержательных сообщений, но передавать селектору только допустимые новые поводы. Добавить в `request_decision` необязательный keyword `greeting_ready=True`: controller задачи 4 передаёт проверенный snapshot; прямые тестовые callers без публикации сохраняют прежнюю совместимость. Это значение разрешает лишь рассмотрение приветствия, а не принудительный ответ.
- [x] Интеграционным mock проверить ноль HTTP на ack-only и greeting cooldown; содержательная новая сцена продолжает вызывать селектор. Повторить тесты gate и participation.

## Task 3: Компактный строгий селектор и режим ответа — Sol

**Files:** Modify `participation.py:parse_plan,check_plan,_chat_context,request_decision`, `conversation_roles.py:grounded_roles,ROLE_RULES`; Test `tests/test_participation.py`, `tests/test_conversation_roles.py`, `tests/test_local_context_ai.py`.

**Depends on:** Tasks 1–2. **Consumes:** `GateResult` и локальные hints. **Produces:** прежние `Plan`/`Decision`/`SourceRole`, компактный вход селектора и строгие новые допустимые формы JSON. В истории и генераторе сохраняется полный проверенный Plan.

- [x] Добавить падающие тесты короткого silent и компактных ролей:

```python
self.assertEqual(parse_plan('{"action":"silent","reason":"no_reason"}'), Plan('silent'))
payload = dict(action='reply', conversation=[3], basis=[3], target='viewer',
               reason='reaction', intent='Поддержать усталого зрителя', topic='усталость',
               source_roles=[dict(id=3, subject='усталость')])
plan = parse_plan(json.dumps(payload))
self.assertEqual(plan.source_roles[0].kind, 'unknown')
```

Оставить тесты прежнего полного формата. Проверить дубликаты JSON-ключей, bool вместо ID, неизвестные ключи, user_id не из IRC, недопустимые nonempty поля silent, несвязные цепочки и использованный basis. Модель не может превратить unknown в bot сокращённой ролью.
- [x] Запустить целевые participation/conversation_roles тесты и зафиксировать ожидаемые падения новых форм.
- [x] В `parse_plan` отдельно распознавать ровно двухполевой silent. Для compact source_roles принимать только id/subject/linked_to/relation, с id и subject обязательными; linked_to=0 и relation='' — безопасные defaults. Сохранить полный прежний формат с его проверками. Не удалять неизвестные ключи, не восстанавливать произвольный неверный JSON.

```python
compact_keys = {'id', 'subject', 'linked_to', 'relation'}
is_compact = {'id', 'subject'} <= set(raw) <= compact_keys
if is_compact:
    role = SourceRole(**raw)
```

Весь последующий type/ID/graph validation остаётся обязателен. Known kind/login/user_id/evidence восстанавливать через grounded_roles из реальной сцены до передачи генератору. Данные не выводить в служебные UI-события.
- [x] Переписать инструкции селектора с одним коротким шаблоном silent и одним reply. Удалить требование повторно генерировать известные identity-поля. В новом входе не дублировать message_authors там, где уже достаточно сообщений и локальных hints; не удалять необходимые цепочки и алиасы. Защиту application_json/protected_messages сохранить. Проверить отсутствие персональных инструкций посторонних людей.
- [x] Перед генерацией проверять, что greeting-only basis разрешён гейтом и имеет reason=reaction; неверный plan не получает второй оплаченный вызов. В generator payload добавить `participation_mode` со значениями direct_reply, observer_greeting, observer_reaction. Direct_reply устанавливается только по проверенной связи, не по придуманному intent. Общий smalltalk/unknown никогда сам по себе не становится direct_reply.
- [x] Сохранить последнюю мысль сцены и явное правило: «устал» не получает повторного «сам-то как?», observer_greeting не описывает личные дела бота и не докладывает стримеру. Запрет присвоения чужой роли действует и при пользовательском стиле. Проверяемые узкие нарушения плана отклоняются локально; смысловые ограничения документируются как сценарная оценка, не как доказанный mock-тестами результат живой модели.
- [x] На одинаковой синтетической сцене сохранить baseline размера старого запроса до замены builder и проверить меньший размер нового сериализованного запроса. Проверить отсутствие авто-retry и прежнее число HTTP-стадий. Не закреплять тестом точный текст промпта, выбранную длину константы или «процент токенов».
- [x] Выполнить тесты participation, conversation_roles и local_context_ai, сохранив команды и результаты.

## Task 4: Атомарная квота приветствий и отмена — Sol

**Files:** Modify `autonomous.py:__init__,_load_quota,write_quota,before_request,tick`, `ai_client.py:RequestTrace` только для флагов отбора; Test `tests/test_autonomous.py`, `tests/test_autonomous_pipeline.py`, `tests/test_autonomous_privacy_regression.py`, `tests/test_moderation.py`.

**Depends on:** Tasks 2–3. **Consumes:** `GateResult`, существующие before_request, RequestWindow, RequestTrace. **Produces:** необязательные greeting_checks в квоте и снапшот greeting_ready для worker. Не менять обязательную сигнатуру before_request callback у внешних callers.

- [x] Написать интеграционные тесты с FakeExecutor и mock urlopen по существующему `PipelineControllerTests`. После первой оплачиваемой попытки общего приветствия повтор при t+599 не вызывает HTTP; при t+600 снова доступен. В той же паузе новое прямое обращение к боту и содержательная общая реплика не блокируются гейтом.
- [x] До реализации получить ожидаемое падение cooldown/restart тестов командой `python -B -m unittest discover -s tests -p test_autonomous_pipeline.py -v`.
- [x] Расширить совместимый файл квот:

```json
{"times":[],"requests":[],"last_text":"","greeting_checks":{"channel":10000.0}}
```

Старое отсутствие greeting_checks означает пустую карту. Валидировать тип карты, логин канала и конечное числовое время без bool; повреждённые квоты обрабатывать существующим безопасным отказом. Не сбрасывать основной бюджет при чтении старого файла и не записывать чат/промпты.
- [x] Добавить `RequestTrace.considers_greeting: bool = False`. Worker устанавливает его по непустому gate.greeting_ids до selector HTTP; controller при фактической selector HTTP-резервации повторно проверяет cooldown под lock. Передавать snapshot через keyword greeting_ready; записывать timestamp атомарно с requests. При смене состояния после snapshot отказаться до HTTP; следующий содержательный фрагмент не терять. При сбое хранилища запрос не отправлять.

```python
greeting_ready = now - greeting_checks.get(channel, float('-inf')) >= 600
```

Сохранить существующий предсетевой откат: до фактического urlopen при истёкшем TTL возвращаются и requests, и прежний greeting_checks. После сетевого сбоя или оплаченного silent попытка не возвращается. Генератор и safety review не повторно расходуют greeting timestamp.
- [x] Проверить restart на том же канале, другой канал, настройки/отключение, reward между стадиями, истёкший TTL до/после записи и модерацию. Ни один новый резерв не обходит существующие safety gates. Отключение/переподключение не превращает прошлый preview в состоявшийся разговор.
- [x] Выполнить autonomous/pipeline/privacy_regression/moderation тесты и проверить на настоящем pipeline: local skip = 0 HTTP; paid silent = 1 selector; reply = selector + generator и только существующие safety review по действующей политике.

## Task 5: Промпт пользователя, документация, общее ревью и проверка — Sol

**Files:** Modify `README.md`; external `%APPDATA%/TwitchAIBot/prompt.txt` только после проверок; Update checklist этого плана. Test существующие наборы и новый gate.

**Depends on:** Tasks 1–4. **Interfaces:** Рабочий пользовательский промпт сохраняет имя, русский язык, характер и существующие ограничения; никаких ключей API в документах или логах. Запущенный worker не перезапускается автоматически.

- [x] Провести самопроверку diff относительно task-base, включая staged/unstaged и новые файлы задачи. Запросить одно независимое итоговое ревью Sol 6.1 High: сначала соответствие принятому поведению, затем ошибки реализации и пробелы проверки. Передать spec, plan, точный checkout/base и список task-owned файлов. Ревьюер не редактирует файлы и не запускает других агентов. Мелкие подтверждённые замечания исправить самостоятельно; новое независимое ревью при необходимости запускать новой задачей.
- [x] Выполнить `python -B -m unittest discover -s tests -v`. Для изменений backend и упаковки выполнить подходящие `tests/smoke_gui.py`, `tests/smoke_windows_studio.py`, `tests/smoke_history.py`, `tests/smoke_privacy.py`, `tests/smoke_safety.py`, `tests/smoke_local_context.py`. Не расширять повторные проверки без новой причины; записать недоступные зависимости как ограничения, не как пройденные тесты.
- [x] Проверить Windows-сборку командой из `.github/workflows/windows-gui.yml` и затем `python tests/smoke_package.py`, если зависимости сборки доступны. Если сборка не выполнялась, явно указать это; установленное приложение не заменять и сборку не публиковать без отдельной команды пользователя.

```powershell
python -m PyInstaller --noconfirm --clean --onefile --windowed --name TwitchAIBot --icon "assets/app.ico" --add-data "assets/app.ico;assets" --add-data "assets/checkmark.svg;assets" --add-data "assets/fonts;assets/fonts" --add-data "memory.example.json;." app.py
python tests/smoke_package.py
```

- [x] Обновить README: общий smalltalk допускает редкое приветствие, 600-секундный бюджет попыток действует на канал, локальные пропуски не оплачиваются, прямое обращение/полезная реакция сохраняются. Отдельно описать ограничения оценки AI и отсутствие точного измерения токенов по длине текста.
- [x] Перечитать текущий пользовательский prompt.txt, создать локальную резервную копию с датой/временем и выполнить две точечные правки. Заменить «Ты дерзкая, слегка ревнуешь к вниманию Софи и любишь дружески подкалывать зрителей.» на «Ты дерзкая и любишь дружески подкалывать зрителей.»; при отсутствии исходной фразы не делать широкую замену. Добавить после правил адресата:

```text
В самостоятельном режиме общее «ку», «привет» или «как дела?» без обращения к тебе не означает, что спрашивают именно тебя. Иногда можешь коротко поздороваться от себя. Учитывай последнюю реплику: если человек уже рассказал, как у него дела, не задавай тот же вопрос заново. Упоминай Софи или называй её «госпожа», когда она действительно участвует в выбранном разговоре; не добавляй её в обычный ответ зрителю ради образа.
```

Проверить, что остальной текст побайтово сохранён с учётом выбранной исходной кодировки/переводов строк, новый абзац не дублируется, а backup не попадает в репозиторий. Не выполнять тесты на реальных профилях/SQLite и не запускать реального бота для проверки. Сообщить, что сохранённый промпт подхватится при штатном применении/следующем запуске; не заявлять изменение активного процесса.
- [x] Перенести фактические команды, результаты, вывод ревью и нерешённые ограничения в ledger ниже. Итоговый ответ перечисляет изменённое поведение, проверки и ограничение: live-смысловое качество не проверялось платными запросами. Не объявлять завершённой работу с нерешённой подтверждённой ошибкой.

## Scenario checklist для последующего штатного предпросмотра

- [ ] «ку / как дела? / устал немного» не даёт личный отчёт Чунды и повторный вопрос.
- [ ] Редкое общее приветствие звучит как приветствие от себя и не добавляет Софи ради образа.
- [ ] «Чунда, как дела?» распознаётся как bot; @логин и Twitch reply тоже работают.
- [ ] Обращение к стримеру/другому зрителю не вызывает ответ от их лица.
- [ ] Содержательная общая мысль и игровой сленг сохраняют полезное участие.

Этот checklist не запускать автоматически через реального бота или платный API. Невыполненные live-сценарии остаются явно отмеченными ограничениями проверки.

## Progress and verification ledger

- 2026-11-08: согласован дизайн и интервал 600 секунд; создан этот конкретный план. К реализации пока не приступали.
- Исходные code/data не изменены при подготовке плана. Прочитаны настройки сборки и агрегированные причины статусов через read-only SQLite; credentials и полный промпт в документы не включены.
- Одобрение плана: пользователь 2026-11-08 — «Отличный план, продолжай». Реализация разрешена; повторное согласование шагов не требуется.
- Реализация Tasks 1–5 завершена. Сохранены исходные пользовательские файлы и detached HEAD; код не закоммичен.
- Независимое ревью Sol 6.1 High нашло одну P2-гонку R1 перед HTTP генератора. Sol воспроизвёл её тестом (`2 != 1` запросов) и исправил повторной проверкой выбранного плана под блокировкой перед резервированием. Теперь тест подтверждает один запрос выбора и отсутствие устаревшей генерации.
- Итоговый unittest: 526 tests in 14.295s, OK. Шесть подходящих source smoke пройдены; исправленный код пересобран отдельно, итоговый package smoke завершился с кодом 0.
- Синтетический запрос выбора: 21 379 → 15 410 байт UTF-8; это не измерение оплаченных токенов.
- Пользовательский prompt.txt точечно обновлён, исходник сохранён побайтово в backup; хеши подтверждены. Активный процесс не перезапускался, установленный exe не заменён.
- Подробные команды, логи, вывод ревью и закрытие R1: `.superpowers/sdd/2026-11-08-autonomous-addressing/final-verification.md`, `review-resolution.md`.
- Live-сценарии ниже намеренно не запускались: качество реальной модели на Twitch остаётся ограничением проверки.
