# Памятка: MCP-коннектор VYUD Publisher

Как всё устроено и как этим пользоваться. Технический README (EN) — рядом: [README.md](README.md).
Дата: 2026-07-01.

> Сервер работает с **любыми MCP-клиентами** — Claude Code/Desktop, Cursor, Cline, Roo Code,
> Gemini CLI, Codex CLI, Windsurf, Continue и т.д. Различается только конфиг (см. таблицу
> клиентов в README, раздел «Connect your agent»). Ниже примеры настройки показаны на средах,
> которые использует автор, — это не ограничение сервера.

---

## 1. Что это

MCP-сервер (`server.py`, FastMCP) — обёртка над REST API **VYUD Publisher** (`publisher.vyud.tech`).
Позволяет из любой подключённой LLM/CLI (Claude, Gemini, ChatGPT-совместимые клиенты и т.д.): смотреть каналы/модели, генерить контент-план, **планировать посты** (автопостинг делает сам Publisher через APScheduler). Бэкенд Publisher не трогаем.
---

## 1. Что это

MCP-сервер (`server.py`, FastMCP) — обёртка над REST API **VYUD Publisher** (`publisher.vyud.tech`).
Позволяет из Claude: смотреть каналы/модели, генерить контент-план, **планировать посты** (автопостинг делает сам Publisher через APScheduler). Бэкенд Publisher не трогаем.

**19 инструментов:** `vyud_health`, `vyud_list_models`, `vyud_list_accounts`, `vyud_list_posts`,
`vyud_inspect_api`, `vyud_channel_stats`, `vyud_post_stats`, `vyud_dzen_stats`, `vyud_generate_content_plan`,
`vyud_generate_image`, `vyud_upload_file`,
`vyud_schedule_post`, `vyud_schedule_week`, `vyud_update_post`, `vyud_delete_post`,
`vyud_revert_post_to_draft`, `vyud_archive_post`, `vyud_bulk_archive`, `vyud_publish_post_now`
(`vyud_generate_image` добавлен 2026-07-14 — генерит картинку через OpenRouter (FLUX/Gemini) и
опционально сразу проставляет `image_url` посту через `post_id`.
`vyud_upload_file` добавлен 2026-07-28 — заливает файл (текстом или с локального пути) и отдаёт
постоянный URL для `attachments`; Telegram шлёт их отдельными сообщениями-ответами на пост.
У `vyud_schedule_post` и `vyud_update_post` есть `title`/`slug` — только для `platform="blog"`, см. §4.2.)

Редактировать/удалять/возвращать в черновик можно только посты в статусе `draft`/`scheduled` —
как только пост подхватил планировщик (`publishing`) или он уже `published`/`retrying`/`failed`,
бэкенд отвечает 409. `vyud_update_post` меняет только переданные поля (не может обнулить
`scheduled_at` — для снятия с расписания используй `vyud_revert_post_to_draft`).
`vyud_delete_post` необратим и работает только для draft/scheduled. Упавший (`failed`) пост не удаляется — его либо возвращают в черновики (`vyud_revert_post_to_draft`, retry-поля обнуляются), либо списывают в архив (`vyud_archive_post`: запись остаётся, из выдачи и счётчиков уходит, обратно — через черновики). Хвост одного сломанного аккаунта снимается разом: `vyud_bulk_archive(account_id, before_date)` → возвращает список id. `vyud_health` теперь отдаёт `queue.failed_by_account`. `vyud_publish_post_now` публикует прямо сейчас, минуя расписание —
тоже необратимо.

Папка проекта: `/Users/dmitrijvatutov/Claude/Projects/VYUD Publisher/vyud-publisher-mcp/`
⚠️ **Не перемещать и не удалять** — расширение и конфиги ссылаются на `.venv` по абсолютному пути.

---

## 2. Где подключено (3 среды — у каждой свой конфиг!)

| Среда | Как подключено | Где настройка | Статус |
|---|---|---|---|
| **Claude Code (CLI)** | user-scope | `~/.claude.json` (`claude mcp add … --scope user`) | ✅ |
| **Обычный чат Claude Desktop** | локальный stdio | `~/Library/Application Support/Claude/claude_desktop_config.json` | ✅ |
| **Cowork (расширение)** | Desktop Extension `.mcpb` | Settings → Extensions → `vyud-publisher` | ✅ |
| **Cowork / Claude web (remote)** | HTTPS + OAuth, задеплоен на `aistack-root` (38.180.108.141) | `https://publisher-mcp.vyud.tech/mcp`, коннектор Advanced → Custom Connector | ✅ с 24.07.2026 |

**Главное, что важно помнить:** Cowork **не видит** stdio-серверы из первых двух конфигов.
Для Cowork есть два варианта: **`.mcpb`-расширение** (локально) или **remote-коннектор с OAuth**
(`publisher-mcp.vyud.tech`, детали — README §Remote connector). Логин на этом коннекторе — твой
Publisher email/пароль, не отдельный набор кредов.
Если инструментов `vyud_*` где-то нет — просто среда другая; смотри её конфиг из таблицы.

Имя namespace инструментов зависит от среды: в Code — `vyud_publisher`, в расширении — `VYUD_Publisher`.

---

## 3. Авторизация (сама, без токенов)

Publisher-токен живёт ~1 час и refresh-эндпоинта нет. Поэтому сервер **сам логинится** по email+паролю
(`POST /api/auth/login`) и обновляет токен. Пароль руками вводить не нужно.

- **В расширении (.mcpb):** email+пароль введены в окне установки, лежат в **keychain**. Меняются в
  Settings → Extensions → vyud-publisher.
- **В Code / Desktop-чате:** креды берутся из `.env` в папке проекта (chmod 600, в git не попадает).
  Перезаписать: `python3 set_creds.py` (спросит email и пароль скрыто).
- Логин-аккаунт: **vatyutovd@gmail.com** (провайдер `email`).

---

## 4. Как планировать посты

Пример запроса к Claude (в любой из сред, где коннектор подключён):

> «Покажи мои каналы в VYUD Publisher» → «Запланируй пост <текст> в канал Team of One на 2 июля 19:00 Астана».

Правила, которые надо соблюдать (проверено по бэкенду):
- **`account_id` обязателен** — определяет канал. Платформа поста должна совпадать с платформой канала.
- **Время — в будущем и tz-aware** (ISO-8601). Прошедшее время → опубликуется на ближайшем тике. Лучше
  задавать в явном UTC (`2026-07-02T14:00:00+00:00`) — тогда таймзона аккаунта не важна.
- Посты создаются со статусом `scheduled`; **сразу ничего не публикуется** — можно править в Publisher до срока.
- Для точечных нестандартных времён — по одному `vyud_schedule_post`. Для равномерной раскладки недели —
  `vyud_schedule_week` (кладёт один слот в день; `start_date` по умолчанию — след. понедельник).
- `generate_content_plan` и `schedule_week` (с `expand`) **тратят кредиты** Publisher.

### 4.1. Instagram без картинки не запланировать

У `vyud_schedule_post` **нет поля `image_url`** — это не недоработка коннектора,
а два отдельных шага. У Instagram Graph API нет текстовых постов, поэтому с
16.07.2026 бэкенд сам это проверяет: `platform=instagram` + `status=scheduled`
без `image_url` → отклоняется с 400 (черновик `draft` — можно без картинки).

Как правильно (проверено вживую 21.07.2026):
`vyud_schedule_post` всегда создаёт `status="scheduled"` — черновик через него
не создать. Поэтому для Instagram:
1. `vyud_schedule_post(...)` с **другой** платформой/`account_id` (например
   `telegram`) — пост создаётся сразу, картинка пока не нужна.
2. Прикрепить картинку одним из двух способов:
   - `vyud_generate_image(prompt=..., post_id=<id>)` — сгенерит через
     OpenRouter и сама пропишет `image_url` посту;
   - `vyud_update_post(post_id=<id>, image_url=<готовый url>)` — если картинка
     уже где-то лежит.
3. `vyud_update_post(post_id=<id>, platform="instagram", account_id=<ig>)` —
   переключить пост на Instagram-канал теперь, когда картинка уже есть.

Если картинку не прикрепить — любая запись, после которой пост оказался бы
`platform=instagram` + `status=scheduled` без `image_url`, вернёт 400
(и `vyud_schedule_post` напрямую, и `vyud_update_post` при попытке
переключить платформу/расписание у поста без картинки), а не тихо потеряет
пост.

### 4.2. Блог: статью не запланировать без `title` и `slug`

`platform="blog"` — это публикация статьи на сайт (vatyutov.com), а у статьи
есть заголовок и адрес, которых в плоском тексте поста нет. Бэкенд держит их в
`blog_meta` поста и отклоняет с 400 любую **постановку в расписание** без них.
Поэтому у `vyud_schedule_post` и `vyud_update_post` есть `title` и `slug`:

```
vyud_schedule_post(
    content="<тело статьи в markdown>",
    platform="blog",
    account_id=<id blog-аккаунта>,
    scheduled_at="2026-10-01T09:00:00+03:00",
    title="Как я перестал бояться evals",
    slug="kak-ya-perestal-boyatsya-evals",
)
```

- `slug` уезжает прямо в URL (`<сайт>/<locale>/blog/<slug>`): латиница в нижнем
  регистре, цифры и одиночные дефисы. Русский заголовок надо транслитерировать —
  кириллический slug коннектор отклонит, не отправляя запрос. Регистр приводится
  сам (`My-Post` → `my-post`).
- `vyud_update_post(post_id=..., title=...)` **дописывает** в существующий
  `blog_meta`, а не заменяет его: `locale`, `excerpt` и список каналов для
  автоанонсов остаются на месте.
- На других платформах `title`/`slug` игнорируются и в тело запроса не уходят —
  коннектор возвращает об этом `note`.
- Остальные поля `blog_meta` (`locale`, `excerpt`, `cover_url`,
  `announce_account_ids`) через MCP не задаются — они в UI Publisher. `locale`
  берётся из `default_locale` аккаунта, обложка — из `image_url` поста.

### 4.3. Дзен: пост не запланировать без `dzen_meta`

`platform="dzen"` в Дзен ничего не отправляет: Publisher отдаёт RSS-ленту, Дзен
сам её забирает, а опубликованный пост просто появляется в ленте (Дзен заберёт
его при следующем обходе, не мгновенно). Формат, заголовок, обложка и флаги
лежат в `dzen_meta` поста; без него бэкенд не даст поставить пост в расписание.

```
vyud_schedule_post(content="…", platform="dzen", account_id=<id дзен-аккаунта>,
                   scheduled_at="…", dzen_meta={"format": "post"})

vyud_schedule_post(content="<от 300 знаков>", platform="dzen", account_id=…,
                   scheduled_at="…", title="Заголовок статьи",
                   dzen_meta={"format": "article", "cover_url": "https://…/cover.jpg"})
```

- `format` обязателен: `post` (до 4000 знаков, заголовок — первая строка) или
  `article` (от 300 знаков, нужны заголовок и обложка).
- Остальное: `description`, `comments` (`all`/`subscribers`/`none`), `index`,
  `adult`, `draft` (в черновики Дзена), `canonical_url` (оригинал на своём сайте,
  без UTM). Полная таблица — в README.
- Коннектор проверяет только форму (есть `format`, нет лишних ключей); остальное
  проверяет бэкенд и в 400 перечисляет все проблемы сразу.
- `vyud_update_post(post_id=…, dzen_meta={"draft": false})` **дописывает** в
  существующий `dzen_meta`, а не заменяет его.
- `vyud_schedule_week(platform="dzen", …)` даёт каждому посту
  `{"format": "post"}`, если не передан свой `dzen_meta`; у элемента `items`
  может быть собственный.
- Текст — обычный: пустая строка — новый абзац, HTML показывается как текст.
- Статистика каналов — `vyud_dzen_stats(since?)`: подписчики и просмотры на
  начало/конец периода и разница, время последнего замера, `stale` при паузе
  больше суток. Замеры снимаются раз в 3 часа с публичной страницы канала,
  поэтому просмотры — сумма по видимым карточкам, а не по всему каналу
  (смотреть как тренд). Статистики по отдельным публикациям у Дзена нет.
  `include_points=true` отдаёт и все замеры за период.

---

## 5. Справочник каналов (account_id)

| Канал | Платформа | account_id |
|---|---|---|
| Team of One (EN launch) | telegram | `6396c269-313d-4e24-bec7-27216698c8a6` |
| AI Mindset | telegram | `732cf3df-5aa5-4538-a5d8-588315b6a05f` |
| AI Stack | telegram | `a4f31d58-9035-4e7b-a575-205f064631be` |
| Solo Founder (`@solo_ai_founder`, RU) | telegram | `9442bea9-a50b-40b1-958e-404be045e7b3` |
| VYUD AI Telegram | telegram | `a5e83404-0f79-45a2-8507-fc3610e61606` |
| VYUD AI | vk | `7914d6a5-a80a-420c-8284-6ffc455c05b7` |
| Dmitry Vatyutov | linkedin | `f515a303-bf20-4882-a87d-457fea0286dd` |
| VYUD AI IG | instagram | `4ad6fee3-f86e-4abd-a296-d719fdd68369` |
| VYUD AI LinkedIn | linkedin | `c9491275-…` ⚠️ токен LinkedIn истёк — переподключить в Settings Publisher |

Актуальный список всегда даёт `vyud_list_accounts`.

---

## 6. Тексты кампаний живут отдельно

Маркетинг-контент и расписания: `~/Desktop/1AI/Marketing/Campaigns/` (НЕ в `~/Claude/Projects`).
Пример: `2026-W27_en-telegram-launch/` — запуск канала Team of One (файлы `01_…series.md`, `02_…schedule.md`).

**Запланировано (на 2026-07-01):** 5 EN-постов launch-серии в Team of One на 2–9 июля.
Посты 5 и 6 придержаны — в них плейсхолдеры `[FILL]` (цифры MVP, эдвайзеры). Пост 1 (2 июл) — закрепить вручную.

---

## 7. Пересборка `.mcpb` (если правил server.py)

Расширение содержит **копию** `server.py`. После изменений — пересобрать и переустановить:

```bash
cd "/Users/dmitrijvatutov/Claude/Projects/VYUD Publisher/vyud-publisher-mcp" && \
cp server.py mcpb-build/server.py && \
npx --yes @anthropic-ai/mcpb pack mcpb-build vyud-publisher.mcpb
```

Затем: Settings → Extensions → Uninstall старое → Install Extension → выбрать новый `.mcpb`.
(В Code/Desktop-чате правки подхватываются сразу, пересборка не нужна.)

Файл расширения: `vyud-publisher-mcp/vyud-publisher.mcpb`.

---

## 8. Деплой remote-коннектора (`publisher-mcp.vyud.tech`)

Бокс `aistack-root` (38.180.108.141), директория `/root/vyud-publisher-mcp`, юнит
`vyud-publisher-mcp.service` (`User=root`), порт 8100 за nginx.

**Обновление — одна команда:**

```bash
ssh aistack-root 'cd /root/vyud-publisher-mcp && git fetch origin main && git merge --ff-only origin/main && systemctl restart vyud-publisher-mcp && sleep 3 && systemctl is-active vyud-publisher-mcp && git log --oneline -1'
```

Ждём `active` и хэш, совпадающий с `origin/main`. Простой ~10 секунд: активные сессии
коннекторов отваливаются с `session expired` и переподключаются сами.

### Доступ к репозиторию с бокса

Клон ходит в GitHub по SSH через **алиас `github-mcp`** из `/root/.ssh/config`, а не напрямую:

```
Host github-mcp
  HostName github.com
  User git
  IdentityFile /root/.ssh/github_mcp_ed25519
  IdentitiesOnly yes
```

`IdentitiesOnly yes` тут не украшение. На боксе лежит второй ключ `~/.ssh/id_ed25519` — deploy
key другого репозитория. Без этой опции ssh предложит сначала его, GitHub ключ опознает, но
доступа к `vyud-publisher-mcp` у него нет, и ответом будет `ERROR: Repository not found`. Это не
«Permission denied», поэтому легко принять за «ключа вообще нет» и уйти чинить не то.

Deploy key репозитория — **read-only**, сервер только читает. Один deploy key обслуживает ровно
один репозиторий: добавить сюда ключ от `VYUD-AI-Scheduler` не выйдет, GitHub ответит
`Key is already in use`. Нужна отдельная пара — отсюда и второй ключ, и алиас.

Токен в URL репозитория (`https://<PAT>@github.com/...`) не использовать: он осядет открытым
текстом в `.git/config` и в истории шелла, а прав даст больше, чем нужно.

### Чего нельзя терять

`oauth.sqlite3` в директории проекта (путь дефолтный, `VYUD_MCP_OAUTH_DB` не задан) — выданные
OAuth-токены и регистрации клиентов. Потеряешь — придётся заново добавлять коннектор во всех
клиентах. Вместе с `.env`, `.venv` и `.supabase_session.json` он в `.gitignore`, поэтому
`git merge` его не трогает, но пересоздание директории уничтожит: при любых переездах копировать
руками.

### Схема инструментов кэшируется на клиенте

Сразу после рестарта клиент показывает **старый** список параметров — он зафиксирован на момент
подключения и внутри сессии не обновляется. Сервер при этом новые аргументы уже принимает.
Чтобы схема обновилась, переподключи коннектор (Settings → Connectors) или начни новую сессию.
Это не признак неудавшегося деплоя.

**Как отличить «не доехал код» от «кэш схемы»:** вызвать `vyud_schedule_post` с
`platform="blog"` без `title`/`slug`. Новый код отвечает своим текстом
`a blog article needs title and slug…` **без поля `status`** — запрос до API не дошёл. Старый
уходит в бэкенд и возвращает `«Статью нельзя поставить в расписание без полей…»` со
`status: 400`. Пост при этом не создаётся ни в одном случае.

---

## 9. Если что-то не работает

| Симптом | Причина / решение |
|---|---|
| `401 Invalid token` | Токен истёк, а логин не настроен. Проверь email/пароль (keychain или `.env`). |
| `vyud_*` не видны в Cowork | Cowork ≠ Code/чат. Проверь, что `.mcpb`-расширение установлено и Enabled. |
| Расширение не стартует | Перемещали папку проекта? Путь к `.venv` в манифесте абсолютный — пересобрать `.mcpb`. |
| Пост не опубликовался | `scheduled_at` в прошлом / нет `account_id` / платформа не совпала с каналом. |
| Instagram-пост не планируется, 400 | Нет `image_url` — сначала `vyud_generate_image`/`vyud_update_post`, см. §4.1. Это не баг MCP. |
| Блог-пост не планируется, 400 «без полей: title, slug» | Не переданы `title`/`slug` в `vyud_schedule_post`/`vyud_update_post`, см. §4.2. |
| Логин падает | Сменился пароль Publisher → обнови в Settings→Extensions и в `.env` (`set_creds.py`). |
| `ERROR: Repository not found` при git на боксе | ssh подставил чужой ключ. Проверь алиас `github-mcp` и `IdentitiesOnly yes`, см. §8. |
| `fatal: not a git repository` при деплое | Директория не клон (так было до 13.09.2026). Проверь `ls -la /root/vyud-publisher-mcp/.git`. |
| Задеплоил, а поведение старое | Сначала отличи кэш схемы от недоехавшего кода — проба из §8. |

---

## 10. Файлы проекта

- `server.py` — сам MCP-сервер (токен-менеджер: `_get_access_token` / `_login`).
- `.env` — креды для Code/Desktop-чата (gitignore).
- `set_creds.py` — записать email/пароль в `.env` (getpass).
- `mcpb-build/` — исходники для сборки расширения (`manifest.json` + копия `server.py`).
- `vyud-publisher.mcpb` — готовое расширение для Cowork.
- `.supabase_session.json` — кэш access-токена (создаётся сам, gitignore).
- `oauth_provider.py` — self-hosted OAuth 2.1 для remote-режима (streamable-http).
- `oauth.sqlite3` — токены и регистрации OAuth-клиентов; только на сервере, gitignore, **не терять** (§8).
- `deploy/` — systemd-юнит и nginx-vhost remote-коннектора.

---

## 11. Changelog

### 20.10.2026 — `dzen_meta` для канала Дзен (v1.7.0)

`vyud_schedule_post`, `vyud_update_post` и `vyud_schedule_week` принимают
`dzen_meta` для `platform="dzen"` (см. §4.3). В `schedule_post` он обязателен,
`update_post` дописывает его в существующий, `schedule_week` по умолчанию ставит
`{"format": "post"}`.

Новый инструмент `vyud_dzen_stats(since?, include_points?)` — статистика
Дзен-каналов (только чтение, `readOnlyHint=true`). Инструментов стало 19.
`.mcpb` пересобран (manifest 1.7.0). Канал Дзен на стороне Publisher — PR #90 в
VYUD-AI-Scheduler (`docs/dzen-integration.md` там).

### 24.09.2026 — собственная TG-статистика: `vyud_channel_stats` + `vyud_post_stats` (v1.6.0)

- Publisher сам собирает подписчиков и просмотры своих Telegram-каналов через
  MTProto (сборщик `collectors/tg_stats` в бэкенд-репо, таймер `vyud-tg-stats`
  на VPS, раз в 6 часов). Поводы: превью `t.me/s/` отдаёт многонедельный кэш,
  Bot API не отдаёт просмотры, TGStat платный.
- Новые инструменты (оба только чтение, `readOnlyHint=true` — можно разрешать
  плановым прогонам): `vyud_channel_stats(channels?, since?)` — подписчики
  начало/конец/Δ, посты и просмотры за период; `vyud_post_stats(since?,
  channel?, post_ids?)` — свежие views/forwards/replies/reactions по постам,
  со ссылкой `t.me/...` и `post_id` Publisher, если пост его.
- `vyud_health` теперь показывает блок `tg_stats`: время последнего успешного
  сбора, при паузе >24 ч — `stale=true` и warning.
- Настройка сборщика (my.telegram.org, первый логин): `docs/tg-stats-collector.md`
  в бэкенд-репо. Пока Дима не сделал первый логин, `tg_stats` в health честно
  говорит «ни одного успешного сбора».

### 13.09.2026 — `title`/`slug` для блога + сервер переведён на git-клон

**Фича.** У `vyud_schedule_post` и `vyud_update_post` появились `title` и `slug` (§4.2). До этого
поставить статью в расписание через MCP было нельзя вообще: бэкенд требует их в `blog_meta`, а в
схемах инструментов таких полей не существовало.

**Грабли деплоя, стоившие получаса.** `/root/vyud-publisher-mcp` на боксе **не был git-репозиторием**
— код туда в июле положили через `rsync -a` (выдавали себя файлы с владельцем `501:staff`, это
UID/GID Мака). Поэтому «деплой» командой с `git fetch` молча не делал ничего: первая же команда
падала с `fatal: not a git repository`, а из-за цепочки `&&` рестарт не выполнялся. Диагноз
поставил живой вызов коннектора — он возвращал бэкендовую ошибку вместо локальной.

Директория переведена на нормальный клон (заведён отдельный read-only deploy key и алиас
`github-mcp`, см. §8), состояние (`.env`, `oauth.sqlite3`, `.venv`, `.supabase_session.json`)
перенесено. Теперь `git log -1` на боксе отвечает на вопрос «что на проде» — раньше это
выяснялось только по поведению API.

**Ещё из наблюдений.** Кэш схемы на клиенте живёт до переподключения коннектора: после рестарта
сервер уже принимает `title`/`slug`, а список параметров в текущей сессии остаётся старым.
Проверять деплой по схеме нельзя, только живым вызовом (§8).

`vyud-publisher.mcpb` пересобран, версия манифеста поднята до **1.4.0** — по ней в
Settings → Extensions видно, стоит новое расширение или старое. Инструментов по-прежнему 14,
изменились только параметры двух из них. **Расширение надо переустановить руками** (§7): уже
установленная копия живёт своей жизнью и правки из репозитория не подхватывает.

Собран без `@anthropic-ai/mcpb` — в песочнице, где шла работа, npm-registry закрыт. `.mcpb` это
zip с `manifest.json` и `server.py` в корне, поэтому архив собран напрямую с той же структурой;
содержимое обоих файлов побайтово совпадает с `mcpb-build/`. Штатный путь пересборки в §7
остаётся прежним.

---

### 24.07.2026 — remote-коннектор с OAuth (Cowork/Claude web)

Задеплоен `https://publisher-mcp.vyud.tech/mcp` — remote MCP-коннектор
(streamable-HTTP + self-hosted OAuth 2.1, `oauth_provider.py`), для сред,
которые берут только URL (Cowork без установки `.mcpb`, Claude web).
Раньше такого не было (см. §2, было явно "мы его НЕ делали").

- Бокс: `aistack-root` (38.180.108.141) — единственный живой на момент
  деплоя; прод-бокс Publisher (188.116.20.174) в тот момент лежал (не
  оплачен VPS-хостинг, отдельная история, уже решено).
- Порт 8100 (не 8000 — там уже висит другое приложение на этом боксе).
- Systemd-юнит `vyud-publisher-mcp.service`, nginx-vhost + Let's Encrypt
  через certbot (DNS `publisher-mcp.vyud.tech` → тот же бокс, DNS only).
- Авторизация: `/authorize` показывает форму логина, проверяет email+пароль
  через `POST /api/auth/login` Publisher-бэкенда, требует совпадения email
  с `VYUD_EMAIL` на сервере (single-tenant гейт, не мультипользовательская
  система). Токены/регистрации клиентов — SQLite (`oauth.sqlite3`, gitignored).
- Пройден полный цикл вживую: DCR-регистрация → PKCE → логин → обмен кода
  → `tools/list` (все 13) → `tools/call vyud_health` через публичный домен.
- Грабли по пути: default DNS-rebinding guard у FastMCP пускает только
  `Host: 127.0.0.1`, а через nginx приходит `Host: publisher-mcp.vyud.tech`
  → чинится явным `allowed_hosts` в `transport_security` (см. коммит
  `465cf18`).
- stdio-режим (Code/Desktop-чат/`.mcpb`) не тронут — транспорт выбирается
  через `VYUD_MCP_TRANSPORT`, по умолчанию `stdio`.

### 21.07.2026 — устранена путаница "8 инструментов vs 13"

**Симптом:** в Cowork/Desktop коннектор "VYUD_Publisher" показывал только 8
инструментов (без `vyud_generate_image`/`vyud_update_post`/...), хотя в
репозитории (HEAD `081eac5`) все 13 давно есть.

**Причина:** это НЕ проблема прод-бэкенда и не "незадеплоенный код" — это два
независимых MCP-регистрации на машине:
- **`VYUD_Publisher`** (8 tools) — установленное Desktop-расширение
  (`~/Library/Application Support/Claude/Claude Extensions/local.mcpb.vyud-ai.vyud-publisher`,
  v1.0.0, поставлено 01.07.2026). Расширения `.mcpb` хранят СВОЮ копию
  `server.py`, замороженную на момент установки — не подтягивают правки из
  репозитория. Эта копия оказалась заморожена на самом первом коммите
  (`f9f2b94`, 8 инструментов) и с тех пор ни разу не пересобиралась.
- **`vyud_publisher`** (13 tools) — регистрация в `~/.claude.json`
  (`mcpServers.vyud_publisher`), которая запускает `server.py` напрямую из
  репозитория через `.venv` — всегда отражает актуальный HEAD, поэтому все 13
  инструментов были рабочими в Code/чате всё это время.

Также была стухшей и `mcpb-build/server.py` (источник для пересборки
расширения) — застряла на 12 инструментах (перед добавлением
`vyud_generate_image`), и `mcpb-build/manifest.json` был на версии 1.1.0.

**Правки:**
- `mcpb-build/server.py` синхронизирован с текущим `server.py` (13 tools).
- `mcpb-build/manifest.json`: добавлен `vyud_generate_image` в список tools,
  версия поднята до **1.2.0**.
- `vyud-publisher.mcpb` пересобран (`npx @anthropic-ai/mcpb pack`) —
  побайтово совпадает с текущим `server.py`.
- README и §4.1 поправлены: `vyud_schedule_post` не умеет создавать `draft`
  (всегда `status="scheduled"`), реальный флоу для Instagram — создать на
  другой платформе → прикрепить картинку → переключить `platform` на
  `instagram` через `vyud_update_post`. Проверено вживую (создан и удалён
  тестовый пост, гард 400 подтверждён на пустой картинке, успешный флоу — на
  заполненной).
- `vyud_health` версию НЕ трогали — она отдаёт версию бэкенда
  (`Retyreg/VYUD-AI-Scheduler`, сейчас 2.1.0), а не версию MCP-пакета; для
  идентификации билда расширения используй `manifest.json.version`.

**Осталось руками (GUI, не автоматизируется):** в Claude Desktop —
Settings → Extensions → Uninstall "VYUD Publisher" → Install Extension →
выбрать пересобранный `vyud-publisher.mcpb`. Без этого шага Cowork/Desktop
по-прежнему будет видеть старые 8 инструментов, т.к. Desktop не читает
`~/.claude.json`.
